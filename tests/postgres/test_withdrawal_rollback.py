"""Check accounting rollback after a flushed intermediate write fails."""

from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Transaction
from app.services import ledger
from app.services import wallet as wallet_service

pytestmark = pytest.mark.postgres_concurrency


def _assert_pending(snapshot, withdrawal):
    assert (snapshot["available"], snapshot["reserved"]) == (5_000, 5_000)
    withdrawals = [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal"]
    assert [(tx["id"], tx["status"], tx["amount"]) for tx in withdrawals] == [
        (withdrawal, "pending", 5_000),
    ]
    assert not [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal_refund"]
    assert snapshot["fee_balance"] == 0
    assert snapshot["fees"] == []


def test_fee_credit_failure_rolls_back_approval(
    pg_app, pg_member, pg_pending, pg_snapshot, monkeypatch,
):
    original = wallet_service.credit_withdrawal_fee

    def fail_after_credit(request):
        original(request)
        raise RuntimeError("Injected fee-credit failure")

    monkeypatch.setattr(wallet_service, "credit_withdrawal_fee", fail_after_credit)
    with pg_app.app_context():
        with pytest.raises(RuntimeError, match="Injected fee-credit failure"):
            wallet_service.admin_confirm_withdrawal(
                transaction_id=pg_pending, external_tx_id="SYNTHETIC-PAYOUT",
                admin_email="admin@example.test",
            )
        rolled_back = not db.session().in_transaction()
        db.session.rollback()
    _assert_pending(pg_snapshot(pg_member), pg_pending)
    assert rolled_back, "Approval did not roll back its transaction after fee failure."


def test_refund_failure_rolls_back_rejection(
    pg_app, pg_member, pg_pending, pg_snapshot, monkeypatch,
):
    original = ledger.credit

    def fail_after_refund(**kwargs):
        original(**kwargs)
        raise RuntimeError("Injected refund failure")

    monkeypatch.setattr(ledger, "credit", fail_after_refund)
    with pg_app.app_context():
        with pytest.raises(RuntimeError, match="Injected refund failure"):
            wallet_service.admin_reject_withdrawal(
                transaction_id=pg_pending, admin_email="admin@example.test",
            )
        rolled_back = not db.session().in_transaction()
        db.session.rollback()
    _assert_pending(pg_snapshot(pg_member), pg_pending)
    assert rolled_back, "Rejection did not roll back its transaction after refund failure."


def _assert_no_reservation(snapshot, key):
    assert (snapshot["available"], snapshot["reserved"]) == (10_000, 0)
    assert not [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal"]
    assert not [tx for tx in snapshot["transactions"] if tx["idempotency_key"] == key]
    assert snapshot["fee_balance"] == 0
    assert snapshot["fees"] == []


def _fail_after_reservation(original):
    failure = RuntimeError("Injected post-reservation failure")

    def fail(**kwargs):
        original(**kwargs)
        raise failure

    return fail, failure


def test_reservation_failure_after_flush_rolls_back(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    token = uuid4().hex
    key = f"withdrawal:{pg_member[0]}:{token}"
    fail, failure = _fail_after_reservation(ledger.reserve_pending_withdrawal)
    monkeypatch.setattr(ledger, "reserve_pending_withdrawal", fail)
    with pg_app.app_context():
        with pytest.raises(RuntimeError) as exc:
            pg_request(pg_member, token=token)
        assert exc.value is failure
        assert not db.session().in_transaction()
    _assert_no_reservation(pg_snapshot(pg_member), key)


def test_reservation_integrity_failure_rolls_back(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    token = uuid4().hex
    key = f"withdrawal:{pg_member[0]}:{token}"
    original = ledger.reserve_pending_withdrawal

    def violate_amount_constraint(session, flush_context, instances):
        for row in session.new:
            if isinstance(row, Transaction) and row.kind == "withdrawal":
                row.amount_cents = 0

    def reserve_with_invalid_amount(**kwargs):
        session = db.session()
        event.listen(session, "before_flush", violate_amount_constraint)
        try:
            return original(**kwargs)
        finally:
            event.remove(session, "before_flush", violate_amount_constraint)

    monkeypatch.setattr(ledger, "reserve_pending_withdrawal", reserve_with_invalid_amount)
    with pg_app.app_context():
        with pytest.raises(IntegrityError) as exc:
            pg_request(pg_member, token=token)
        assert exc.value.orig.sqlstate == "23514"
        assert not db.session().in_transaction()
        assert db.session().is_active
    _assert_no_reservation(pg_snapshot(pg_member), key)


def test_retry_same_token_after_reservation_failure(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    token = uuid4().hex
    key = f"withdrawal:{pg_member[0]}:{token}"
    fail, failure = _fail_after_reservation(ledger.reserve_pending_withdrawal)
    with pg_app.app_context():
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "reserve_pending_withdrawal", fail)
            with pytest.raises(RuntimeError) as exc:
                pg_request(pg_member, token=token)
            assert exc.value is failure
            assert not db.session().in_transaction()
        _assert_no_reservation(pg_snapshot(pg_member), key)
        withdrawal_id = pg_request(pg_member, token=token)
        assert pg_request(pg_member, token=token) == withdrawal_id
    snapshot = pg_snapshot(pg_member)
    assert (snapshot["available"], snapshot["reserved"]) == (5_000, 5_000)
    withdrawals = [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal"]
    assert [(tx["id"], tx["status"], tx["amount"], tx["idempotency_key"])
            for tx in withdrawals] == [(withdrawal_id, "pending", 5_000, key)]
    assert snapshot["fee_balance"] == 0
    assert snapshot["fees"] == []
