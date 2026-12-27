"""Exercise preloaded ORM state and shared fee wallets on PostgreSQL."""

from uuid import uuid4
from threading import Barrier

import pytest
from sqlalchemy import event, select

from app.extensions import db
from app.models import AdminFeeWallet, Transaction, User, Wallet
from app.services import ledger, service_fees, wallet as wallet_service
from app.services.errors import ServiceError
from tests.conftest import make_user

pytestmark = pytest.mark.postgres_concurrency


def _approve(withdrawal_id):
    wallet_service.admin_confirm_withdrawal(
        transaction_id=withdrawal_id, external_tx_id=f"TEST-{withdrawal_id}",
        admin_email="admin@example.test",
    )
    return "approved"


def _reject(withdrawal_id):
    wallet_service.admin_reject_withdrawal(
        transaction_id=withdrawal_id, admin_email="admin@example.test",
    )
    return "rejected"


def _create_withdrawal(app, request, member, amount):
    with app.app_context():
        return request(member, amount=amount, token=uuid4().hex)


def test_locked_wallet_refreshes_preloaded_balance(pg_app, pg_member, pg_request):
    with pg_app.app_context():
        stale = db.session.scalar(select(Wallet).where(Wallet.user_id == pg_member[0]))
        assert (stale.available_balance_cents, stale.pending_withdrawal_cents) == (10_000, 0)
        # A second app context uses a separate session and connection.
        with pg_app.app_context():
            pg_request(pg_member, amount=5_000, token=uuid4().hex)
        locked = ledger.get_wallet_for_update(user_id=pg_member[0], tenant_id=pg_member[1])
        observed = (locked.available_balance_cents, locked.pending_withdrawal_cents)
        db.session.rollback()
    assert observed == (5_000, 5_000), "Locked wallet retained pre-commit balances."


@pytest.mark.parametrize("first_decision", ["approve", "reject"])
def test_preloaded_pending_withdrawal_cannot_be_processed_twice(
    pg_app, pg_member, pg_request, pg_snapshot, first_decision,
):
    target = _create_withdrawal(pg_app, pg_request, pg_member, 5_000)
    # Another hold makes the aggregate pending balance sufficient for a second decision.
    other = _create_withdrawal(pg_app, pg_request, pg_member, 5_000)
    with pg_app.app_context():
        stale = db.session.get(Transaction, target)
        assert stale.status == "pending"
        with pg_app.app_context():
            (_approve if first_decision == "approve" else _reject)(target)
        try:
            (_reject if first_decision == "approve" else _approve)(target)
            second_accepted = True
        except ServiceError:
            second_accepted = False
        finally:
            db.session.rollback()

    snapshot = pg_snapshot(pg_member)
    withdrawals = {tx["id"]: tx["status"] for tx in snapshot["transactions"]
                   if tx["kind"] == "withdrawal"}
    assert not second_accepted, (
        f"Second decision accepted after {first_decision}; "
        f"persisted states={withdrawals}, reserved={snapshot['reserved']}, "
        f"fee_balance={snapshot['fee_balance']}."
    )
    assert withdrawals == {target: "completed" if first_decision == "approve" else "rejected",
                           other: "pending"}
    assert snapshot["reserved"] == 5_000
    assert snapshot["available"] == (0 if first_decision == "approve" else 5_000)
    assert snapshot["fee_balance"] == (100 if first_decision == "approve" else 0)
    assert len(snapshot["fees"]) == (1 if first_decision == "approve" else 0)
    refunds = [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal_refund"]
    assert len(refunds) == (0 if first_decision == "approve" else 1)


@pytest.fixture
def pg_two_members(pg_app, pg_member):
    with pg_app.app_context():
        first = db.session.get(User, pg_member[0])
        second = make_user(email=f"pg-fee-{uuid4().hex}@example.com", referrer=first)
        ledger.credit(
            wallet=second.wallet, amount_cents=10_000, kind="return",
            description="Synthetic daily return",
            details={"credit_type": "daily_deposit_growth"},
        )
        db.session.commit()
        return pg_member, (second.id, second.tenant_id)


@pytest.mark.parametrize("existing_wallet", [False, True], ids=["new-wallet", "existing-wallet"])
def test_different_withdrawals_credit_shared_fee_wallet(
    pg_app, pg_two_members, pg_request, pg_race, pg_snapshot, existing_wallet,
):
    first, second = pg_two_members
    assert first[1] == second[1]
    expected_credits = {}
    if existing_wallet:
        seed = _create_withdrawal(pg_app, pg_request, first, 2_000)
        with pg_app.app_context():
            _approve(seed)
        expected_credits[seed] = 40

    one = _create_withdrawal(pg_app, pg_request, first, 3_000)
    two = _create_withdrawal(pg_app, pg_request, second, 3_000)
    results = pg_race(lambda: _approve(one), lambda: _approve(two))
    assert [status for status, _ in results] == ["ok", "ok"]
    expected_credits.update({one: 60, two: 60})
    for member in (first, second):
        snapshot = pg_snapshot(member)
        assert len(snapshot["fees"]) == len(expected_credits)
        assert dict(snapshot["fees"]) == expected_credits
        assert snapshot["fee_balance"] == sum(expected_credits.values())
        assert snapshot["reserved"] == 0
        withdrawals = [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal"]
        assert all(tx["status"] == "completed" for tx in withdrawals)
        assert snapshot["available"] == 10_000 - sum(tx["amount"] for tx in withdrawals)


def test_preloaded_fee_wallet_refreshes_before_increment(
    pg_app, pg_two_members, pg_request, pg_snapshot,
):
    first, second = pg_two_members
    seed = _create_withdrawal(pg_app, pg_request, first, 2_000)
    with pg_app.app_context():
        _approve(seed)
    one = _create_withdrawal(pg_app, pg_request, first, 3_000)
    two = _create_withdrawal(pg_app, pg_request, second, 3_000)

    with pg_app.app_context():
        stale = db.session.get(AdminFeeWallet, first[1])
        assert stale.balance_cents == 40
        with pg_app.app_context():
            _approve(one)
        _approve(two)
    snapshot = pg_snapshot(first)
    assert dict(snapshot["fees"]) == {seed: 40, one: 60, two: 60}
    assert len(snapshot["fees"]) == 3
    assert snapshot["fee_balance"] == 160, "Preloaded fee wallet lost a concurrent credit."


@pytest.mark.parametrize("existing_wallet", [False, True], ids=["new-wallet", "existing-wallet"])
def test_concurrent_direct_fee_credit_is_idempotent(
    pg_app, pg_member, pg_request, pg_race, pg_snapshot, existing_wallet,
):
    expected = {}
    if existing_wallet:
        seed = _create_withdrawal(pg_app, pg_request, pg_member, 2_000)
        with pg_app.app_context():
            _approve(seed)
        expected[seed] = 40

    target = _create_withdrawal(pg_app, pg_request, pg_member, 3_000)
    # Synthetic completed legacy payout with its fee not yet posted. This
    # exercises concurrent first credits without permitting pending fees.
    with pg_app.app_context():
        request = db.session.get(Transaction, target)
        wallet = ledger.get_wallet_for_update(user_id=pg_member[0], tenant_id=pg_member[1])
        wallet.pending_withdrawal_cents -= request.amount_cents
        request.status = "completed"
        db.session.commit()
    before_tenant_lock = Barrier(2, timeout=8)

    def credit_directly():
        request = db.session.get(Transaction, target)
        connection = db.session.connection()

        def synchronize_lock(conn, cursor, statement, parameters, context, executemany):
            if "FROM tenants" in statement and "FOR UPDATE" in statement:
                before_tenant_lock.wait()

        # Both workers reach the tenant lock before either can acquire it.
        event.listen(connection, "before_cursor_execute", synchronize_lock)
        try:
            service_fees.credit_withdrawal_fee(request)
        finally:
            event.remove(connection, "before_cursor_execute", synchronize_lock)
        service_fees.credit_withdrawal_fee(request)
        db.session.commit()
        return "credited"

    results = pg_race(credit_directly, credit_directly)
    assert results == [("ok", "credited"), ("ok", "credited")]
    expected[target] = 60
    snapshot = pg_snapshot(pg_member)
    assert len(snapshot["fees"]) == len(expected)
    assert dict(snapshot["fees"]) == expected
    assert snapshot["fee_balance"] == sum(expected.values())
