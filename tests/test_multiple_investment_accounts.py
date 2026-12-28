"""Multiple deposit-funded accounts share one member wallet."""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual, InvestmentReturnSettlement, Transaction, User, Wallet
from app.services.errors import ServiceError
from app.services.investments import credit_due_returns, investment_schedule, portfolio_summary
from app.services.wallet import admin_confirm_deposit, eligible_earnings_summary, request_deposit, request_withdrawal
from tests.conftest import fund_wallet, make_user

UTC = timezone.utc


def pending_deposit(user, amount):
    return request_deposit(user=user, amount_cents=amount, network="bsc",
        transaction_id=f"LOCAL-TEST-BSC-{uuid4().hex.upper()}",
        source_address="0x" + "11" * 20)


def test_multiple_accounts_settle_independently_into_shared_wallet(app, monkeypatch):
    clock = [datetime(2027, 1, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: clock[0].date())
    user = make_user(email="multiple@example.test")
    first = fund_wallet(user, 100_000)
    clock[0] = datetime(2027, 1, 9, 12, tzinfo=UTC)
    second = fund_wallet(user, 200_000)
    first_id, second_id, user_id = first.investment_id, second.investment_id, user.id
    assert first_id != second_id
    positions = {item.id: item for item in portfolio_summary(user)["investments"]}
    assert positions[first_id].account_code != positions[second_id].account_code
    assert positions[first_id].source_deposit_id == first.id
    assert positions[second_id].source_deposit_id == second.id
    assert all(position.plan_code == user.tier_code for position in positions.values())
    assert positions[first_id].principal_cents == 100_000
    assert positions[second_id].principal_cents == 200_000
    assert portfolio_summary(user)["active_principal_cents"] == 300_000
    assert portfolio_summary(user)["active_count"] == 2
    clock[0] = datetime(2027, 1, 10, 12, tzinfo=UTC)
    expected = {
        first_id: sum(row.amount_cents for row in investment_schedule(positions[first_id], include_paid=True)[:9]),
        second_id: sum(row.amount_cents for row in investment_schedule(positions[second_id], include_paid=True)[:1]),
    }
    result = credit_due_returns(user_id=user_id, as_of=clock[0])
    assert result.credited_cents == sum(expected.values())
    assert credit_due_returns(user_id=user_id, as_of=clock[0]).credited_cents == 0
    eligibility = eligible_earnings_summary(user)
    assert eligibility["spot_available_cents"] == 15_000
    assert eligibility["scheduled_available_cents"] == sum(expected.values())
    request_withdrawal(user=user, amount_cents=1_000, bucket="spot", network="bsc",
        destination_address="0x" + "cd" * 20)
    request_withdrawal(user=user, amount_cents=1_500, bucket="scheduled", network="bsc",
        destination_address="0x" + "cd" * 20)
    with Session(db.engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(User).where(User.id == user_id)) == 1
        assert fresh.scalar(select(func.count()).select_from(Wallet).where(Wallet.user_id == user_id)) == 1
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert wallet.available_balance_cents == 15_000 + sum(expected.values()) - 2_500
        assert wallet.pending_withdrawal_cents == 2_500
        batches = fresh.scalars(select(InvestmentReturnSettlement).where(
            InvestmentReturnSettlement.investment_id.in_([first_id, second_id]))).all()
        assert {batch.investment_id: batch.amount_cents for batch in batches} == expected
        for position_id, count in [(first_id, 9), (second_id, 1)]:
            assert fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
                InvestmentReturnAccrual.investment_id == position_id,
                InvestmentReturnAccrual.settlement_id.is_not(None))) == count


def test_duplicate_deposit_approval_creates_only_one_account(app):
    user = make_user(email="duplicate-deposit@example.test")
    deposit = pending_deposit(user, 100_000)
    deposit_id, reference, user_id = deposit.id, deposit.external_reference, user.id
    admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test", external_tx_id=reference)
    with pytest.raises(ServiceError, match="already been processed"):
        admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test", external_tx_id=reference)
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit_id)) == 1
        assert fresh.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.idempotency_key == f"deposit-bonus:{deposit_id}")) == 1
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert wallet.available_balance_cents == 5_000


def test_failed_deposit_approval_rolls_back_and_can_retry(app, monkeypatch):
    import app.services.wallet as wallet_service

    user = make_user(email="retry-deposit@example.test")
    deposit = pending_deposit(user, 100_000)
    deposit_id, reference, user_id = deposit.id, deposit.external_reference, user.id
    original = wallet_service.create_account_from_verified_deposit

    def fail_after_creation(**kwargs):
        original(**kwargs)
        raise RuntimeError("injected account failure")

    with monkeypatch.context() as patch:
        patch.setattr(wallet_service, "create_account_from_verified_deposit", fail_after_creation)
        with pytest.raises(RuntimeError, match="injected account failure"):
            admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test", external_tx_id=reference)
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "pending"
        assert fresh.scalar(select(func.count()).select_from(Investment).where(Investment.user_id == user_id)) == 0
        assert fresh.scalar(select(Wallet).where(Wallet.user_id == user_id)).available_balance_cents == 0
    admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test", external_tx_id=reference)
    with Session(db.engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit_id)) == 1
        assert fresh.scalar(select(Wallet).where(Wallet.user_id == user_id)).available_balance_cents == 5_000

def test_each_account_matures_on_its_own_terms(app, monkeypatch):
    from app.services.investments import _account_term_end_at

    clock = [datetime(2027, 1, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    user = make_user(email="maturity@example.test")
    first = fund_wallet(user, 100_000)
    clock[0] = datetime(2027, 1, 9, 12, tzinfo=UTC)
    second = fund_wallet(user, 200_000)
    first_id, second_id, user_id = first.investment_id, second.investment_id, user.id
    first_end = _account_term_end_at(db.session.get(Investment, first_id))
    second_end = _account_term_end_at(db.session.get(Investment, second_id))
    assert first_end < second_end
    credit_due_returns(user_id=user_id, as_of=first_end)
    with Session(db.engine) as fresh:
        assert fresh.get(Investment, first_id).status == "matured"
        assert fresh.get(Investment, second_id).status == "active"
        first_count = fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == first_id))
        second_count = fresh.scalar(select(func.count()).select_from(InvestmentReturnAccrual).where(
            InvestmentReturnAccrual.investment_id == second_id))
        assert first_count > second_count > 0
def test_portfolio_and_dashboard_show_both_accounts(app, client):
    from flask import template_rendered
    from tests.conftest import login

    user = make_user(email="account-display@example.com")
    first = fund_wallet(user, 100_000)
    second = fund_wallet(user, 200_000)
    accounts = [db.session.get(Investment, item.investment_id) for item in (first, second)]
    codes = [account.account_code for account in accounts]
    login(client, user.email)
    response = client.get("/portfolio")
    assert response.status_code == 200
    assert all(code.encode() in response.data for code in codes)

    contexts = []

    def capture(sender, template, context, **extra):
        contexts.append(context)

    with template_rendered.connected_to(capture, app):
        response = client.get("/dashboard")
    assert response.status_code == 200
    assert contexts[-1]["summary"]["active_count"] == 2
    assert contexts[-1]["summary"]["active_principal_cents"] == 300_000