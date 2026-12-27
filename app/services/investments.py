"""Investment purchase, return settlement and portfolio projections."""

from __future__ import annotations

import calendar
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable

from flask import current_app
from sqlalchemy import func, select

from ..constants import ACCOUNT_DEPOSIT_ERROR, TIERS
from ..extensions import db
from ..models import Investment, Transaction, User, Wallet
from ..utils import add_months, utc_today, utcnow
from . import ledger
from .errors import ServiceError


@dataclass(slots=True)
class SettlementResult:
    credited_count: int
    credited_cents: int
    investments_matured: int


@dataclass(slots=True)
class ScheduleItem:
    investment: Investment
    month_number: int
    due_on: date
    amount_cents: int
    paid: bool
    installment_number: int = 1


def _as_utc(value: datetime) -> datetime:
    """Normalise SQLite-naive and timezone-aware timestamps to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_of_datetime(value: datetime | date | None) -> datetime:
    if value is None:
        return utcnow()
    if isinstance(value, datetime):
        return _as_utc(value)
    return datetime.combine(value, time.max, tzinfo=timezone.utc)


def _account_start_at(investment: Investment) -> datetime:
    """Return the approval/opening timestamp that anchors 24-hour credits."""
    source_deposit = investment.source_deposit
    started = (source_deposit.settled_at if source_deposit and source_deposit.settled_at
               else investment.created_at)
    return _as_utc(started)


def _account_term_end_at(investment: Investment) -> datetime:
    """Return the exact calendar-month maturity instant, preserving UTC time."""
    started = _account_start_at(investment)
    end_date = add_months(started.date(), investment.term_months)
    return started.replace(year=end_date.year, month=end_date.month, day=end_date.day)


def daily_return_amount_cents(monthly_return_cents: int, earning_day: date) -> int:
    """Allocate one month's return across its actual calendar days.

    The remainder cents are assigned to the earliest days of the month, so a
    complete 28/29/30/31-day calendar month sums exactly to monthly_return_cents.
    """
    days_in_month = calendar.monthrange(earning_day.year, earning_day.month)[1]
    base_cents, remainder_cents = divmod(int(monthly_return_cents), days_in_month)
    return base_cents + (1 if earning_day.day <= remainder_cents else 0)


def _daily_period_count(investment: Investment) -> int:
    start_at = _account_start_at(investment)
    end_at = _account_term_end_at(investment)
    return max(0, int((end_at - start_at).total_seconds() // 86400))


def investment_schedule(investment: Investment, *, include_paid: bool = False) -> list[ScheduleItem]:
    """Project completed 24-hour earning periods using verified base terms."""
    from .investment_returns import RETURN_POLICY, ZERO_COMPLETE_POLICY
    from ..models import InvestmentReturnAccrual
    if (investment.monthly_return_cents is None
            or investment.return_policy_version != RETURN_POLICY
            or investment.return_reconciliation_state != "ready"):
        return []
    start_at = _account_start_at(investment)
    paid = set(db.session.scalars(select(InvestmentReturnAccrual.period_index).where(
        InvestmentReturnAccrual.investment_id == investment.id,
        (InvestmentReturnAccrual.settlement_id.is_not(None)
         | InvestmentReturnAccrual.historical_transaction_id.is_not(None)
         | (InvestmentReturnAccrual.calculation_version == ZERO_COMPLETE_POLICY)),
    )))
    items = []
    for index in range(1, _daily_period_count(investment) + 1):
        if index in paid and not include_paid:
            continue
        start = start_at + timedelta(days=index - 1)
        due = start_at + timedelta(days=index)
        month_number = (start.year - start_at.year) * 12 + start.month - start_at.month + 1
        items.append(ScheduleItem(investment, month_number, due.date(),
            daily_return_amount_cents(investment.monthly_return_cents, start.date()),
            index in paid, index))
    return items

def payout_accrual_for_investment(
    investment: Investment, *, as_of: datetime | date | None = None
) -> dict[str, int | date | datetime | None]:
    """Report recorded unpaid accruals without changing wallet cash."""
    from ..models import InvestmentReturnAccrual
    cutoff = _as_of_datetime(as_of)
    unpaid = db.session.scalar(select(func.coalesce(func.sum(InvestmentReturnAccrual.amount_cents), 0)).where(
        InvestmentReturnAccrual.investment_id == investment.id,
        InvestmentReturnAccrual.period_ended_at <= cutoff,
        InvestmentReturnAccrual.settlement_id.is_(None),
        InvestmentReturnAccrual.historical_transaction_id.is_(None),
    ))
    rate = 0
    due = None
    if investment.status == "active" and investment.monthly_return_cents is not None:
        start = _account_start_at(investment)
        index = investment.accrued_periods
        due = start + timedelta(days=index + 1)
        if due <= _account_term_end_at(investment):
            rate = daily_return_amount_cents(investment.monthly_return_cents, (start + timedelta(days=index)).date())
        else:
            due = None
    return {"accrued_cents": int(unpaid or 0), "target_cents": rate,
            "daily_rate_cents": rate, "due_on": due.date() if due else None, "due_at": due}

def payout_accrual_summary(
    investments: Iterable[Investment], *, as_of: date | None = None
) -> dict[str, int]:
    """Aggregate estimated daily accrual not yet posted to active wallets."""
    accrued = 0
    daily_rate = 0
    target = 0
    for investment in investments:
        progress = payout_accrual_for_investment(investment, as_of=as_of)
        accrued += int(progress["accrued_cents"] or 0)
        daily_rate += int(progress["daily_rate_cents"] or 0)
        target += int(progress["target_cents"] or 0)
    return {"accrued_cents": accrued, "daily_rate_cents": daily_rate, "target_cents": target}


def upcoming_installments(
    investments: Iterable[Investment], *, limit: int = 6
) -> list[ScheduleItem]:
    due_items: list[ScheduleItem] = []
    for investment in investments:
        if investment.status != "active":
            continue
        due_items.extend(investment_schedule(investment))
    due_items.sort(key=lambda item: (item.due_on, item.investment.id))
    return due_items[:limit]


def projection_series(
    investments: Iterable[Investment], *, months: int = 12
) -> list[dict[str, int | str]]:
    """Project daily return credits into calendar-month buckets for the chart."""
    today = utc_today()
    buckets: dict[tuple[int, int], int] = defaultdict(int)
    start = date(today.year, today.month, 1)
    month_sequence = [add_months(start, offset) for offset in range(months)]

    for investment in investments:
        if investment.status != "active":
            continue
        for item in investment_schedule(investment):
            if item.due_on < today:
                continue
            if item.due_on >= add_months(start, months):
                continue
            buckets[(item.due_on.year, item.due_on.month)] += item.amount_cents

    return [
        {
            "month": month.strftime("%b"),
            "year": month.year,
            "label": month.strftime("%b %Y"),
            "amount_cents": buckets.get((month.year, month.month), 0),
        }
        for month in month_sequence
    ]


def get_user_investments(user: User) -> list[Investment]:
    return list(
        db.session.scalars(
            select(Investment)
            .where(
                Investment.tenant_id == user.tenant_id,
                Investment.user_id == user.id,
            )
            .order_by(Investment.created_at.desc())
        ).all()
    )


def create_investment(*, user: User, plan_code: str, amount_cents: int) -> Investment:
    """Debit wallet cash, open a position and distribute referral commissions.

    The investment debit and all commissions are one database transaction.
    Either the position and every associated ledger entry exist, or none do.
    """
    tier = TIERS.get(plan_code)
    if tier is None:
        raise ServiceError("This plan has no approved daily-return base.")
    from .investment_returns import RETURN_POLICY
    plan_name = tier.name
    term_months = tier.term_months
    if amount_cents < tier.entry_amount_usd_cents:
        raise ServiceError(ACCOUNT_DEPOSIT_ERROR)
    if amount_cents > 5_000_000_00:  # $5m prototype guard rail
        raise ServiceError("Amount exceeds the prototype position limit.")

    wallet = ledger.get_wallet_for_update(user_id=user.id, tenant_id=user.tenant_id)
    if wallet.available_balance_cents < amount_cents:
        raise ServiceError("Add funds to your wallet before investing.")

    today = utc_today()
    monthly_return_base_cents = tier.monthly_return_usd_cents
    monthly_rate_bps = (monthly_return_base_cents * 10_000 + 100_000 // 2) // 100_000
    investment = Investment(
        tenant_id=user.tenant_id,
        user_id=user.id,
        plan_code=tier.code,
        plan_name=plan_name,
        principal_cents=amount_cents,
        monthly_rate_bps=monthly_rate_bps,
        monthly_return_base_cents=monthly_return_base_cents,
        return_policy_version=RETURN_POLICY,
        return_reconciliation_state="ready",
        accrued_periods=0,
        term_months=term_months,
        daily_credits_credited=0,
        status="active",
        start_on=today,
        matures_on=add_months(today, term_months),
        next_credit_on=(utcnow() + timedelta(hours=24)).date(),
    )
    db.session.add(investment)
    db.session.flush()

    ledger.debit(
        wallet=wallet,
        amount_cents=amount_cents,
        kind="investment",
        description=f"{plan_name} allocation",
        investment_id=investment.id,
        details={
            "plan_code": tier.code,
            "term_months": term_months,
        },
    )

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return investment


def create_account_from_verified_deposit(
    *, user: User, deposit: Transaction, wallet: Wallet
) -> Investment:
    """Open a tier account whose return is credited in daily 24-hour periods.

    The deposit settlement timestamp anchors the first daily credit. Nothing is
    credited at approval; the first return becomes eligible 24 hours later.
    The caller commits the deposit, bonus, investment debit and referral credits
    atomically.
    """
    tier = TIERS.get(user.tier_code)
    if tier is None:
        raise ServiceError("Choose a valid account tier before depositing.")
    amount_cents = deposit.amount_cents
    if amount_cents < tier.entry_amount_usd_cents:
        raise ServiceError(ACCOUNT_DEPOSIT_ERROR)
    if deposit.investment_id is not None:
        raise ServiceError("This deposit already has an account attached.")

    approval_at = _as_utc(deposit.settled_at or utcnow())
    from .investment_returns import RETURN_POLICY
    term_end_date = add_months(approval_at.date(), tier.term_months)
    first_daily_due_at = approval_at + timedelta(hours=24)
    monthly_return_base_cents = tier.monthly_return_usd_cents
    monthly_rate_bps = (
        monthly_return_base_cents * 10_000 + 100_000 // 2
    ) // 100_000
    account = Investment(
        tenant_id=user.tenant_id,
        user_id=user.id,
        source_deposit_id=deposit.id,
        plan_code=tier.code,
        plan_name=tier.name,
        principal_cents=amount_cents,
        monthly_rate_bps=monthly_rate_bps,
        monthly_return_base_cents=monthly_return_base_cents,
        return_policy_version=RETURN_POLICY,
        return_reconciliation_state="ready",
        accrued_periods=0,
        term_months=tier.term_months,
        months_credited=0,
        daily_credits_credited=0,
        notice_seen=False,
        status="active",
        start_on=approval_at.date(),
        matures_on=term_end_date,
        next_credit_on=first_daily_due_at.date(),
        created_at=approval_at,
        updated_at=approval_at,
    )
    db.session.add(account)
    db.session.flush()

    ledger.debit(
        wallet=wallet,
        amount_cents=amount_cents,
        kind="investment",
        description=f"Funded {tier.name} account from verified deposit",
        investment_id=account.id,
        details={
            "account_id": str(account.id),
            "source_deposit_id": str(deposit.id),
            "tier_code": tier.code,
            "term_months": tier.term_months,
        },
        idempotency_key=f"tier-account-funding:{deposit.id}",
    )
    deposit.investment_id = account.id
    deposit.details = {
        **deposit.details,
        "account_id": str(account.id),
        "account_tier": tier.code,
        "account_opened_at": approval_at.isoformat(),
        "first_daily_credit_at": first_daily_due_at.isoformat(),
        "daily_return_basis": "calendar_month_days",
        "monthly_return_cents": account.monthly_return_cents,
    }
    return account

def credit_due_returns(
    *, tenant_id: uuid.UUID | None = None, user_id: uuid.UUID | None = None,
    as_of: datetime | date | None = None,
) -> SettlementResult:
    """Accrue daily and settle only on the authorized UTC dates."""
    from .investment_returns import process_returns
    if as_of is not None and not (
        current_app.testing and current_app.config.get("ALLOW_TEST_RETURN_CUTOFFS", False)
    ):
        raise ServiceError("Explicit return cutoffs are available only in controlled tests.")
    try:
        cutoff = _as_of_datetime(as_of)
        count, cents, matured = process_returns(
            tenant_id=tenant_id, user_id=user_id, cutoff=cutoff if as_of is not None else None
        )
        if as_of is None and count and _as_of_datetime(None).date() != cutoff.date():
            raise ServiceError("Settlement crossed the UTC date boundary; retry on an authorized date.")
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return SettlementResult(count, cents, matured)


def demo_simulate_next_return(*, user: User, investment_id: uuid.UUID) -> Transaction:
    """Run the same authorized settlement process in demo mode."""
    if not current_app.config.get("DEMO_MODE"):
        raise ServiceError("Return simulation is disabled.", code="demo_disabled")
    result = credit_due_returns(tenant_id=user.tenant_id, user_id=user.id)
    if not result.credited_count:
        raise ServiceError("No investment return is ready for settlement.")
    transaction = db.session.scalar(select(Transaction).where(
        Transaction.tenant_id == user.tenant_id, Transaction.user_id == user.id,
        Transaction.investment_id == investment_id, Transaction.kind == "return",
        Transaction.idempotency_key.like(f"investment-settlement:{investment_id}:%"),
    ).order_by(Transaction.settled_at.desc()).limit(1))
    if transaction is None:
        raise ServiceError("No investment return is ready for settlement.")
    return transaction

def portfolio_summary(user: User) -> dict:
    investments = get_user_investments(user)
    active = [inv for inv in investments if inv.status == "active"]
    active_principal = sum(inv.principal_cents for inv in active)

    returns_earned = db.session.scalar(
        select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "return",
            Transaction.status == "completed",
        )
    )
    returns_earned = int(returns_earned or 0)
    monthly_income = sum(inv.monthly_return_cents or 0 for inv in active)
    accrual = payout_accrual_summary(investments)

    allocations = (
        [{"code": "position", "name": "Active positions", "amount_cents": active_principal, "percent": 100}]
        if active_principal
        else []
    )

    projection = projection_series(active)
    return {
        "investments": investments,
        "active": active,
        "active_principal_cents": active_principal,
        "returns_earned_cents": returns_earned,
        "monthly_income_cents": monthly_income,
        "unsettled_return_cents": accrual["accrued_cents"],
        "allocations": allocations,
        "next_installments": upcoming_installments(active, limit=6),
        "projection": projection,
        "projection_max_cents": max((item["amount_cents"] for item in projection), default=0),
        "active_count": len(active),
    }
