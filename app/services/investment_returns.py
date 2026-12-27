"""Daily accrual and UTC settlement of verified investment returns."""

from datetime import timedelta
import uuid

from sqlalchemy import and_, or_, select
from flask import current_app

from ..extensions import db
from ..models import Investment, InvestmentReturnAccrual, InvestmentReturnSettlement
from ..models.base import utcnow
from . import ledger
from .errors import ServiceError

RETURN_POLICY = "base-calendar-v1"
# A zero-cent period is complete when recorded. This versioned marker keeps
# that fact durable without a financial transaction or a schema migration.
ZERO_COMPLETE_POLICY = "base-calendar-v1:zero-complete"
SETTLEMENT_DAYS = (10, 25)


def _accrue(investment, cutoff):
    from .investments import _account_start_at, _account_term_end_at, _daily_period_count, daily_return_amount_cents

    start = _account_start_at(investment)
    end = _account_term_end_at(investment)
    total = _daily_period_count(investment)
    count = 0
    while investment.accrued_periods < total:
        index = investment.accrued_periods + 1
        period_start = start + timedelta(days=index - 1)
        period_end = start + timedelta(days=index)
        if period_end > min(cutoff, end):
            break
        amount = daily_return_amount_cents(investment.monthly_return_cents, period_start.date())
        db.session.add(InvestmentReturnAccrual(
            tenant_id=investment.tenant_id, investment_id=investment.id,
            period_index=index, period_started_at=period_start, period_ended_at=period_end,
            amount_cents=amount, calculation_version=ZERO_COMPLETE_POLICY if amount == 0 else RETURN_POLICY,
        ))
        investment.accrued_periods = index
        count += 1
    if cutoff >= end and investment.accrued_periods >= total:
        investment.status = "matured"
        investment.next_credit_on = end.date()
    else:
        investment.next_credit_on = (start + timedelta(days=investment.accrued_periods + 1)).date()
    db.session.flush()
    return count


def _settle(investment, cutoff):
    if cutoff.day not in SETTLEMENT_DAYS:
        return 0, 0
    # Older accruals may predate the zero-complete marker.
    zeros = db.session.scalars(select(InvestmentReturnAccrual).where(
        InvestmentReturnAccrual.investment_id == investment.id,
        InvestmentReturnAccrual.period_ended_at <= cutoff,
        InvestmentReturnAccrual.amount_cents == 0,
        InvestmentReturnAccrual.calculation_version == RETURN_POLICY,
    ).with_for_update()).all()
    for row in zeros:
        row.calculation_version = ZERO_COMPLETE_POLICY
    accruals = db.session.scalars(select(InvestmentReturnAccrual).where(
        InvestmentReturnAccrual.tenant_id == investment.tenant_id,
        InvestmentReturnAccrual.investment_id == investment.id,
        InvestmentReturnAccrual.period_ended_at <= cutoff,
        InvestmentReturnAccrual.settlement_id.is_(None),
        InvestmentReturnAccrual.historical_transaction_id.is_(None),
        InvestmentReturnAccrual.amount_cents > 0,
    ).order_by(InvestmentReturnAccrual.period_index).with_for_update()
      .execution_options(populate_existing=True)).all()
    amount = sum(row.amount_cents for row in accruals)
    if not amount:
        return 0, 0
    wallet = ledger.get_wallet_for_update(user_id=investment.user_id, tenant_id=investment.tenant_id)
    batch_id = uuid.uuid4()
    credit = ledger.credit(
        wallet=wallet, amount_cents=amount, kind="return", investment_id=investment.id,
        description="Settled investment returns",
        details={"credit_type": "daily_deposit_growth", "settlement_id": str(batch_id),
                 "settlement_date": cutoff.date().isoformat(),
                 "first_period": accruals[0].period_index, "last_period": accruals[-1].period_index},
        idempotency_key=f"investment-settlement:{investment.id}:{batch_id}", settled_at=cutoff,
    )
    batch = InvestmentReturnSettlement(
        id=batch_id, tenant_id=investment.tenant_id, investment_id=investment.id,
        settlement_date=cutoff.date(), cutoff_at=cutoff, amount_cents=amount, transaction_id=credit.id,
    )
    db.session.add(batch)
    db.session.flush()
    for row in accruals:
        row.settlement_id = batch_id
    db.session.flush()
    return 1, amount


def process_returns(*, tenant_id=None, user_id=None, cutoff=None):
    """Caller owns the transaction. Existing positions must be reconciled first."""
    if cutoff is not None and not (
        current_app.testing and current_app.config.get("ALLOW_TEST_RETURN_CUTOFFS", False)
    ):
        raise ServiceError("Explicit return cutoffs are available only in controlled tests.")
    cutoff = cutoff or utcnow()
    if cutoff.tzinfo is None:
        raise ValueError("Return cutoff must be timezone-aware.")
    from datetime import timezone
    cutoff = cutoff.astimezone(timezone.utc)
    query = select(Investment).where(
        Investment.status.in_(("active", "matured")),
        Investment.return_reconciliation_state == "ready",
        Investment.return_policy_version == RETURN_POLICY,
        Investment.monthly_return_base_cents.is_not(None),
    )
    due = and_(Investment.status == "active", Investment.next_credit_on <= cutoff.date())
    if cutoff.day in SETTLEMENT_DAYS:
        unpaid = select(InvestmentReturnAccrual.id).where(
            InvestmentReturnAccrual.investment_id == Investment.id,
            InvestmentReturnAccrual.tenant_id == Investment.tenant_id,
            InvestmentReturnAccrual.period_ended_at <= cutoff,
            or_(InvestmentReturnAccrual.amount_cents > 0,
                InvestmentReturnAccrual.calculation_version == RETURN_POLICY),
            InvestmentReturnAccrual.settlement_id.is_(None),
            InvestmentReturnAccrual.historical_transaction_id.is_(None),
        ).exists()
        query = query.where(or_(due, unpaid))
    else:
        query = query.where(due)
    if tenant_id is not None:
        query = query.where(Investment.tenant_id == tenant_id)
    if user_id is not None:
        query = query.where(Investment.user_id == user_id)
    investments = db.session.scalars(query.order_by(Investment.id).with_for_update()
                                    .execution_options(populate_existing=True)).all()
    credits = cents = matured = 0
    for investment in investments:
        was_active = investment.status == "active"
        _accrue(investment, cutoff)
        count, amount = _settle(investment, cutoff)
        credits += count
        cents += amount
        matured += int(was_active and investment.status == "matured")
    return credits, cents, matured


def reconcile_verified_returns(*, investment_id, verified_base_cents, through,
                               paid_coverage, unpaid_periods, approval_reference):
    """Apply an explicitly reviewed mapping in its own transaction.

    paid_coverage maps existing transaction IDs to period indices. The reviewer
    must account for every completed period and every linked return. No wallet
    balance or historical transaction is changed. No automatic caller exists.
    """
    from datetime import timezone
    from .investments import _as_utc
    from ..models import Transaction

    if (not approval_reference or len(approval_reference) > 160 or verified_base_cents <= 0
            or through.tzinfo is None or through > utcnow()):
        raise ServiceError("A verified base, past cutoff and approval reference are required.")
    through = through.astimezone(timezone.utc)
    try:
        investment = db.session.scalar(select(Investment).where(Investment.id == investment_id)
            .with_for_update().execution_options(populate_existing=True))
        if investment is None or investment.return_reconciliation_state != "review":
            raise ServiceError("Investment is not awaiting reconciliation.")
        if investment.status not in ("active", "matured") or investment.accrued_periods:
            raise ServiceError("Investment requires manual review.")
        if investment.monthly_return_base_cents not in (None, verified_base_cents):
            raise ServiceError("Verified base conflicts with stored terms.")
        existing = db.session.scalars(select(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment_id)).all()
        if existing:
            raise ServiceError("Existing accruals require manual review.")
        credits = db.session.scalars(select(Transaction).where(
            Transaction.investment_id == investment_id, Transaction.tenant_id == investment.tenant_id,
            Transaction.user_id == investment.user_id, Transaction.kind == "return",
            Transaction.direction == "credit", Transaction.status == "completed",
        )).all()
        if {row.id for row in credits} != set(paid_coverage):
            raise ServiceError("Every historical return must have verified coverage.")
        # Legacy cursors are evidence of prior payment even when ledger links
        # are missing. Never turn their periods into new unpaid accruals.
        daily_cursor = investment.daily_credits_credited or 0
        month_cursor = investment.months_credited or 0
        from .investments import _daily_period_count
        if (daily_cursor < 0 or month_cursor < 0 or daily_cursor > _daily_period_count(investment)
                or month_cursor > investment.term_months):
            raise ServiceError("Invalid legacy payment cursor; manual review required.")
        daily_indices = set()
        month_numbers = set()
        for credit in credits:
            details = credit.details or {}
            if details.get("credit_type") == "daily_deposit_growth":
                daily_indices.update(paid_coverage[credit.id])
            elif type(details.get("month_number")) is int:
                month_numbers.add(details["month_number"])
        if daily_indices != set(range(1, daily_cursor + 1)):
            raise ServiceError("Legacy daily cursor lacks matching payment evidence.")
        if month_numbers != set(range(1, month_cursor + 1)):
            # The former daily processor also set months_credited to the full
            # term on maturity. Complete daily coverage corroborates that case.
            completed_daily_term = (investment.status == "matured" and month_cursor == investment.term_months
                and daily_cursor > 0 and set(range(1, daily_cursor + 1)) == daily_indices)
            if not completed_daily_term:
                raise ServiceError("Legacy monthly cursor lacks matching payment evidence.")
        if any(row.settled_at is None or _as_utc(row.settled_at) > through for row in credits):
            raise ServiceError("Historical credit falls outside the reviewed cutoff.")
        investment.monthly_return_base_cents = verified_base_cents
        from .investments import _account_term_end_at
        if investment.status == "matured" and through < _account_term_end_at(investment):
            raise ServiceError("Matured investment requires a cutoff at or after its term end.")
        _accrue(investment, through)
        accruals = db.session.scalars(select(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment_id)).all()
        by_index = {row.period_index: row for row in accruals}
        if daily_cursor and daily_cursor > len(by_index):
            raise ServiceError("Legacy daily cursor exceeds the reviewed periods.")
        if month_cursor and not month_numbers and len(daily_indices) != len(by_index):
            raise ServiceError("Legacy monthly cursor lacks complete daily coverage.")
        assigned = set(unpaid_periods)
        if len(assigned) != len(unpaid_periods):
            raise ServiceError("Duplicate unpaid period.")
        for credit in credits:
            details = credit.details or {}
            if details.get("credit_type") == "deposit_bonus":
                raise ServiceError("Spot bonuses cannot be mapped to investment returns.")
            periods = list(paid_coverage[credit.id])
            if not periods or len(set(periods)) != len(periods) or assigned.intersection(periods):
                raise ServiceError("Historical period coverage overlaps.")
            if any(index not in by_index for index in periods):
                raise ServiceError("Historical period is outside the reviewed cutoff.")
            if any(_as_utc(by_index[index].period_ended_at) > _as_utc(credit.settled_at) for index in periods):
                raise ServiceError("Historical credit predates its covered period.")
            if sum(by_index[index].amount_cents for index in periods) != credit.amount_cents:
                raise ServiceError("Historical amount does not match verified periods.")
            _validate_credit_evidence(credit, periods, by_index, investment)
            assigned.update(periods)
            for index in periods:
                by_index[index].historical_transaction_id = credit.id
        if assigned != set(by_index):
            raise ServiceError("Every completed period must be explicitly classified.")
        investment.return_policy_version = RETURN_POLICY
        investment.return_reconciliation_reference = approval_reference
        investment.return_reconciliation_state = "ready"
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def _validate_credit_evidence(credit, periods, by_index, investment):
    """Require independently recorded period evidence, never amount matching alone."""
    from datetime import datetime
    from .investments import _as_utc

    details = credit.details or {}
    if details.get("credit_type") == "daily_deposit_growth" and len(periods) == 1:
        row = by_index[periods[0]]
        try:
            started = datetime.fromisoformat(details["period_started_at"])
            eligible = datetime.fromisoformat(details["eligible_at"])
            valid = (started.tzinfo is not None and eligible.tzinfo is not None
                     and details["earning_date"] == _as_utc(row.period_started_at).date().isoformat()
                     and _as_utc(started) == _as_utc(row.period_started_at)
                     and _as_utc(eligible) == _as_utc(row.period_ended_at)
                     and details.get("principal_cents", investment.principal_cents) == investment.principal_cents
                     and details.get("monthly_return_cents", investment.monthly_return_cents) == investment.monthly_return_cents
                     and details.get("rate_bps", investment.monthly_rate_bps) == investment.monthly_rate_bps)
        except (KeyError, TypeError, ValueError):
            valid = False
        expected_key = f"daily-return:{credit.investment_id}:{_as_utc(row.period_started_at).date().isoformat()}"
        if valid and credit.idempotency_key in (None, expected_key):
            return
    elif details.get("credit_type") is None and type(details.get("month_number")) is int:
        # Legacy monthly postings can cover only the exact anniversary's
        # daily periods, and only when their recorded amount also matches.
        from .investments import _account_start_at
        from ..utils import add_months
        number = details["month_number"]
        if 1 <= number <= investment.term_months:
            start = _account_start_at(investment)
            previous = start
            for _ in range(number):
                due_date = add_months(previous.date(), 1)
                due = previous.replace(year=due_date.year, month=due_date.month, day=due_date.day)
                if _ + 1 < number:
                    previous = due
            expected = {index for index, row in by_index.items()
                        if previous < _as_utc(row.period_ended_at) <= due}
            if (details.get("scheduled_on") == due.date().isoformat()
                    and credit.idempotency_key in (None, f"return:{credit.investment_id}:{number}")
                    and details.get("principal_cents", investment.principal_cents) == investment.principal_cents
                    and details.get("rate_bps", investment.monthly_rate_bps) == investment.monthly_rate_bps
                    and set(periods) == expected):
                return
    raise ServiceError("Historical period evidence is missing or conflicting; manual review required.")
