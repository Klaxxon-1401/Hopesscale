"""Referral graph traversal and commission distribution."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, or_, select

from ..constants import REFERRAL_RATES_BPS, REFERRAL_RATES_BY_TIER
from ..extensions import db
from ..models import (
    Investment,
    DepositReferralCommission,
    Referral,
    ReferralCommission,
    ReferralLevelSet,
    Transaction,
    User,
)
from ..utils import basis_points
from . import ledger
from .errors import ServiceError


@dataclass(slots=True)
class NetworkMember:
    user: User
    level: int
    joined_at: datetime
    portfolio_cents: int = 0
    earned_from_member_cents: int = 0


@dataclass(slots=True)
class ReferralOverview:
    total_earned_cents: int = 0
    historical_unassigned_cents: int = 0
    downline_count: int = 0
    direct_count: int = 0
    max_depth: int = 0
    by_level: list[dict] = field(default_factory=list)
    members: list[NetworkMember] = field(default_factory=list)
    recent_commissions: list[Transaction] = field(default_factory=list)


def _direct_referral(investor_id: uuid.UUID, tenant_id: uuid.UUID) -> Referral | None:
    return db.session.scalar(
        select(Referral).where(
            Referral.referred_user_id == investor_id,
            Referral.tenant_id == tenant_id,
            Referral.status == "active",
        )
    )


def upline_chain(investor: User, *, max_levels: int = 5) -> list[tuple[int, User]]:
    from .referral_sets import recipients_for
    return [(row["level"], db.session.get(User, uuid.UUID(row["user_id"])))
            for row in recipients_for(investor) if row["level"] <= max_levels]


def pay_commissions_for_investment(investor: User, investment: Investment):
    """Investment creation is not a separate qualifying commission event."""
    if investment.source_deposit_id is not None:
        return []
    raise ServiceError("Investment-linked commissions require manual review.")


def pay_commissions_for_deposit(investor: User, deposit: Transaction) -> list[DepositReferralCommission]:
    from ..models import ReferralAward, ReferralDepositSnapshot
    locked = db.session.scalar(select(Transaction).where(
        Transaction.id == deposit.id, Transaction.tenant_id == investor.tenant_id,
        Transaction.user_id == investor.id, Transaction.kind == "deposit"
    ).with_for_update().execution_options(populate_existing=True))
    if not locked or locked.status != "completed":
        raise ServiceError("Only a verified completed deposit can generate commissions.")
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == locked.id,
        ReferralDepositSnapshot.tenant_id == investor.tenant_id))
    if not snapshot or snapshot.state != "ready":
        raise ServiceError("Deposit referral attribution requires administrator review.")
    existing_legacy = db.session.scalars(select(DepositReferralCommission).where(
        DepositReferralCommission.deposit_id == locked.id)).all()
    awards = db.session.scalars(select(ReferralAward).where(ReferralAward.deposit_id == locked.id)).all()
    if existing_legacy:
        if {r.transaction_id for r in existing_legacy} != {a.transaction_id for a in awards}:
            raise ServiceError("Historical deposit commissions require manual review.")
        return []
    # A legacy investment-linked payout must not be paid again as a deposit.
    legacy = db.session.scalar(select(ReferralCommission.id).join(
        Investment, ReferralCommission.investment_id == Investment.id
    ).where(or_(Investment.source_deposit_id == locked.id,
                Investment.id == locked.investment_id)).limit(1))
    if legacy or awards:
        raise ServiceError("Historical commission evidence requires manual review.")

    recipients = snapshot.recipients
    seen = set()
    planned = []
    for row in recipients:
        uid = uuid.UUID(row["user_id"])
        level = int(row["level"])
        beneficiary = db.session.get(User, uid)
        if (uid in seen or uid == investor.id or not 1 <= level <= 5 or not beneficiary
                or (row.get("beneficiary_tenant_id") and
                    uuid.UUID(row["beneficiary_tenant_id"]) != beneficiary.tenant_id)):
            raise ServiceError("Invalid referral attribution requires review.")
        seen.add(uid)
        rate = REFERRAL_RATES_BY_TIER.get(beneficiary.tier_code, REFERRAL_RATES_BPS)[level - 1]
        amount = basis_points(locked.amount_cents, rate)
        if amount > 0:
            set_id = uuid.UUID(row["set_id"])
            set_tenant_id = uuid.UUID(row["set_tenant_id"]) if row.get("set_tenant_id") else db.session.scalar(
                select(ReferralLevelSet.tenant_id).where(ReferralLevelSet.id == set_id)
            )
            if set_tenant_id is None:
                raise ServiceError("Referral set attribution requires administrator review.")
            planned.append((uid, beneficiary.tenant_id, set_id, set_tenant_id, level, rate, amount))
    # Lock wallets in a deterministic order within the approval transaction.
    beneficiary_tenants = {
        uid: db.session.get(User, uid).tenant_id for uid in seen
    }
    wallets = {
        uid: ledger.get_wallet_for_update(user_id=uid, tenant_id=beneficiary_tenants[uid])
        for uid in sorted(seen, key=str)
    }
    records = []
    for uid, beneficiary_tenant_id, set_id, set_tenant_id, level, rate, amount in planned:
        tx = ledger.credit(wallet=wallets[uid], amount_cents=amount, kind="referral",
            description=f"Level {level} commission from {investor.private_name}'s verified deposit",
            details={"level": level, "rate_bps": rate, "source_user_id": str(investor.id),
                     "source_deposit_id": str(locked.id), "level_set_id": str(set_id),
                     "deposit_amount_cents": locked.amount_cents},
            idempotency_key=f"referral:deposit:{locked.id}:{uid}")
        record = DepositReferralCommission(tenant_id=investor.tenant_id, beneficiary_id=uid,
            beneficiary_tenant_id=beneficiary_tenant_id,
            source_user_id=investor.id, deposit_id=locked.id, transaction_id=tx.id,
            level=level, rate_bps=rate, amount_cents=amount)
        db.session.add(record)
        db.session.add(ReferralAward(tenant_id=investor.tenant_id, deposit_id=locked.id,
            beneficiary_id=uid, beneficiary_tenant_id=beneficiary_tenant_id,
            level_set_id=set_id, level_set_tenant_id=set_tenant_id, transaction_id=tx.id,
            level=level, rate_bps=rate, amount_cents=amount))
        records.append(record)
    db.session.flush()
    return records


def get_referral_overview(user: User, *, max_levels: int = 5) -> ReferralOverview:
    """Build the current user's five-level downline and earnings summary."""
    from .referral_sets import downline
    discovered = downline(user, max_levels=max_levels)

    member_ids = [member_id for member_id, _, _ in discovered]
    users: dict[uuid.UUID, User] = {}
    portfolio_by_user: dict[uuid.UUID, int] = {}
    earned_by_source: dict[uuid.UUID, int] = {}

    if member_ids:
        user_rows = db.session.scalars(
            select(User).where(
                User.id.in_(member_ids),
            )
        ).all()
        users = {row.id: row for row in user_rows}

        portfolio_rows = db.session.execute(
            select(Investment.user_id, func.coalesce(func.sum(Investment.principal_cents), 0))
            .where(
                Investment.user_id.in_(member_ids),
                Investment.status.in_(("active", "matured")),
            )
            .group_by(Investment.user_id)
        ).all()
        portfolio_by_user = {row[0]: int(row[1]) for row in portfolio_rows}

        commission_rows = db.session.execute(
            select(
                ReferralCommission.source_user_id,
                func.coalesce(func.sum(ReferralCommission.amount_cents), 0),
            )
            .where(
                ReferralCommission.beneficiary_id == user.id,
                ReferralCommission.source_user_id.in_(member_ids),
            )
            .group_by(ReferralCommission.source_user_id)
        ).all()
        deposit_commission_rows = db.session.execute(
            select(
                DepositReferralCommission.source_user_id,
                func.coalesce(func.sum(DepositReferralCommission.amount_cents), 0),
            )
            .where(
                DepositReferralCommission.beneficiary_id == user.id,
                DepositReferralCommission.source_user_id.in_(member_ids),
            )
            .group_by(DepositReferralCommission.source_user_id)
        ).all()
        earned_by_source = defaultdict(int)
        for source_id, cents in [*commission_rows, *deposit_commission_rows]:
            earned_by_source[source_id] += int(cents)

    members: list[NetworkMember] = []
    for member_id, level, joined_at in discovered:
        member_user = users.get(member_id)
        if member_user is None:
            continue
        members.append(
            NetworkMember(
                user=member_user,
                level=level,
                joined_at=joined_at,
                portfolio_cents=portfolio_by_user.get(member_id, 0),
                earned_from_member_cents=earned_by_source.get(member_id, 0),
            )
        )
    members.sort(key=lambda member: (member.level, member.joined_at))

    earnings_rows = db.session.execute(
        select(
            ReferralCommission.level,
            func.coalesce(func.sum(ReferralCommission.amount_cents), 0),
        )
        .where(
            ReferralCommission.beneficiary_id == user.id,
        )
        .group_by(ReferralCommission.level)
    ).all()
    deposit_earnings_rows = db.session.execute(
        select(
            DepositReferralCommission.level,
            func.coalesce(func.sum(DepositReferralCommission.amount_cents), 0),
        )
        .where(
            DepositReferralCommission.beneficiary_id == user.id,
        )
        .group_by(DepositReferralCommission.level)
    ).all()
    earnings_by_level: dict[int, int] = defaultdict(int)
    for level, cents in [*earnings_rows, *deposit_earnings_rows]:
        earnings_by_level[int(level)] += int(cents)
    count_by_level = {
        level: sum(1 for member in members if member.level == level)
        for level in range(1, max_levels + 1)
    }

    user_rates = REFERRAL_RATES_BY_TIER.get(user.tier_code, REFERRAL_RATES_BPS)
    by_level = [
        {
            "level": level,
            "rate_bps": user_rates[level - 1],
            "rate_percent": f"{user_rates[level - 1] / 100:.2f}%",
            "members": count_by_level[level],
            "earnings_cents": earnings_by_level.get(level, 0),
        }
        for level in range(1, max_levels + 1)
    ]

    recent_commissions = db.session.scalars(
        select(Transaction)
        .where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "referral",
            Transaction.status == "completed",
        )
        .order_by(Transaction.created_at.desc())
        .limit(5)
    ).all()

    from ..models import ReferralAward
    awarded_transaction_ids = set(db.session.scalars(select(ReferralAward.transaction_id).where(
        ReferralAward.beneficiary_id == user.id,
    )).all())
    historical_by_transaction = {}
    for transaction_id, cents in db.session.execute(
        select(ReferralCommission.transaction_id, ReferralCommission.amount_cents).where(
            ReferralCommission.beneficiary_id == user.id,
        )
    ).all():
        if transaction_id not in awarded_transaction_ids:
            historical_by_transaction[transaction_id] = int(cents)
    for transaction_id, cents in db.session.execute(
        select(DepositReferralCommission.transaction_id, DepositReferralCommission.amount_cents).where(
            DepositReferralCommission.beneficiary_id == user.id,
        )
    ).all():
        if transaction_id not in awarded_transaction_ids:
            historical_by_transaction[transaction_id] = int(cents)

    return ReferralOverview(
        total_earned_cents=sum(earnings_by_level.values()),
        historical_unassigned_cents=sum(historical_by_transaction.values()),
        downline_count=len(members),
        direct_count=count_by_level[1],
        max_depth=max((member.level for member in members), default=0),
        by_level=by_level,
        members=members,
        recent_commissions=list(recent_commissions),
    )


def total_referral_earnings(user: User) -> int:
    investment_total = db.session.scalar(
        select(func.coalesce(func.sum(ReferralCommission.amount_cents), 0)).where(
            ReferralCommission.beneficiary_id == user.id,
        )
    )
    deposit_total = db.session.scalar(
        select(func.coalesce(func.sum(DepositReferralCommission.amount_cents), 0)).where(
            DepositReferralCommission.beneficiary_id == user.id,
        )
    )
    return int(investment_total or 0) + int(deposit_total or 0)
