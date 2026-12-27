"""PostgreSQL independent-session financial concurrency regressions."""

from uuid import uuid4

import pytest

from app.services.wallet import admin_confirm_withdrawal, admin_reject_withdrawal

pytestmark = pytest.mark.postgres_concurrency


def _withdrawals(snapshot):
    return [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal"]


def _refunds(snapshot):
    return [tx for tx in snapshot["transactions"] if tx["kind"] == "withdrawal_refund"]


def _approve(withdrawal):
    admin_confirm_withdrawal(
        transaction_id=withdrawal, external_tx_id="SYNTHETIC-PAYOUT",
        admin_email="admin@example.test",
    )
    return "approved"


def _reject(withdrawal):
    admin_reject_withdrawal(transaction_id=withdrawal, admin_email="admin@example.test")
    return "rejected"


def test_competing_requests_cannot_overspend(pg_member, pg_request, pg_race, pg_snapshot):
    results = pg_race(
        lambda: pg_request(pg_member, 7_000, uuid4().hex),
        lambda: pg_request(pg_member, 7_000, uuid4().hex),
    )
    assert sorted(status for status, _ in results) == ["ok", "rejected"]
    snapshot = pg_snapshot(pg_member)
    assert (snapshot["available"], snapshot["reserved"]) == (3_000, 7_000)
    assert [(tx["status"], tx["amount"]) for tx in _withdrawals(snapshot)] == [("pending", 7_000)]
    assert snapshot["fees"] == []


def test_same_token_reserves_once(pg_member, pg_request, pg_race, pg_snapshot):
    token = uuid4().hex
    results = pg_race(
        lambda: pg_request(pg_member, 5_000, token),
        lambda: pg_request(pg_member, 5_000, token),
    )
    assert [status for status, _ in results] == ["ok", "ok"]
    assert results[0][1] == results[1][1]
    snapshot = pg_snapshot(pg_member)
    assert (snapshot["available"], snapshot["reserved"]) == (5_000, 5_000)
    assert len(_withdrawals(snapshot)) == 1
    assert snapshot["fees"] == []


def test_concurrent_approvals_credit_once(pg_member, pg_pending, pg_race, pg_snapshot):
    results = pg_race(lambda: _approve(pg_pending), lambda: _approve(pg_pending))
    assert sorted(status for status, _ in results) == ["ok", "rejected"]
    snapshot = pg_snapshot(pg_member)
    assert (snapshot["available"], snapshot["reserved"]) == (5_000, 0)
    assert [(tx["status"], tx["amount"]) for tx in _withdrawals(snapshot)] == [("completed", 5_000)]
    assert _withdrawals(snapshot)[0]["details"]["sent_net_cents"] == 4_900
    assert snapshot["fee_balance"] == 100
    assert snapshot["fees"] == [(pg_pending, 100)]
    assert _refunds(snapshot) == []


def test_approval_racing_rejection_has_one_outcome(pg_member, pg_pending, pg_race, pg_snapshot):
    results = pg_race(lambda: _approve(pg_pending), lambda: _reject(pg_pending))
    assert sorted(status for status, _ in results) == ["ok", "rejected"]
    snapshot = pg_snapshot(pg_member)
    assert snapshot["reserved"] == 0
    withdrawals = _withdrawals(snapshot)
    assert len(withdrawals) == 1
    if withdrawals[0]["status"] == "completed":
        assert snapshot["available"] == 5_000
        assert snapshot["fee_balance"] == 100
        assert snapshot["fees"] == [(pg_pending, 100)]
        assert _refunds(snapshot) == []
    else:
        assert withdrawals[0]["status"] == "rejected"
        assert snapshot["available"] == 10_000
        assert snapshot["fee_balance"] == 0
        assert snapshot["fees"] == []
        assert [tx["amount"] for tx in _refunds(snapshot)] == [5_000]
