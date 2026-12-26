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

from ..constants import ACCOUNT_DEPOSIT_ERROR, PLANS, TIERS, Plan
from ..extensions import db
from ..models import Investment, Transaction, User, Wallet
from ..utils import add_months, utc_today, utcnow
from . import ledger
from .errors import ServiceError
from .referrals import pay_commissions_for_investment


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
    """Return daily 24-hour credits for deposit-funded accounts.

    Each daily credit is due exactly 24 hours after the previous period began.
    Legacy non-tier positions retain their original monthly schedule.
    """
    items: list[ScheduleItem] = []
    if investment.monthly_return_base_cents is not None:
        start_at = _account_start_at(investment)
        total_days = _daily_period_count(investment)
        credited = int(investment.daily_credits_credited or 0)
        for index in range(1, total_days + 1):
            paid = index <= credited
            if not include_paid and paid:
                continue
            period_start = start_at + timedelta(days=index - 1)
            due_at = start_at + timedelta(days=index)
            earning_day = period_start.date()
            month_number = (
                (earning_day.year - start_at.year) * 12
                + earning_day.month - start_at.month
                + 1
            )
            items.append(
                ScheduleItem(
                    investment=investment,
                    month_number=month_number,
                    due_on=due_at.date(),
                    amount_cents=daily_return_amount_cents(
                        investment.monthly_return_cents, earning_day
                    ),
                    paid=paid,
                    installment_number=index,
                )
            )
        return items

    for index in range(investment.term_months):
        paid = index < investment.months_credited
        if not include_paid and paid:
            continue
        due_on = add_months(investment.start_on, index + 1)
        items.append(
            ScheduleItem(
                investment=investment,
                month_number=index + 1,
                due_on=due_on,
                amount_cents=investment.monthly_return_cents,
                paid=paid,
            )
        )
    return items


def payout_accrual_for_investment(
    investment: Investment, *, as_of: datetime | date | None = None
) -> dict[str, int | date | datetime | None]:
    """Describe due-but-not-yet-posted daily credits and the next daily amount."""
    if investment.status != "active":
        return {
            "accrued_cents": 0, "target_cents": 0, "daily_rate_cents": 0,
            "due_on": None, "due_at": None,
        }

    if investment.monthly_return_base_cents is not None:
        now = _as_of_datetime(as_of)
        start_at = _account_start_at(investment)
        term_end_at = _account_term_end_at(investment)
        next_index = int(investment.daily_credits_credited or 0) + 1
        due_at = start_at + timedelta(days=next_index)
        if due_at > term_end_at:
            return {
                "accrued_cents": 0, "target_cents": 0, "daily_rate_cents": 0,
                "due_on": None, "due_at": None,
            }

        daily_rate_cents = daily_return_amount_cents(
            investment.monthly_return_cents,
            (start_at + timedelta(days=next_index - 1)).date(),
        )
        accrued_cents = 0
        index = next_index
        while True:
            candidate_due = start_at + timedelta(days=index)
            if candidate_due > now or candidate_due > term_end_at:
                break
            earning_day = (start_at + timedelta(days=index - 1)).date()
            accrued_cents += daily_return_amount_cents(
                investment.monthly_return_cents, earning_day
            )
            index += 1
        return {
            "accrued_cents": accrued_cents,
            "target_cents": daily_rate_cents,
            "daily_rate_cents": daily_rate_cents,
            "due_on": due_at.date(),
            "due_at": due_at,
        }

    # Legacy, non-deposit-funded positions retain their original monthly model.
    today = _as_of_datetime(as_of).date()
    due_on = add_months(investment.start_on, investment.months_credited + 1)
    monthly_cents = int(investment.monthly_return_cents)
    elapsed = max((today - investment.start_on).days, 0)
    daily_rate_cents = (monthly_cents + 15) // 30
    accrued_cents = min(monthly_cents, daily_rate_cents * elapsed)
    return {
        "accrued_cents": accrued_cents,
        "target_cents": monthly_cents,
        "daily_rate_cents": daily_rate_cents,
        "due_on": due_on,
        "due_at": None,
    }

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


def _plan_for_code(plan_code: str) -> Plan:
    plan = PLANS.get(plan_code)
    if plan is None:
        raise ServiceError("Choose one of the available plans.")
    return plan


def create_investment(*, user: User, plan_code: str, amount_cents: int) -> Investment:
    """Debit wallet cash, open a position and distribute referral commissions.

    The investment debit and all commissions are one database transaction.
    Either the position and every associated ledger entry exist, or none do.
    """
    tier = TIERS.get(plan_code)
    plan = _plan_for_code(plan_code) if tier is None else None
    plan_name = tier.name if tier else plan.name
    term_months = tier.term_months if tier else plan.term_months
    if tier and amount_cents < tier.entry_amount_usd_cents:
        raise ServiceError(ACCOUNT_DEPOSIT_ERROR)
    if plan and amount_cents < plan.min_cents:
        raise ServiceError(f"{plan_name} requires at least ${plan.min_cents / 100:,.0f}.")
    if amount_cents > 5_000_000_00:  # $5m prototype guard rail
        raise ServiceError("Amount exceeds the prototype position limit.")

    wallet = ledger.get_wallet_for_update(user_id=user.id, tenant_id=user.tenant_id)
    if wallet.available_balance_cents < amount_cents:
        raise ServiceError("Add funds to your wallet before investing.")

    today = utc_today()
    monthly_return_base_cents = tier.monthly_return_usd_cents if tier else None
    monthly_rate_bps = (
        (monthly_return_base_cents * 10_000 + 100_000 // 2)
        // 100_000
        if tier
        else plan.monthly_rate_bps
    )
    investment = Investment(
        tenant_id=user.tenant_id,
        user_id=user.id,
        plan_code=tier.code if tier else plan.code,
        plan_name=plan_name,
        principal_cents=amount_cents,
        monthly_rate_bps=monthly_rate_bps,
        monthly_return_base_cents=monthly_return_base_cents,
        term_months=term_months,
        daily_credits_credited=0,
        status="active",
        start_on=today,
        matures_on=add_months(today, term_months),
        next_credit_on=(utcnow() + timedelta(hours=24)).date() if tier else add_months(today, 1),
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
            "plan_code": tier.code if tier else plan.code,
            "term_months": term_months,
        },
    )

    # Current account tiers pay referral commissions when the source deposit
    # is verified. Preserve position-triggered commissions for legacy plans.
    if tier is None:
        pay_commissions_for_investment(user, investment)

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

def _settle_one(investment: Investment) -> Transaction | None:
    """Credit one legacy monthly return. Current deposit-tier accounts use daily credits."""
    if investment.status != "active":
        return None
    payment_number = investment.months_credited + 1
    if payment_number > investment.term_months:
        investment.status = "matured"
        return None
    idempotency_key = f"return:{investment.id}:{payment_number}"
    existing = ledger.find_by_idempotency_key(tenant_id=investment.tenant_id, key=idempotency_key)
    if existing is not None:
        raise ServiceError("This return period has already been settled.")
    amount_cents = int(investment.monthly_return_cents)
    if amount_cents <= 0:
        raise ServiceError("This investment's return amount is not positive.")
    wallet = ledger.get_wallet_for_update(user_id=investment.user_id, tenant_id=investment.tenant_id)
    scheduled_on = investment.next_credit_on
    transaction = ledger.credit(
        wallet=wallet,
        amount_cents=amount_cents,
        kind="return",
        description=f"{investment.display_plan_name} return · month {payment_number} of {investment.term_months}",
        investment_id=investment.id,
        details={
            "month_number": payment_number,
            "scheduled_on": scheduled_on.isoformat(),
            "principal_cents": investment.principal_cents,
            "rate_bps": investment.monthly_rate_bps,
        },
        idempotency_key=idempotency_key,
        settled_at=utcnow(),
    )
    investment.months_credited += 1
    investment.next_credit_on = add_months(investment.next_credit_on, 1)
    if investment.months_credited >= investment.term_months:
        investment.status = "matured"
    db.session.flush()
    return transaction


def _credit_due_daily_returns(investment: Investment, cutoff: datetime) -> tuple[int, int, bool]:
    """Materialise every completed 24-hour return period through ``cutoff``."""
    start_at = _account_start_at(investment)
    term_end_at = _account_term_end_at(investment)
    eligible_through = min(cutoff, term_end_at)
    credited_count = 0
    credited_cents = 0
    total_periods = _daily_period_count(investment)

    while investment.daily_credits_credited < total_periods:
        period_index = investment.daily_credits_credited + 1
        period_start = start_at + timedelta(days=period_index - 1)
        due_at = start_at + timedelta(days=period_index)
        if due_at > eligible_through:
            break

        earning_day = period_start.date()
        amount_cents = daily_return_amount_cents(investment.monthly_return_cents, earning_day)
        idempotency_key = f"daily-return:{investment.id}:{earning_day.isoformat()}"
        existing = ledger.find_by_idempotency_key(tenant_id=investment.tenant_id, key=idempotency_key)
        if existing is None:
            wallet = ledger.get_wallet_for_update(
                user_id=investment.user_id, tenant_id=investment.tenant_id
            )
            ledger.credit(
                wallet=wallet,
                amount_cents=amount_cents,
                kind="return",
                description=f"{investment.display_plan_name} daily return · {earning_day.isoformat()}",
                investment_id=investment.id,
                details={
                    "credit_type": "daily_deposit_growth",
                    "earning_date": earning_day.isoformat(),
                    "period_started_at": period_start.isoformat(),
                    "eligible_at": due_at.isoformat(),
                    "principal_cents": investment.principal_cents,
                    "monthly_return_cents": investment.monthly_return_cents,
                    "days_in_calendar_month": calendar.monthrange(earning_day.year, earning_day.month)[1],
                    "rate_bps": investment.monthly_rate_bps,
                },
                idempotency_key=idempotency_key,
                settled_at=utcnow(),
            )
            credited_count += 1
            credited_cents += amount_cents

        investment.daily_credits_credited = period_index
        db.session.flush()

    matured_now = False
    if cutoff >= term_end_at and investment.daily_credits_credited >= total_periods:
        investment.status = "matured"
        investment.months_credited = investment.term_months
        investment.next_credit_on = term_end_at.date()
        matured_now = True
    else:
        next_due_at = start_at + timedelta(days=investment.daily_credits_credited + 1)
        investment.next_credit_on = next_due_at.date()
    return credited_count, credited_cents, matured_now

def credit_due_returns(
    *,
    tenant_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    as_of: datetime | date | None = None,
) -> SettlementResult:
    """Credit daily tier returns after each completed 24-hour period.

    Legacy non-tier investments retain their monthly settlement. Each daily
    tier credit is individually idempotent, so repeated requests or scheduler
    catch-up runs cannot double-credit a day.
    """
    cutoff = _as_of_datetime(as_of)
    query = select(Investment).where(
        Investment.status == "active",
        Investment.next_credit_on <= cutoff.date(),
    )
    if tenant_id is not None:
        query = query.where(Investment.tenant_id == tenant_id)
    if user_id is not None:
        query = query.where(Investment.user_id == user_id)
    query = query.order_by(Investment.next_credit_on).with_for_update()

    investments = db.session.scalars(query).all()
    credited_count = 0
    credited_cents = 0
    matured = 0
    for investment in investments:
        if investment.monthly_return_base_cents is not None:
            count, cents, matured_now = _credit_due_daily_returns(investment, cutoff)
            credited_count += count
            credited_cents += cents
            matured += int(matured_now)
            continue

        # Legacy positions continue to settle monthly. The scheduler's date
        # cutoff is intentionally retained for these older records only.
        while investment.status == "active" and investment.next_credit_on <= cutoff.date():
            was_active = investment.status == "active"
            transaction = _settle_one(investment)
            if transaction is None:
                break
            credited_count += 1
            credited_cents += transaction.amount_cents
            if was_active and investment.status == "matured":
                matured += 1

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return SettlementResult(
        credited_count=credited_count,
        credited_cents=credited_cents,
        investments_matured=matured,
    )

def demo_simulate_next_return(*, user: User, investment_id: uuid.UUID) -> Transaction:
    """Development-only helper that never bypasses the 24-hour daily rule."""
    if not current_app.config.get("DEMO_MODE"):
        raise ServiceError("Return simulation is disabled.", code="demo_disabled")
    investment = db.session.scalar(
        select(Investment).where(
            Investment.id == investment_id,
            Investment.tenant_id == user.tenant_id,
            Investment.user_id == user.id,
        ).with_for_update()
    )
    if investment is None:
        raise ServiceError("Investment not found.", code="not_found")
    if investment.status != "active":
        raise ServiceError("This investment has already matured.")
    if investment.monthly_return_base_cents is not None:
        before = int(investment.daily_credits_credited or 0)
        result = credit_due_returns(tenant_id=user.tenant_id, user_id=user.id, as_of=utcnow())
        db.session.refresh(investment)
        if investment.daily_credits_credited <= before or result.credited_count <= 0:
            raise ServiceError("The next daily return is credited only after a complete 24-hour period.")
        transaction = db.session.scalar(
            select(Transaction).where(
                Transaction.investment_id == investment.id,
                Transaction.kind == "return",
                Transaction.idempotency_key.like(f"daily-return:{investment.id}:%"),
            ).order_by(Transaction.settled_at.desc()).limit(1)
        )
        if transaction is None:
            raise ServiceError("No daily return is ready to settle.")
        return transaction
    transaction = _settle_one(investment)
    if transaction is None:
        raise ServiceError("No return is available to settle.")
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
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
    monthly_income = sum(inv.monthly_return_cents for inv in active)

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
        "allocations": allocations,
        "next_installments": upcoming_installments(active, limit=6),
        "projection": projection,
        "projection_max_cents": max((item["amount_cents"] for item in projection), default=0),
        "active_count": len(active),
    }
