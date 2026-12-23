"""Investment purchase, return settlement and portfolio projections."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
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


def _next_tier_payout(on_or_after: date, days: tuple[int, int]) -> date:
    """Return the next tier payout date on or after the supplied date."""
    month_start = date(on_or_after.year, on_or_after.month, 1)
    for offset in range(3):
        month = add_months(month_start, offset)
        for day in days:
            payout = month.replace(day=day)
            if payout >= on_or_after:
                return payout
    raise RuntimeError("Could not determine the next tier payout date.")


def _tier_maturity_date(start_on: date, term_months: int, days: tuple[int, int]) -> date:
    payout = _next_tier_payout(start_on, days)
    for _ in range(term_months * 2 - 1):
        payout = _next_tier_payout(payout + timedelta(days=1), days)
    return payout


def investment_schedule(investment: Investment, *, include_paid: bool = False) -> list[ScheduleItem]:
    """Return the contractual schedule for an investment.

    ``months_credited`` is the ledger's materialised cursor. A schedule item is
    marked paid when its month index is below that cursor.
    """
    items: list[ScheduleItem] = []
    if investment.monthly_return_base_cents is not None:
        monthly_cents = investment.monthly_return_cents
        installment_amounts = (monthly_cents // 2, monthly_cents - monthly_cents // 2)
        due_on = _next_tier_payout(investment.start_on, investment.payout_days)
        for index in range(investment.term_months * 2):
            paid = index < investment.installments_credited
            if include_paid or not paid:
                items.append(
                    ScheduleItem(
                        investment=investment,
                        month_number=index // 2 + 1,
                        due_on=due_on,
                        amount_cents=installment_amounts[index % 2],
                        paid=paid,
                        installment_number=index % 2 + 1,
                    )
                )
            due_on = _next_tier_payout(due_on + timedelta(days=1), investment.payout_days)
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
    investment: Investment, *, as_of: date | None = None
) -> dict[str, int | date | None]:
    """Return display-only progress toward the next scheduled installment.

    The monthly return is paid in two installments on the 10th and 25th.
    This calculates how much of the next installment has accrued between the
    previous schedule date (or account opening) and its due date. It does not
    create a ledger credit; the installment is credited once by
    ``credit_due_returns`` on its scheduled date.
    """
    if investment.status != "active":
        return {"accrued_cents": 0, "target_cents": 0, "daily_rate_cents": 0, "due_on": None}

    today = as_of or utc_today()
    schedule = investment_schedule(investment, include_paid=True)
    next_item = next((item for item in schedule if not item.paid), None)
    if next_item is None:
        return {"accrued_cents": 0, "target_cents": 0, "daily_rate_cents": 0, "due_on": None}

    previous_paid = [item for item in schedule if item.paid]
    period_start = previous_paid[-1].due_on if previous_paid else investment.start_on
    elapsed_days = max((today - period_start).days, 0)
    target_cents = int(next_item.amount_cents)
    # ₹13,000 per month is displayed using a 30-day average. The daily
    # amount is a progress indicator only; the full ₹6,500 installment is
    # still credited once on its 10th/25th scheduled date.
    daily_rate_cents = (int(investment.monthly_return_cents) + 15) // 30
    accrued_cents = min(target_cents, daily_rate_cents * elapsed_days)
    return {
        "accrued_cents": min(accrued_cents, target_cents),
        "target_cents": target_cents,
        "daily_rate_cents": daily_rate_cents,
        "due_on": next_item.due_on,
    }


def payout_accrual_summary(
    investments: Iterable[Investment], *, as_of: date | None = None
) -> dict[str, int]:
    """Aggregate display-only accrual progress across active accounts."""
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
    """Project scheduled payouts into calendar-month buckets for the chart."""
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
    if tier and amount_cents != tier.entry_amount_usd_cents:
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
        (monthly_return_base_cents * 10_000 + tier.entry_amount_usd_cents // 2)
        // tier.entry_amount_usd_cents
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
        installments_credited=0,
        status="active",
        start_on=today,
        matures_on=(
            _tier_maturity_date(today, term_months, tier.payout_days)
            if tier
            else add_months(today, term_months)
        ),
        # First payout is one month after opening; each settlement advances
        # this cursor without drifting if a job runs late.
        next_credit_on=_next_tier_payout(today, tier.payout_days) if tier else add_months(today, 1),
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
    """Open one independently scheduled tier account for a verified deposit.

    The caller owns the transaction and commits the deposit, spot bonus,
    account funding, referral credits, and account notification atomically.
    """
    tier = TIERS.get(user.tier_code)
    if tier is None:
        raise ServiceError("Choose a valid account tier before depositing.")
    amount_cents = deposit.amount_cents
    if amount_cents != tier.entry_amount_usd_cents:
        raise ServiceError(ACCOUNT_DEPOSIT_ERROR)
    if deposit.investment_id is not None:
        raise ServiceError("This deposit already has an account attached.")

    today = utc_today()
    monthly_return_base_cents = tier.monthly_return_usd_cents
    monthly_rate_bps = (
        monthly_return_base_cents * 10_000 + tier.entry_amount_usd_cents // 2
    ) // tier.entry_amount_usd_cents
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
        installments_credited=0,
        notice_seen=False,
        status="active",
        start_on=today,
        matures_on=_tier_maturity_date(today, tier.term_months, tier.payout_days),
        next_credit_on=_next_tier_payout(today, tier.payout_days),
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
    deposit.balance_after_cents = wallet.available_balance_cents
    deposit.details = {
        **deposit.details,
        "account_id": str(account.id),
        "account_tier": tier.code,
        "account_opened_at": utcnow().isoformat(),
        "first_payout_on": account.next_credit_on.isoformat(),
        "monthly_return_cents": account.monthly_return_cents,
    }
    return account


def _settle_one(investment: Investment) -> Transaction | None:
    """Credit exactly one scheduled installment. Caller owns the transaction."""
    if investment.status != "active":
        return None
    tier_schedule = (
        investment.monthly_return_base_cents is not None
    )
    total_payments = investment.term_months * (2 if tier_schedule else 1)
    payments_credited = (
        investment.installments_credited if tier_schedule else investment.months_credited
    )
    if payments_credited >= total_payments:
        investment.status = "matured"
        return None

    payment_number = payments_credited + 1
    month_number = (payment_number + 1) // 2 if tier_schedule else payment_number
    idempotency_key = (
        f"return:{investment.id}:installment:{payment_number}"
        if tier_schedule
        else f"return:{investment.id}:{payment_number}"
    )
    existing = ledger.find_by_idempotency_key(
        tenant_id=investment.tenant_id, key=idempotency_key
    )
    if existing is not None:
        raise ServiceError("This return period has already been settled.")

    monthly_cents = investment.monthly_return_cents
    amount_cents = (
        (monthly_cents // 2 if payment_number % 2 else monthly_cents - monthly_cents // 2)
        if tier_schedule
        else monthly_cents
    )
    if amount_cents <= 0:
        raise ServiceError("This investment's return amount is not positive.")

    wallet = ledger.get_wallet_for_update(
        user_id=investment.user_id, tenant_id=investment.tenant_id
    )
    scheduled_on = investment.next_credit_on
    transaction = ledger.credit(
        wallet=wallet,
        amount_cents=amount_cents,
        kind="return",
        description=(
            f"{investment.display_plan_name} return · month {month_number} "
            f"of {investment.term_months}"
            + (f" · installment {payment_number % 2 or 2}/2" if tier_schedule else "")
        ),
        investment_id=investment.id,
        details={
            "month_number": month_number,
            "installment_number": payment_number % 2 or 2,
            "scheduled_on": scheduled_on.isoformat(),
            "principal_cents": investment.principal_cents,
            "rate_bps": investment.monthly_rate_bps,
        },
        idempotency_key=idempotency_key,
        settled_at=utcnow(),
    )
    # Advance the materialised schedule cursor. Idempotency keys prevent a
    # retried job from paying the same month twice.
    if tier_schedule:
        investment.installments_credited += 1
        investment.months_credited = min(
            investment.term_months, investment.installments_credited // 2
        )
        investment.next_credit_on = _next_tier_payout(
            investment.next_credit_on + timedelta(days=1), investment.payout_days
        )
    else:
        investment.months_credited += 1
        investment.next_credit_on = add_months(investment.next_credit_on, 1)
    if payments_credited + 1 >= total_payments:
        investment.status = "matured"
    db.session.flush()
    return transaction


def credit_due_returns(
    *,
    tenant_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    as_of: date | None = None,
) -> SettlementResult:
    """Catch up all instalments due on or before ``as_of``.

    This is the function a production scheduler would call for every tenant.
    It is idempotent at the payment level via the return idempotency key.
    """
    as_of = as_of or utc_today()
    query = select(Investment).where(
        Investment.status == "active",
        Investment.next_credit_on <= as_of,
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
        while (
            investment.status == "active"
            and investment.next_credit_on <= as_of
            and investment.months_credited < investment.term_months
        ):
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
    """Credit one upcoming month early for demonstration purposes.

    Guarded by DEMO_MODE at the route and service layer. Production payouts
    must be driven by the scheduler using ``credit_due_returns`` instead.
    """
    if not current_app.config.get("DEMO_MODE"):
        raise ServiceError("Return simulation is disabled.", code="demo_disabled")

    investment = db.session.scalar(
        select(Investment)
        .where(
            Investment.id == investment_id,
            Investment.tenant_id == user.tenant_id,
            Investment.user_id == user.id,
        )
        .with_for_update()
    )
    if investment is None:
        raise ServiceError("Investment not found.", code="not_found")
    if investment.status != "active":
        raise ServiceError("This investment has already matured.")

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
