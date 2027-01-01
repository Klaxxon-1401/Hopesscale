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
                                .with_for_update().execution_options(populate_existing=True))
    if tenant is None:
        raise ServiceError("Workspace not found.")
    return tenant


def lock_tenants(tenant_ids):
    for tenant_id in sorted({tenant_id for tenant_id in tenant_ids if tenant_id is not None}, key=str):
        lock_tenant(tenant_id)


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
    target_tenant_id = db.session.scalar(select(ReferralLevelSet.tenant_id).where(
        ReferralLevelSet.id == set_id
    ))
    if target_tenant_id is None:
        raise ServiceError("This request is not pending.")
    lock_tenant(target_tenant_id)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == target_tenant_id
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
    target_tenant_id = db.session.scalar(select(ReferralLevelSet.tenant_id).where(
        ReferralLevelSet.id == set_id
    ))
    if target_tenant_id is None:
        raise ServiceError("This set cannot be changed.")
    lock_tenant(target_tenant_id)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == target_tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    expected = "approved" if suspended else "suspended"
    if not entry or entry.status != expected:
        raise ServiceError("This set cannot be changed.")
    entry.status = "suspended" if suspended else "approved"
    audit(admin, "set_" + entry.status, entry.id)
    return entry


def _validate_mapping_target(member, target, *, lock=False):
    if member.id == target.owner_id:
        raise ServiceError("A member cannot be mapped to their own referral set.")
    if target.status != "approved":
        raise ServiceError("Choose an approved referral set.")
    seen = {member.id}
    path = []
    owner_id = target.owner_id
    while owner_id is not None:
        if owner_id in seen:
            raise ServiceError("Referral mapping would create a circular relationship.")
        seen.add(owner_id)
        path.append(owner_id)
        membership_query = select(ReferralMembership).where(
            ReferralMembership.user_id == owner_id,
        )
        if lock:
            membership_query = membership_query.with_for_update().execution_options(populate_existing=True)
        parent_membership = db.session.scalar(membership_query)
        if parent_membership is None:
            break
        set_query = select(ReferralLevelSet).where(
            ReferralLevelSet.id == parent_membership.level_set_id,
            ReferralLevelSet.tenant_id == parent_membership.tenant_id,
        )
        if lock:
            set_query = set_query.with_for_update().execution_options(populate_existing=True)
        parent_set = db.session.scalar(set_query)
        if parent_set is None:
            raise ServiceError("The existing referral ancestry requires administrator review.")
        owner_id = parent_set.owner_id
    return path


def _mapping_digest(member_id, target, current_membership, ancestry):
    import hashlib
    import json
    payload = {
        "member_id": str(member_id),
        "target_set_id": str(target.id),
        "target_tenant_id": str(target.tenant_id),
        "current_set_id": str(current_membership.level_set_id) if current_membership else None,
        "current_set_tenant_id": str(current_membership.tenant_id) if current_membership else None,
        "ancestry": [str(item) for item in ancestry],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def preview_mapping(admin, member_id, set_id):
    require_admin(admin)
    member = db.session.get(User, member_id)
    target = db.session.get(ReferralLevelSet, set_id)
    if member is None or target is None:
        raise ServiceError("Choose an existing member and referral set.")
    membership = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == member.id
    ))
    ancestry = _validate_mapping_target(member, target)
    downstream = downline(member, max_levels=5)
    downstream_members = [
        {"user": db.session.get(User, user_id), "level": level, "joined_at": joined_at}
        for user_id, level, joined_at in downstream
    ]
    return {
        "member": member,
        "target_set": target,
        "membership": membership,
        "ancestry": [db.session.get(User, item) for item in ancestry],
        "digest": _mapping_digest(member.id, target, membership, ancestry),
        "downstream_count": len(downstream_members),
        "downstream_members": downstream_members,
    }


def map_member(admin, member_id, set_id, *, reason, expected_digest):
    require_admin(admin)
    reason = (reason or "").strip()
    if not reason or len(reason) > 500:
        raise ServiceError("Enter a mapping reason of 1–500 characters.")
    target_tenant_id = db.session.scalar(select(ReferralLevelSet.tenant_id).where(
        ReferralLevelSet.id == set_id
    ))
    member_tenant_id = db.session.scalar(select(User.tenant_id).where(User.id == member_id))
    if target_tenant_id is None or member_tenant_id is None:
        raise ServiceError("Choose an existing member and referral set.")
    lock_tenants((member_tenant_id, target_tenant_id))
    member = db.session.scalar(select(User).where(User.id == member_id).with_for_update()
                                .execution_options(populate_existing=True))
    target = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == target_tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    if member is None or target is None:
        raise ServiceError("The selected member or referral set is no longer available.")
    if member.tenant_id != member_tenant_id:
        raise ServiceError("The member workspace changed. Refresh the mapping preview.")
    membership = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == member.id
    ).with_for_update().execution_options(populate_existing=True))
    ancestry = _validate_mapping_target(member, target, lock=True)
    digest = _mapping_digest(member.id, target, membership, ancestry)
    if digest != expected_digest:
        raise ServiceError("The referral hierarchy changed. Review the mapping preview again.")
    previous_id = membership.level_set_id if membership else None
    previous_tenant_id = membership.tenant_id if membership else None
    if membership is None:
        membership = ReferralMembership(
            tenant_id=target.tenant_id,
            member_tenant_id=member.tenant_id,
            user_id=member.id,
            level_set_id=target.id,
            code_used=target.code or "",
            active=True,
        )
        db.session.add(membership)
        action = "member_mapped"
    else:
        if membership.level_set_id == target.id and membership.tenant_id == target.tenant_id:
            raise ServiceError("This member already belongs to the selected referral set.")
        membership.tenant_id = target.tenant_id
        membership.level_set_id = target.id
        membership.code_used = target.code or membership.code_used
        action = "parent_corrected"
    audit(admin, action, member.id, {
        "reason": reason,
        "previous_set_id": str(previous_id) if previous_id else None,
        "previous_set_tenant_id": str(previous_tenant_id) if previous_tenant_id else None,
        "new_set_id": str(target.id),
        "new_set_tenant_id": str(target.tenant_id),
        "member_tenant_id": str(member.tenant_id),
    })
    return membership


def correct_parent(admin, member_id, set_id, *, reason):
    require_admin(admin)
    member_tenant_id = db.session.scalar(select(User.tenant_id).where(User.id == member_id))
    target_tenant_id = db.session.scalar(select(ReferralLevelSet.tenant_id).where(
        ReferralLevelSet.id == set_id
    ))
    if member_tenant_id is None or target_tenant_id is None:
        raise ServiceError("Invalid referral membership or target set.")
    lock_tenants((member_tenant_id, target_tenant_id))
    member = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == member_id
    ).with_for_update().execution_options(populate_existing=True))
    target = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.id == set_id, ReferralLevelSet.tenant_id == target_tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    if not member or not target:
        raise ServiceError("Invalid referral membership or target set.")
    if not reason or not reason.strip() or len(reason.strip()) > 500:
        raise ServiceError("Enter a parent-correction reason of 1–500 characters.")
    member_user = db.session.get(User, member_id)
    if member_user is None:
        raise ServiceError("The member is no longer available.")
    _validate_mapping_target(member_user, target, lock=True)
    previous = member.level_set_id
    previous_tenant_id = member.tenant_id
    member.level_set_id = target.id
    member.tenant_id = target.tenant_id
    audit(admin, "parent_corrected", member.user_id, {
        "reason": reason.strip(),
        "previous_set": str(previous),
        "previous_set_tenant_id": str(previous_tenant_id),
        "new_set": str(target.id),
        "new_set_tenant_id": str(target.tenant_id),
        "member_tenant_id": str(member.member_tenant_id),
    })
    return member


def recipients_for(user, *, lock=False):
    """Walk initial invitations upward; an additional set starts a separate branch.

    Suspension blocks new invitations, while existing members retain eligibility.
    """
    recipients = []
    seen = {user.id}
    current = user.id
    for level in range(1, 6):
        membership_query = select(ReferralMembership).where(
            ReferralMembership.user_id == current,
            ReferralMembership.active.is_(True),
        )
        if lock:
            membership_query = membership_query.with_for_update().execution_options(populate_existing=True)
        membership = db.session.scalar(membership_query)
        set_query = select(ReferralLevelSet).where(
            ReferralLevelSet.id == membership.level_set_id,
            ReferralLevelSet.tenant_id == membership.tenant_id,
        ) if membership else None
        if lock and set_query is not None:
            set_query = set_query.with_for_update().execution_options(populate_existing=True)
        entry = db.session.scalar(set_query) if set_query is not None else None
        if entry is None:
            break
        owner = db.session.get(User, entry.owner_id)
        if entry.status not in ("approved", "suspended") or not owner or owner.id in seen:
            raise ServiceError("Referral graph requires administrator review.")
        seen.add(owner.id)
        if owner.status != "active":
            break
        recipients.append({"user_id": str(owner.id), "beneficiary_tenant_id": str(owner.tenant_id),
                           "set_id": str(entry.id), "set_tenant_id": str(entry.tenant_id), "level": level})
        if not entry.is_initial:
            break
        current = owner.id
    return recipients


def snapshot_deposit(user, deposit):
    lock_tenant(user.tenant_id)
    locked_user = db.session.scalar(select(User).where(
        User.id == user.id, User.tenant_id == user.tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    if locked_user is None:
        raise ServiceError("The deposit member is no longer available.")
    snapshot = ReferralDepositSnapshot(tenant_id=user.tenant_id, deposit_id=deposit.id,
                                       state="ready", recipients=recipients_for(user, lock=True))
    db.session.add(snapshot)
    return snapshot


def attribution_digest(recipients):
    import hashlib
    import json
    return hashlib.sha256(json.dumps(recipients, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def review_snapshot(admin, deposit_id, expected_digest):
    require_admin(admin)
    source_tenant_id = db.session.scalar(select(Transaction.tenant_id).where(
        Transaction.id == deposit_id
    ))
    if source_tenant_id is None:
        raise ServiceError("This deposit attribution is not awaiting review.")
    lock_tenant(source_tenant_id)
    deposit = db.session.scalar(select(Transaction).where(
        Transaction.id == deposit_id, Transaction.tenant_id == source_tenant_id
    ).with_for_update().execution_options(populate_existing=True))
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == deposit_id,
        ReferralDepositSnapshot.tenant_id == source_tenant_id))
    if not deposit or deposit.kind != "deposit" or deposit.status != "pending" or not snapshot:
        raise ServiceError("This deposit attribution is not awaiting review.")
    proposed = recipients_for(db.session.get(User, deposit.user_id), lock=True)
    if attribution_digest(proposed) != expected_digest:
        raise ServiceError("The referral chain changed. Review it again.")
    previous = snapshot.recipients
    snapshot.recipients = proposed
    snapshot.state = "ready"
    snapshot.reviewed_by_id = admin.id
    audit(admin, "attribution_reviewed", deposit.id, {"previous": previous, "recipients": snapshot.recipients})


def change_initial_code(user, code, actor):
    require_admin(actor)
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
            ReferralLevelSet.owner_id == owner_id,
            ReferralMembership.tenant_id == ReferralLevelSet.tenant_id,
            User.tenant_id == ReferralMembership.member_tenant_id,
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


def set_tree(viewer, entry, *, max_levels: int | None = 5):
    """Build one set's hierarchy, optionally including display-only deeper levels.

    The selected set supplies level one. Deeper levels follow only each member's
    initial set, matching the existing referral-set boundary rules. Inactive
    memberships remain visible as inactive leaf nodes; they are not traversed.
    """
    is_global_admin = viewer.role == "admin" and viewer.status == "active"
    if not is_global_admin and (entry.tenant_id != viewer.tenant_id or entry.owner_id != viewer.id):
        raise ServiceError("That referral set is not available in this workspace.")
    owner = db.session.scalar(select(User).where(
        User.id == entry.owner_id, User.tenant_id == entry.tenant_id,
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

    if max_levels is not None:
        try:
            max_levels = max(0, int(max_levels))
        except (TypeError, ValueError):
            max_levels = 5
    seen = {owner.id}
    frontier = [root]
    level = 1
    while max_levels is None or level <= max_levels:
        owner_ids = [node["user"].id for node in frontier if node["membership"] is None
                     or node["membership"].active]
        if not owner_ids:
            break
        query = select(User, ReferralMembership, ReferralLevelSet).join(
            ReferralMembership, ReferralMembership.user_id == User.id
        ).join(ReferralLevelSet, ReferralLevelSet.id == ReferralMembership.level_set_id).where(
            User.tenant_id == ReferralMembership.member_tenant_id,
            ReferralMembership.tenant_id == ReferralLevelSet.tenant_id,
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
                "commission_eligible": level <= 5,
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
        level += 1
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
        ReferralLevelSet.owner_id.in_([node["user"].id for node in nodes]),
        ReferralLevelSet.is_initial.is_(True),
    )).all()
    count_set_ids = {entry.id, *(set_id for _owner_id, set_id in initial_sets)}
    counts = dict(db.session.execute(select(
        ReferralMembership.level_set_id, func.count(ReferralMembership.id)
    ).where(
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
    tenant_by_id = {user.id: user.tenant_id}
    for row in snapshot.recipients:
        uid = uuid.UUID(row["user_id"])
        beneficiary = db.session.get(User, uid)
        saved_tenant_id = row.get("beneficiary_tenant_id")
        if (not beneficiary or (saved_tenant_id and
                uuid.UUID(saved_tenant_id) != beneficiary.tenant_id)):
            raise ServiceError("Invalid referral attribution requires review.")
        tenant_by_id[uid] = beneficiary.tenant_id
    wallets = {
        uid: ledger.get_wallet_for_update(user_id=uid, tenant_id=tenant_by_id[uid])
        for uid in sorted(tenant_by_id, key=str)
    }
    return wallets[user.id]


def set_summary(user, entry):
    from sqlalchemy import func
    from ..models import ReferralAward
    members = downline(user, only_set=entry.id)
    rows = db.session.execute(select(ReferralAward.level, func.sum(ReferralAward.amount_cents))
        .where(ReferralAward.level_set_id == entry.id,
               ReferralAward.beneficiary_id == user.id).group_by(ReferralAward.level)).all()
    return {"members": len(members), "earnings_by_level": dict(rows)}
