"""Concurrent deposit approvals create independent accounts in the guarded database."""
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Investment, Transaction, User, Wallet
from app.services.wallet import admin_confirm_deposit, request_deposit

pytestmark = pytest.mark.postgres_concurrency


@pytest.fixture
def pending_deposits(pg_app, pg_member):
    with pg_app.app_context():
        member = db.session.get(User, pg_member[0])
        result = []
        for amount in (100_000, 200_000):
            deposit = request_deposit(user=member, amount_cents=amount, network="bsc",
                transaction_id=f"LOCAL-TEST-BSC-{uuid4().hex.upper()}",
                source_address="0x" + "11" * 20)
            result.append((deposit.id, deposit.external_reference))
        return result


def approve(deposit):
    transaction_id, reference = deposit
    return admin_confirm_deposit(transaction_id=transaction_id,
        admin_email="admin@example.test", external_tx_id=reference).id


def test_same_deposit_approval_is_once(pg_app, pg_member, pending_deposits, pg_race):
    deposit = pending_deposits[0]
    result = pg_race(lambda: approve(deposit), lambda: approve(deposit))
    assert sorted(status for status, _ in result) == ["ok", "rejected"]
    with pg_app.app_context(), Session(db.engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit[0])) == 1
        assert fresh.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.idempotency_key == f"deposit-bonus:{deposit[0]}")) == 1
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == pg_member[0]))
        assert wallet.available_balance_cents == 15_000


def test_distinct_deposits_share_one_locked_wallet(pg_app, pg_member, pending_deposits, pg_race):
    first, second = pending_deposits
    result = pg_race(lambda: approve(first), lambda: approve(second))
    assert all(status == "ok" for status, _ in result)
    with pg_app.app_context(), Session(db.engine) as fresh:
        accounts = fresh.scalars(select(Investment).where(Investment.user_id == pg_member[0])).all()
        assert {account.source_deposit_id for account in accounts} == {first[0], second[0]}
        assert len({account.account_code for account in accounts}) == 2
        assert sum(account.principal_cents for account in accounts) == 300_000
        assert fresh.scalar(select(func.count()).select_from(Wallet).where(Wallet.user_id == pg_member[0])) == 1
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == pg_member[0])) == 25_000
def test_concurrent_deposit_approval_and_rejection(pg_app, pg_member, pending_deposits, pg_race):
    from app.services.wallet import admin_reject_deposit

    deposit = pending_deposits[0]
    result = pg_race(lambda: approve(deposit), lambda: admin_reject_deposit(
        transaction_id=deposit[0], admin_email="admin@example.test").id)
    assert sorted(status for status, _ in result) == ["ok", "rejected"]
    with pg_app.app_context(), Session(db.engine) as fresh:
        request = fresh.get(Transaction, deposit[0])
        accounts = fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit[0]))
        bonuses = fresh.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.idempotency_key == f"deposit-bonus:{deposit[0]}"))
        cash = fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == pg_member[0]))
        if request.status == "completed":
            assert (accounts, bonuses, cash) == (1, 1, 15_000)
        else:
            assert request.status == "rejected"
            assert (accounts, bonuses, cash) == (0, 0, 10_000)


def test_preloaded_deposit_rejection_refreshes_after_approval(pg_app, pg_member, pending_deposits):
    from app.services.errors import ServiceError
    from app.services.wallet import admin_reject_deposit

    deposit = pending_deposits[0]
    with pg_app.app_context():
        stale = db.session.get(Transaction, deposit[0])
        assert stale.status == "pending"
        with pg_app.app_context():
            approve(deposit)
        assert stale.status == "pending"
        with pytest.raises(ServiceError, match="already been processed"):
            admin_reject_deposit(transaction_id=deposit[0], admin_email="admin@example.test")
        assert not db.session().in_transaction()
        with Session(db.engine) as fresh:
            assert fresh.get(Transaction, deposit[0]).status == "completed"
            assert fresh.scalar(select(func.count()).select_from(Investment).where(
                Investment.source_deposit_id == deposit[0])) == 1
            assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == pg_member[0])) == 15_000