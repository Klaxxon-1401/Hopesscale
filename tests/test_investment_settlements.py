"""Daily accrual and authorized-date settlement regression tests."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual, InvestmentReturnSettlement, Transaction, Wallet
from app.services.investments import credit_due_returns, daily_return_amount_cents
from app.services.investment_returns import reconcile_verified_returns
from app.services.investment_returns import ZERO_COMPLETE_POLICY
from app.services.investments import investment_schedule
from app.services import ledger
from app.services.errors import ServiceError
import pytest
from tests.conftest import fund_wallet, make_user

UTC = timezone.utc


def position(app, monkeypatch, start):
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: start)
    user = make_user(email="settlement@example.com")
    deposit = fund_wallet(user, 100_000)
    return user, db.session.get(Investment, deposit.investment_id)


def test_accrual_settles_incrementally_only_on_authorized_dates(app, monkeypatch):
    start = datetime(2027, 1, 8, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    user_id, investment_id = user.id, investment.id
    before = user.wallet.available_balance_cents
    assert credit_due_returns(user_id=user_id, as_of=start + timedelta(days=1)).credited_cents == 0
    assert user.wallet.available_balance_cents == before
    first = credit_due_returns(user_id=user_id, as_of=datetime(2027, 1, 10, 0, tzinfo=UTC))
    amount = daily_return_amount_cents(investment.monthly_return_cents, start.date())
    assert (first.credited_count, first.credited_cents) == (1, amount)
    assert credit_due_returns(user_id=user_id, as_of=datetime(2027, 1, 10, 11, 59, tzinfo=UTC)).credited_count == 0
    second = credit_due_returns(user_id=user_id, as_of=datetime(2027, 1, 10, 12, tzinfo=UTC))
    assert second.credited_count == 1
    assert credit_due_returns(user_id=user_id, as_of=datetime(2027, 1, 10, 23, 59, tzinfo=UTC)).credited_count == 0
    with Session(db.engine) as fresh:
        batches = fresh.scalars(select(InvestmentReturnSettlement).where(
            InvestmentReturnSettlement.investment_id == investment_id)).all()
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert len(batches) == 2
        assert wallet.available_balance_cents == before + first.credited_cents + second.credited_cents
        assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment_id,
            InvestmentReturnAccrual.settlement_id.is_not(None))) == 2


def test_small_settlement_and_matured_position_are_not_stranded(app, monkeypatch):
    start = datetime(2027, 1, 24, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.term_months = 1
    db.session.commit()
    user_id, investment_id = user.id, investment.id
    result = credit_due_returns(user_id=user_id, as_of=datetime(2027, 1, 25, 12, tzinfo=UTC))
    assert 0 < result.credited_cents < 1500
    credit_due_returns(user_id=user_id, as_of=datetime(2027, 2, 24, 12, tzinfo=UTC))
    assert db.session.get(Investment, investment_id).status == "matured"
    final = credit_due_returns(user_id=user_id, as_of=datetime(2027, 2, 25, 0, tzinfo=UTC))
    assert final.credited_cents > 0
    assert credit_due_returns(user_id=user_id, as_of=datetime(2027, 2, 25, 23, 59, tzinfo=UTC)).credited_count == 0


def test_verified_historical_credit_is_not_paid_again(app, monkeypatch):
    start = datetime(2027, 1, 8, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.return_reconciliation_state = "review"
    investment.return_policy_version = None
    investment.daily_credits_credited = 1
    amount = daily_return_amount_cents(investment.monthly_return_cents, start.date())
    prior = ledger.credit(wallet=user.wallet, amount_cents=amount, kind="return",
                          description="Synthetic historical credit", investment_id=investment.id,
                          details={"credit_type": "daily_deposit_growth", "earning_date": start.date().isoformat(),
                                   "period_started_at": start.isoformat(),
                                   "eligible_at": (start + timedelta(days=1)).isoformat()},
                          settled_at=start + timedelta(days=1))
    db.session.commit()
    through = start + timedelta(days=2)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: through)
    with pytest.raises(ServiceError, match="Every historical return"):
        reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381,
            through=through, paid_coverage={}, unpaid_periods=[1, 2], approval_reference="test-review")
    assert investment.return_reconciliation_state == "review"
    reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381,
        through=through, paid_coverage={prior.id: [1]}, unpaid_periods=[2], approval_reference="test-review")
    before = user.wallet.available_balance_cents
    result = credit_due_returns(user_id=user.id, as_of=through)
    second = daily_return_amount_cents(investment.monthly_return_cents, (start + timedelta(days=1)).date())
    assert result.credited_cents == second
    assert user.wallet.available_balance_cents == before + second


def test_conflicting_equal_value_period_evidence_rolls_back(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.return_reconciliation_state = "review"
    investment.return_policy_version = None
    investment.daily_credits_credited = 1
    amount = daily_return_amount_cents(investment.monthly_return_cents, start.date())
    assert amount == daily_return_amount_cents(investment.monthly_return_cents, (start + timedelta(days=1)).date())
    second = start + timedelta(days=1)
    credit = ledger.credit(wallet=user.wallet, amount_cents=amount, kind="return", description="Historical",
        investment_id=investment.id, details={"credit_type": "daily_deposit_growth", "earning_date": second.date().isoformat(),
        "period_started_at": second.isoformat(), "eligible_at": (second + timedelta(days=1)).isoformat()},
        settled_at=second + timedelta(days=1))
    db.session.commit()
    through = start + timedelta(days=2)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: through)
    investment_id, credit_id, user_id = investment.id, credit.id, user.id
    with pytest.raises(ServiceError, match="evidence"):
        reconcile_verified_returns(investment_id=investment_id, verified_base_cents=12381, through=through,
            paid_coverage={credit_id: [1]}, unpaid_periods=[2], approval_reference="review")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Investment, investment_id).return_reconciliation_state == "review"
        assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment_id)) == 0
        assert fresh.get(Wallet, fresh.scalar(select(Wallet.id).where(Wallet.user_id == user_id))).available_balance_cents == amount + 5000


def test_matured_reconciliation_requires_complete_term(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.term_months = 1
    investment.status = "matured"
    investment.return_reconciliation_state = "review"
    investment.return_policy_version = None
    db.session.commit()
    cutoff = start + timedelta(days=10)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: cutoff)
    with pytest.raises(ServiceError, match="term end"):
        reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381, through=cutoff,
            paid_coverage={}, unpaid_periods=list(range(1, 11)), approval_reference="review")
    assert not db.session().in_transaction()
    assert investment.return_reconciliation_state == "review"


def test_matured_reconciliation_settles_complete_term(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.term_months = 1
    investment.status = "matured"
    investment.return_reconciliation_state = "review"
    investment.return_policy_version = None
    db.session.commit()
    end = datetime(2027, 2, 1, 12, tzinfo=UTC)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: end)
    reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381, through=end,
        paid_coverage={}, unpaid_periods=list(range(1, 32)), approval_reference="synthetic-review")
    result = credit_due_returns(user_id=user.id, as_of=datetime(2027, 2, 10, tzinfo=UTC))
    assert result.credited_cents == 12381
    with Session(db.engine) as fresh:
        assert fresh.get(Investment, investment.id).status == "matured"
        assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment.id,
            InvestmentReturnAccrual.settlement_id.is_not(None))) == 31


def test_spot_credit_cannot_be_reconciled_as_return(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.return_reconciliation_state = "review"
    amount = daily_return_amount_cents(investment.monthly_return_cents, start.date())
    credit = ledger.credit(wallet=user.wallet, amount_cents=amount, kind="return", description="Spot",
        investment_id=investment.id, details={"credit_type": "deposit_bonus"}, settled_at=start + timedelta(days=1))
    db.session.commit()
    through = start + timedelta(days=1)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: through)
    with pytest.raises(ServiceError, match="Spot bonuses"):
        reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381, through=through,
            paid_coverage={credit.id: [1]}, unpaid_periods=[], approval_reference="review")
    assert not db.session().in_transaction()
    assert investment.return_reconciliation_state == "review"


def test_explicit_cutoff_rejected_without_test_opt_in(app, monkeypatch):
    from app.services.investment_returns import process_returns
    app.config["ALLOW_TEST_RETURN_CUTOFFS"] = False
    with pytest.raises(ServiceError, match="controlled tests"):
        credit_due_returns(as_of=datetime(2099, 1, 10, tzinfo=UTC))
    with pytest.raises(ServiceError, match="controlled tests"):
        process_returns(cutoff=datetime(2099, 1, 10, tzinfo=UTC))


def test_zero_periods_complete_without_wallet_credit(app, monkeypatch):
    start = datetime(2027, 1, 8, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.monthly_return_base_cents = 1
    db.session.commit()
    before = user.wallet.available_balance_cents
    result = credit_due_returns(user_id=user.id, as_of=datetime(2027, 1, 10, 12, tzinfo=UTC))
    assert result.credited_count == 0
    with Session(db.engine) as fresh:
        rows = fresh.scalars(select(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == investment.id)).all()
        assert len(rows) == 2 and all(r.amount_cents == 0 and r.calculation_version == ZERO_COMPLETE_POLICY for r in rows)
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user.id)) == before
    schedule = investment_schedule(investment, include_paid=True)
    assert all(item.paid for item in schedule[:2])
    assert not any(item.paid for item in schedule[2:])
    assert credit_due_returns(user_id=user.id, as_of=datetime(2027, 1, 10, 23, tzinfo=UTC)).credited_count == 0


def test_wallet_dashboard_portfolio_show_consistent_cash_and_eligibility(app, client, monkeypatch):
    from flask import template_rendered
    from tests.conftest import login
    from app.services.wallet import request_withdrawal

    start = datetime(2027, 1, 8, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    ledger.credit(wallet=user.wallet, amount_cents=4000, kind="return", description="Synthetic settled return",
                  details={"credit_type": "daily_deposit_growth"}, settled_at=start)
    db.session.commit()
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: start.date().replace(day=10))
    request_withdrawal(user=user, amount_cents=1500)
    login(client, user.email)
    contexts = []
    def capture(sender, template, context, **extra):
        contexts.append(context)
    with template_rendered.connected_to(capture, app):
        for path in ("/wallet", "/dashboard", "/portfolio"):
            assert client.get(path).status_code == 200
    assert len(contexts) == 3
    for context in contexts:
        assert context["totals"]["available_cents"] == 7500
        assert context["totals"]["pending_cents"] == 1500
        assert context["eligible_earnings"]["scheduled_available_cents"] == 2500
        assert context["eligible_earnings"]["spot_locked_cents"] == 5000


@pytest.mark.parametrize("daily,monthly", [(1, 0), (0, 1)])
def test_legacy_cursor_without_linked_payments_remains_blocked(app, monkeypatch, daily, monthly):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.return_reconciliation_state = "review"
    investment.daily_credits_credited = daily
    investment.months_credited = monthly
    db.session.commit()
    investment_id = investment.id
    through = start + timedelta(days=2)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: through)
    with pytest.raises(ServiceError, match="cursor"):
        reconcile_verified_returns(investment_id=investment_id, verified_base_cents=12381, through=through,
            paid_coverage={}, unpaid_periods=[1, 2], approval_reference="review")
    with Session(db.engine) as fresh:
        assert fresh.get(Investment, investment_id).return_reconciliation_state == "review"
        assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual)) == 0


def test_legacy_cursor_conflicting_period_mapping_remains_blocked(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.return_reconciliation_state = "review"
    investment.daily_credits_credited = 1
    second = start + timedelta(days=1)
    credit = ledger.credit(wallet=user.wallet, amount_cents=400, kind="return", investment_id=investment.id,
        description="Historical", settled_at=second + timedelta(days=1),
        details={"credit_type": "daily_deposit_growth", "earning_date": second.date().isoformat(),
                 "period_started_at": second.isoformat(), "eligible_at": (second + timedelta(days=1)).isoformat()})
    db.session.commit()
    through = start + timedelta(days=2)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: through)
    with pytest.raises(ServiceError, match="cursor"):
        reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381, through=through,
            paid_coverage={credit.id: [2]}, unpaid_periods=[1], approval_reference="review")


def test_verified_legacy_monthly_cursor_can_be_reconciled(app, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=UTC)
    user, investment = position(app, monkeypatch, start)
    investment.term_months = 1
    investment.status = "matured"
    investment.return_reconciliation_state = "review"
    investment.months_credited = 1
    end = datetime(2027, 2, 1, 12, tzinfo=UTC)
    credit = ledger.credit(wallet=user.wallet, amount_cents=12381, kind="return", investment_id=investment.id,
        description="Historical monthly", settled_at=end, idempotency_key=f"return:{investment.id}:1",
        details={"month_number": 1, "scheduled_on": end.date().isoformat()})
    db.session.commit()
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: end)
    reconcile_verified_returns(investment_id=investment.id, verified_base_cents=12381, through=end,
        paid_coverage={credit.id: list(range(1, 32))}, unpaid_periods=[], approval_reference="review")
    from app.services.wallet import eligible_earnings_summary
    from app.services.financial_display import credited_earnings_summary
    assert eligible_earnings_summary(user)["daily_return_earned_cents"] == 12381
    assert credited_earnings_summary(user)["settled_return_cents"] == 12381
    assert credit_due_returns(user_id=user.id, as_of=datetime(2027, 2, 10, tzinfo=UTC)).credited_cents == 0
