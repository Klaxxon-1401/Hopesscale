"""PostgreSQL settlement locking and rollback using synthetic positions."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual, InvestmentReturnSettlement, Transaction, Wallet
from app.services.investment_returns import RETURN_POLICY
from app.services.investments import credit_due_returns

pytestmark = pytest.mark.postgres_concurrency
START = datetime(2027, 1, 8, 12, tzinfo=timezone.utc)
SETTLE = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)


@pytest.fixture
def pg_position(pg_app, pg_member):
    with pg_app.app_context():
        position = Investment(
            tenant_id=pg_member[1], user_id=pg_member[0], plan_code="finpulse",
            plan_name="Synthetic", principal_cents=100_000, monthly_rate_bps=1238,
            monthly_return_base_cents=12381, term_months=15, status="active",
            start_on=START.date(), matures_on=START.date().replace(year=2028, month=4),
            next_credit_on=START.date(), created_at=START, updated_at=START,
            return_policy_version=RETURN_POLICY, return_reconciliation_state="ready",
        )
        db.session.add(position)
        db.session.commit()
        return position.id


def test_concurrent_settlement_is_once(pg_app, pg_member, pg_position, pg_race):
    def settle():
        return credit_due_returns(user_id=pg_member[0], as_of=SETTLE).credited_cents

    results = pg_race(settle, settle)
    assert all(status == "ok" for status, _ in results)
    assert sum(value for _, value in results) > 0
    assert sum(value == 0 for _, value in results) == 1
    with pg_app.app_context():
        with Session(db.engine) as fresh:
            batches = fresh.scalars(select(InvestmentReturnSettlement).where(
                InvestmentReturnSettlement.investment_id == pg_position)).all()
            assert len(batches) == 1
            batch = batches[0]
            credit = fresh.get(Transaction, batch.transaction_id)
            accruals = fresh.scalars(select(InvestmentReturnAccrual).where(
                InvestmentReturnAccrual.settlement_id == batch.id)).all()
            assert credit.amount_cents == batch.amount_cents == sum(a.amount_cents for a in accruals)
            assert fresh.scalar(select(Wallet.available_balance_cents).where(
                Wallet.user_id == pg_member[0])) == 10_000 + batch.amount_cents


def test_cli_and_authenticated_request_catch_up_are_concurrency_safe(
    pg_app, pg_member, pg_position, pg_race, monkeypatch
):
    from app.models import User

    monkeypatch.setattr("app.services.investments.utcnow", lambda: SETTLE)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: SETTLE)

    def run_cli():
        result = pg_app.test_cli_runner().invoke(args=["credit-returns"])
        assert result.exit_code == 0, result.output
        return result.output

    def run_authenticated_request():
        client = pg_app.test_client()
        with pg_app.app_context():
            user = db.session.get(User, pg_member[0])
            tenant_id = user.tenant_id
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(pg_member[0])
            browser_session["tenant_id"] = str(tenant_id)
            browser_session["authenticated_at"] = datetime.now(timezone.utc).timestamp()
            browser_session["otp_verified"] = True
        response = client.get("/dashboard")
        assert response.status_code == 200
        return response.status_code

    results = pg_race(run_cli, run_authenticated_request)
    assert all(status == "ok" for status, _ in results)

    with pg_app.app_context(), Session(db.engine) as fresh:
        batches = fresh.scalars(select(InvestmentReturnSettlement).where(
            InvestmentReturnSettlement.investment_id == pg_position)).all()
        assert len(batches) == 1
        assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == pg_position,
            InvestmentReturnAccrual.settlement_id == batches[0].id)) == 2
        assert fresh.scalar(select(Wallet.available_balance_cents).where(
            Wallet.user_id == pg_member[0])) == 10_000 + batches[0].amount_cents


def test_settlement_failure_rolls_back_wallet_and_accruals(pg_app, pg_member, pg_position, monkeypatch):
    def fail_batch(**kwargs):
        raise RuntimeError("injected after wallet credit")

    with pg_app.app_context():
        with monkeypatch.context() as patch:
            patch.setattr("app.services.investment_returns.InvestmentReturnSettlement", fail_batch)
            with pytest.raises(RuntimeError, match="injected"):
                credit_due_returns(user_id=pg_member[0], as_of=SETTLE)
        assert not db.session().in_transaction()
        with Session(db.engine) as fresh:
            assert fresh.scalar(select(Wallet.available_balance_cents).where(
                Wallet.user_id == pg_member[0])) == 10_000
            assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
                InvestmentReturnAccrual.investment_id == pg_position)) == 0
            assert fresh.scalar(select(func.count()).select_from(InvestmentReturnSettlement).where(
                InvestmentReturnSettlement.investment_id == pg_position)) == 0
        assert credit_due_returns(user_id=pg_member[0], as_of=SETTLE).credited_cents > 0


def test_settlement_competes_with_withdrawal(pg_app, pg_member, pg_position, pg_race, pg_request):
    def settle():
        return credit_due_returns(user_id=pg_member[0], as_of=SETTLE).credited_cents

    results = pg_race(settle, lambda: pg_request(pg_member, amount=5000))
    assert all(status == "ok" for status, _ in results)
    with pg_app.app_context(), Session(db.engine) as fresh:
        batches = fresh.scalars(select(InvestmentReturnSettlement).where(
            InvestmentReturnSettlement.investment_id == pg_position)).all()
        assert len(batches) == 1
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == pg_member[0]))
        withdrawal = fresh.get(Transaction, results[1][1])
        assert withdrawal.status == "pending" and withdrawal.amount_cents == 5000
        assert wallet.pending_withdrawal_cents == 5000
        assert wallet.available_balance_cents == 10000 + batches[0].amount_cents - 5000
        assert fresh.scalar(select(func.sum(InvestmentReturnAccrual.amount_cents)).where(
            InvestmentReturnAccrual.settlement_id == batches[0].id)) == batches[0].amount_cents


def test_historical_mapping_failure_rolls_back_on_postgres(pg_app, pg_member, pg_position, monkeypatch):
    from datetime import timedelta
    from app.models import Wallet
    from app.services import ledger
    from app.services.errors import ServiceError
    from app.services.investment_returns import reconcile_verified_returns
    from app.services.investments import daily_return_amount_cents

    with pg_app.app_context():
        position = db.session.get(Investment, pg_position)
        position.return_reconciliation_state = "review"
        position.return_policy_version = None
        position.daily_credits_credited = 1
        wallet = ledger.get_wallet_for_update(user_id=pg_member[0], tenant_id=pg_member[1])
        second = START + timedelta(days=1)
        amount = daily_return_amount_cents(position.monthly_return_cents, second.date())
        credit = ledger.credit(wallet=wallet, amount_cents=amount, kind="return", investment_id=position.id,
            description="Synthetic historical return", settled_at=SETTLE,
            details={"credit_type": "daily_deposit_growth", "earning_date": second.date().isoformat(),
                     "period_started_at": second.isoformat(), "eligible_at": SETTLE.isoformat()})
        db.session.commit()
        credit_id = credit.id
        monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: SETTLE)
        with pytest.raises(ServiceError, match="evidence"):
            reconcile_verified_returns(investment_id=pg_position, verified_base_cents=12381, through=SETTLE,
                paid_coverage={credit_id: [1]}, unpaid_periods=[2], approval_reference="synthetic-review")
        assert not db.session().in_transaction()
        with Session(db.engine) as fresh:
            assert fresh.get(Investment, pg_position).return_reconciliation_state == "review"
            assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
                InvestmentReturnAccrual.investment_id == pg_position)) == 0
            assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == pg_member[0])) == 10000 + amount
