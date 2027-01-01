"""Application-level checks for the periodic return scheduler entry point."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual, InvestmentReturnSettlement
from tests.conftest import fund_wallet, make_user


def test_credit_returns_cli_catches_up_and_repeats_without_member_login(app, monkeypatch):
    clock = [datetime(2027, 1, 30, 10, tzinfo=timezone.utc)]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    user = make_user(email="return-scheduler-cli@example.com")
    deposit = fund_wallet(user, 100_000)
    investment_id = deposit.investment_id
    monkeypatch.setattr("app.services.investments.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: clock[0])
    runner = app.test_cli_runner()

    clock[0] += timedelta(hours=23)
    early = runner.invoke(args=["credit-returns"])
    assert early.exit_code == 0, early.output
    assert "Credited 0 return(s)" in early.output
    assert db.session.get(Investment, investment_id).accrued_periods == 0

    # Several missed daily executions are caught up by one later timer run.
    clock[0] = datetime(2027, 2, 3, 10, tzinfo=timezone.utc)
    catch_up = runner.invoke(args=["credit-returns"])
    assert catch_up.exit_code == 0, catch_up.output
    assert db.session.get(Investment, investment_id).accrued_periods == 4
    assert db.session.scalar(select(func.count()).select_from(InvestmentReturnSettlement)) == 0

    # The next permitted settlement date pays all accumulated eligible periods.
    clock[0] = datetime(2027, 2, 10, 10, tzinfo=timezone.utc)
    settled = runner.invoke(args=["credit-returns"])
    assert settled.exit_code == 0, settled.output
    batch_count = db.session.scalar(select(func.count()).select_from(InvestmentReturnSettlement))
    accrual_count = db.session.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
        InvestmentReturnAccrual.investment_id == investment_id))
    assert batch_count == 1 and accrual_count == 11

    repeated = runner.invoke(args=["credit-returns"])
    assert repeated.exit_code == 0, repeated.output
    assert "Credited 0 return(s)" in repeated.output
    assert db.session.scalar(select(func.count()).select_from(InvestmentReturnSettlement)) == 1


def test_credit_returns_cli_rolls_back_and_recovers_after_settlement_failure(app, monkeypatch):
    from app.models import Wallet
    from app.services.investment_returns import InvestmentReturnSettlement

    clock = [datetime(2027, 1, 8, 12, tzinfo=timezone.utc)]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    user = make_user(email="return-scheduler-recovery@example.com")
    deposit = fund_wallet(user, 100_000)
    investment_id, user_id = deposit.investment_id, user.id
    wallet_before = user.wallet.available_balance_cents
    clock[0] = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.investments.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: clock[0])

    def fail_settlement(**kwargs):
        raise RuntimeError("injected scheduler settlement failure")

    with monkeypatch.context() as patch:
        patch.setattr("app.services.investment_returns.InvestmentReturnSettlement", fail_settlement)
        failed = app.test_cli_runner().invoke(args=["credit-returns"])
    assert failed.exit_code != 0
    assert not db.session().in_transaction()
    assert db.session.get(Investment, investment_id).accrued_periods == 0
    assert db.session.scalar(select(func.count()).select_from(InvestmentReturnSettlement)) == 0
    assert db.session.scalar(select(Wallet.available_balance_cents).where(
        Wallet.user_id == user_id)) == wallet_before

    recovered = app.test_cli_runner().invoke(args=["credit-returns"])
    assert recovered.exit_code == 0, recovered.output
    assert db.session.scalar(select(func.count()).select_from(InvestmentReturnSettlement)) == 1
