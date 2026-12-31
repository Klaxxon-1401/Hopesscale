"""Referral set lifecycle and prospective, deposit-time attribution."""
from __future__ import annotations

import uuid

from sqlalchemy import func, select

from ..extensions import db
from ..models import (
    ReferralAudit, ReferralDepositSnapshot, ReferralLevelSet, ReferralMembership,
    Tenant, Transaction, User,
)
from ..models.base import utcnow
from ..models.user import generate_referral_code
from ..utils import normalize_referral_code
from .errors import ServiceError


def lock_tenant(tenant_id):
    # Serialize graph edits, invitation activation and snapshot construction.
    tenant = db.session.scalar(select(Tenant).where(Tenant.id == tenant_id)
                                .with_for_update(key_share=True).execution_options(populate_existing=True))
    if tenant is None:
        raise ServiceError("Workspace not found.")
    return tenant


def available_code():
    for _ in range(30):
        code = generate_referral_code()
        if (db.session.scalar(select(User.id).where(User.referral_code == code)) is None
                and db.session.scalar(select(ReferralLevelSet.id).where(ReferralLevelSet.code == code)) is None):
            return code
    raise ServiceError("Could not allocate a referral code. Please try again.")


def initial_set(user):
    entry = ReferralLevelSet(tenant_id=user.tenant_id, owner_id=user.id, is_initial=True,
                             status="approved", code=user.referral_code, approved_at=utcnow())
    db.session.add(entry)
    return entry


def resolve_invitation(code):
    code = normalize_referral_code(code)
    entry = db.session.scalar(select(ReferralLevelSet).where(ReferralLevelSet.code == code))
    if entry is None:
        raise ServiceError("That referral code is not valid or is no longer active.")
    lock_tenant(entry.tenant_id)
    db.session.refresh(entry)
    owner = db.session.get(User, entry.owner_id)
    tenant = db.session.get(Tenant, entry.tenant_id)
    if entry.status != "approved" or not owner or owner.status != "active" or tenant.status != "active":
        raise ServiceError("That referral code is not valid or is no longer active.")
    return entry, owner


def require_admin(admin):
    if admin.role != "admin" or admin.status != "active":
        raise ServiceError("Administrator approval is required.")


def audit(actor, action, target_id, details=None):
    db.session.add(ReferralAudit(tenant_id=actor.tenant_id, actor_id=actor.id,
        action=action, target_id=target_id, details=details or {}))


def request_set(user):
    lock_tenant(user.tenant_id)
    entry = ReferralLevelSet(tenant_id=user.tenant_id, owner_id=user.id,
                             is_initial=False, status="pending")
    db.session.add(entry)
    db.session.flush()
    audit(user, "set_requested", entry.id)
    return entry


def review_set(admin, set_id, decision):
    require_admin(admin)
    lock_tenant(admin.tenant_id)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == admin.tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    if not entry or entry.is_initial or entry.status != "pending":
        raise ServiceError("This request is not pending.")
    if decision not in ("approved", "rejected"):
        raise ServiceError("Invalid decision.")
    if decision == "approved":
        entry.code = available_code()
        entry.approved_at = utcnow()
    entry.status = decision
    entry.reviewed_by_id = admin.id
    audit(admin, "set_" + decision, entry.id)
    return entry


def set_suspended(admin, set_id, suspended):
    require_admin(admin)
    lock_tenant(admin.tenant_id)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == admin.tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    expected = "approved" if suspended else "suspended"
    if not entry or entry.status != expected:
        raise ServiceError("This set cannot be changed.")
    entry.status = "suspended" if suspended else "approved"
    audit(admin, "set_" + entry.status, entry.id)
    return entry


def correct_parent(admin, member_id, set_id):
    require_admin(admin)
    lock_tenant(admin.tenant_id)
    member = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == member_id, ReferralMembership.tenant_id == admin.tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    target = db.session.get(ReferralLevelSet, set_id)
    if not member or not target or target.tenant_id != admin.tenant_id or target.status != "approved":
        raise ServiceError("Invalid referral membership or target set.")
    # Check the entire ancestry, including boundaries at additional sets.
    seen = {member_id}
    owner_id = target.owner_id
    while owner_id:
        if owner_id in seen:
            raise ServiceError("Referral correction would create a cycle.")
        seen.add(owner_id)
        parent = db.session.scalar(select(ReferralLevelSet.owner_id).join(
            ReferralMembership, ReferralMembership.level_set_id == ReferralLevelSet.id
        ).where(ReferralMembership.user_id == owner_id,
                ReferralMembership.tenant_id == admin.tenant_id))
        owner_id = parent
    previous = member.level_set_id
    member.level_set_id = target.id
    audit(admin, "parent_corrected", member.id, {"previous_set": str(previous), "new_set": str(target.id)})
    return member


def recipients_for(user):
    """Walk initial invitations upward; an additional set starts a separate branch.

    Suspension blocks new invitations, while existing members retain eligibility.
    """
    recipients = []
    seen = {user.id}
    current = user.id
    for level in range(1, 6):
        entry = db.session.scalar(select(ReferralLevelSet).join(
            ReferralMembership, ReferralMembership.level_set_id == ReferralLevelSet.id
        ).where(ReferralMembership.user_id == current,
                ReferralMembership.tenant_id == user.tenant_id, ReferralMembership.active.is_(True)))
        if entry is None:
            break
        owner = db.session.get(User, entry.owner_id)
        if (entry.status not in ("approved", "suspended") or not owner
                or owner.tenant_id != user.tenant_id or owner.id in seen):
            raise ServiceError("Referral graph requires administrator review.")
        seen.add(owner.id)
        if owner.status != "active":
            break
        recipients.append({"user_id": str(owner.id), "set_id": str(entry.id), "level": level})
        if not entry.is_initial:
            break
        current = owner.id
    return recipients


def snapshot_deposit(user, deposit):
    lock_tenant(user.tenant_id)
    snapshot = ReferralDepositSnapshot(tenant_id=user.tenant_id, deposit_id=deposit.id,
                                       state="ready", recipients=recipients_for(user))
    db.session.add(snapshot)
    return snapshot


def attribution_digest(recipients):
    import hashlib
    import json
    return hashlib.sha256(json.dumps(recipients, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def review_snapshot(admin, deposit_id, expected_digest):
    require_admin(admin)
    lock_tenant(admin.tenant_id)
    deposit = db.session.scalar(select(Transaction).where(
        Transaction.id == deposit_id, Transaction.tenant_id == admin.tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == deposit_id,
        ReferralDepositSnapshot.tenant_id == admin.tenant_id))
    if not deposit or deposit.kind != "deposit" or deposit.status != "pending" or not snapshot:
        raise ServiceError("This deposit attribution is not awaiting review.")
    proposed = recipients_for(db.session.get(User, deposit.user_id))
    if attribution_digest(proposed) != expected_digest:
        raise ServiceError("The referral chain changed. Review it again.")
    previous = snapshot.recipients
    snapshot.recipients = proposed
    snapshot.state = "ready"
    snapshot.reviewed_by_id = admin.id
    audit(admin, "attribution_reviewed", deposit.id, {"previous": previous, "recipients": snapshot.recipients})


def change_initial_code(user, code, actor):
    require_admin(actor)
    if actor.tenant_id != user.tenant_id:
        raise ServiceError("Referral changes must remain within the administrator's workspace.")
    lock_tenant(user.tenant_id)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == user.id, ReferralLevelSet.is_initial.is_(True)
    ).with_for_update())
    if not entry:
        raise ServiceError("Initial referral set requires review.")
    other = db.session.scalar(select(ReferralLevelSet.id).where(
        ReferralLevelSet.code == code, ReferralLevelSet.id != entry.id))
    if other:
        raise ServiceError("That referral code is already in use.")
    entry.code = code


def downline(user, max_levels=5, only_set=None):
    """Return rolling descendants, stopping at additional-set boundaries."""
    result = []
    frontier = [(user.id, 0, only_set)]
    seen = {user.id}
    while frontier:
        owner_id, depth, set_id = frontier.pop(0)
        if depth >= max_levels:
            continue
        query = select(User, ReferralMembership, ReferralLevelSet).join(
            ReferralMembership, ReferralMembership.user_id == User.id
        ).join(ReferralLevelSet, ReferralLevelSet.id == ReferralMembership.level_set_id).where(
            ReferralLevelSet.owner_id == owner_id, ReferralMembership.tenant_id == user.tenant_id,
            ReferralMembership.active.is_(True))
        if depth > 0:
            query = query.where(ReferralLevelSet.is_initial.is_(True))
        if set_id:
            query = query.where(ReferralLevelSet.id == set_id)
        for member, edge, entry in db.session.execute(query):
            if member.id in seen:
                continue
            seen.add(member.id)
            result.append((member.id, depth + 1, edge.created_at))
            # Only initial sets continue a branch into the next generation.
            frontier.append((member.id, depth + 1, None))
    return result


def set_tree(viewer, entry, *, max_levels: int = 5):
    """Build one owned set's hierarchy in at most five batched level queries.

    The selected set supplies level one. Deeper levels follow only each member's
    initial set, matching the existing referral-set boundary rules. Inactive
    memberships remain visible as inactive leaf nodes; they are not traversed.
    """
    if entry.tenant_id != viewer.tenant_id:
        raise ServiceError("That referral set is not available in this workspace.")
    owner = db.session.scalar(select(User).where(
        User.id == entry.owner_id, User.tenant_id == viewer.tenant_id,
    ))
    if owner is None:
        raise ServiceError("The referral set owner is not available.")
    root = {
        "user": owner,
        "membership": None,
        "level": 0,
        "children": [],
        "direct_referral_count": 0,
        "member_count": 0,
    }
    if entry.status not in {"approved", "suspended"}:
        return root

    try:
        max_levels = min(5, max(0, int(max_levels)))
    except (TypeError, ValueError):
        max_levels = 5
    seen = {owner.id}
    frontier = [root]
    for level in range(1, max_levels + 1):
        owner_ids = [node["user"].id for node in frontier if node["membership"] is None
                     or node["membership"].active]
        if not owner_ids:
            break
        query = select(User, ReferralMembership, ReferralLevelSet).join(
            ReferralMembership, ReferralMembership.user_id == User.id
        ).join(ReferralLevelSet, ReferralLevelSet.id == ReferralMembership.level_set_id).where(
            User.tenant_id == viewer.tenant_id,
            ReferralMembership.tenant_id == viewer.tenant_id,
            ReferralLevelSet.tenant_id == viewer.tenant_id,
            ReferralLevelSet.owner_id.in_(owner_ids),
            ReferralLevelSet.status.in_(("approved", "suspended")),
        )
        if level == 1:
            query = query.where(ReferralLevelSet.id == entry.id)
        else:
            query = query.where(ReferralLevelSet.is_initial.is_(True))
        rows = db.session.execute(query.order_by(
            ReferralMembership.created_at, ReferralMembership.id
        )).all()
        parent_by_id = {node["user"].id: node for node in frontier}
        next_frontier = []
        for member, membership, _member_set in rows:
            if member.id in seen:
                continue
            parent = parent_by_id.get(_member_set.owner_id)
            if parent is None:
                continue
            seen.add(member.id)
            node = {
                "user": member,
                "membership": membership,
                "level": level,
                "children": [],
                "direct_referral_count": 0,
                "member_count": 0,
            }
            parent["children"].append(node)
            root["member_count"] += 1
            next_frontier.append(node)
        for node in frontier:
            node["direct_referral_count"] = len(node["children"])
        frontier = next_frontier
    for node in frontier:
        node["direct_referral_count"] = len(node["children"])

    # Counts describe active direct members of the selected branch's set for
    # the root and of each descendant's initial set, including beyond level 5.
    nodes = [root]
    pending = list(root["children"])
    while pending:
        node = pending.pop()
        nodes.append(node)
        pending.extend(node["children"])
    initial_sets = db.session.execute(select(
        ReferralLevelSet.owner_id, ReferralLevelSet.id
    ).where(
        ReferralLevelSet.tenant_id == viewer.tenant_id,
        ReferralLevelSet.owner_id.in_([node["user"].id for node in nodes]),
        ReferralLevelSet.is_initial.is_(True),
    )).all()
    count_set_ids = {entry.id, *(set_id for _owner_id, set_id in initial_sets)}
    counts = dict(db.session.execute(select(
        ReferralMembership.level_set_id, func.count(ReferralMembership.id)
    ).where(
        ReferralMembership.tenant_id == viewer.tenant_id,
        ReferralMembership.level_set_id.in_(count_set_ids),
        ReferralMembership.active.is_(True),
    ).group_by(ReferralMembership.level_set_id)).all()) if count_set_ids else {}
    initial_by_owner = {owner_id: set_id for owner_id, set_id in initial_sets}
    for node in nodes:
        set_id = entry.id if node is root else initial_by_owner.get(node["user"].id)
        node["direct_referral_count"] = int(counts.get(set_id, 0)) if set_id else 0
    return root

def lock_deposit_wallets(user, deposit):
    """Lock every affected wallet in one order before any deposit credit."""
    from . import ledger
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == deposit.id,
        ReferralDepositSnapshot.tenant_id == user.tenant_id))
    if not snapshot or snapshot.state != "ready":
        raise ServiceError("Deposit referral attribution requires administrator review.")
    ids = {user.id}
    for row in snapshot.recipients:
        uid = uuid.UUID(row["user_id"])
        beneficiary = db.session.get(User, uid)
        if not beneficiary or beneficiary.tenant_id != user.tenant_id:
            raise ServiceError("Invalid referral attribution requires review.")
        ids.add(uid)
    wallets = {uid: ledger.get_wallet_for_update(user_id=uid, tenant_id=user.tenant_id)
               for uid in sorted(ids, key=str)}
    return wallets[user.id]


def set_summary(user, entry):
    from sqlalchemy import func
    from ..models import ReferralAward
    members = downline(user, only_set=entry.id)
    rows = db.session.execute(select(ReferralAward.level, func.sum(ReferralAward.amount_cents))
        .where(ReferralAward.tenant_id == user.tenant_id, ReferralAward.level_set_id == entry.id,
               ReferralAward.beneficiary_id == user.id).group_by(ReferralAward.level)).all()
    return {"members": len(members), "earnings_by_level": dict(rows)}
