"""Regression tests for separate spot and scheduled withdrawals."""

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Transaction
from app.services.errors import ServiceError
from app.services.ledger import credit, reserve_pending_withdrawal
from app.services.wallet import (
    admin_reject_withdrawal, eligible_earnings_summary, request_withdrawal, wallet_totals,
)
from tests.conftest import fund_wallet, make_user


def credit_verified_spot(user, cents, approved_at):
    deposit = Transaction(
        tenant_id=user.tenant_id, user_id=user.id, kind="deposit", direction="credit",
        status="completed", amount_cents=cents * 20, description="Verified test deposit",
        details={"verification_status": "operator_reviewed"}, settled_at=approved_at,
    )
    db.session.add(deposit)
    db.session.flush()
    return credit(wallet=user.wallet, amount_cents=cents, kind="return", description="Spot",
                  details={"credit_type": "deposit_bonus", "deposit_id": str(deposit.id)})


def withdraw(user, cents, bucket):
    return request_withdrawal(
        user=user, amount_cents=cents, bucket=bucket,
    )


def test_spot_unlocks_per_deposit_after_24_hours(app, monkeypatch):
    start = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: clock[0].date())
    user = make_user(email="spot-stages@example.com")
    fund_wallet(user, 100_000)
    clock[0] += timedelta(hours=6)
    fund_wallet(user, 100_000)

    clock[0] = start + timedelta(hours=24, microseconds=-1)
    assert eligible_earnings_summary(user)["spot_available_cents"] == 0
    with pytest.raises(ServiceError, match="exceeds available"):
        withdraw(user, 1, "spot")
    clock[0] = start + timedelta(hours=24)
    summary = eligible_earnings_summary(user)
    assert summary["spot_available_cents"] == 5_000
    assert summary["spot_locked_cents"] == 5_000
    assert summary["scheduled_available_cents"] == 0
    request = withdraw(user, 1_000, "spot")
    assert request.details["requested_net_cents"] == 980
    assert request.details["service_fee_cents"] == 20
    assert eligible_earnings_summary(user)["spot_available_cents"] == 4_000
    admin_reject_withdrawal(transaction_id=request.id, admin_email="admin@example.test")
    assert eligible_earnings_summary(user)["spot_available_cents"] == 5_000
    clock[0] = start + timedelta(hours=30)
    assert eligible_earnings_summary(user)["spot_available_cents"] == 10_000


@pytest.mark.parametrize("day", [10, 25])
def test_scheduled_uses_only_returns_and_referrals(app, monkeypatch, day):
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, day))
    user = make_user(email=f"scheduled-{day}@example.com")
    credit(wallet=user.wallet, amount_cents=5_000, kind="return",
           description="Spot", details={"credit_type": "deposit_bonus"})
    credit(wallet=user.wallet, amount_cents=1_000, kind="return",
           description="Daily", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=user.wallet, amount_cents=500, kind="referral",
           description="Referral", details={"level": 1})
    db.session.commit()
    assert eligible_earnings_summary(user)["scheduled_available_cents"] == 1_500
    with pytest.raises(ServiceError, match="Minimum amount"):
        withdraw(user, 1_499, "scheduled")
    with pytest.raises(ServiceError, match="exceeds available"):
        withdraw(user, 1_501, "scheduled")
    request = withdraw(user, 1_500, "scheduled")
    assert request.details["withdrawal_bucket"] == "scheduled"
    assert request.details["requested_net_cents"] == 1_470
    assert eligible_earnings_summary(user)["scheduled_available_cents"] == 0
    assert wallet_totals(user)["pending_cents"] == 1_500


def test_scheduled_closed_outside_windows(app, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 11))
    user = make_user(email="closed-window@example.com")
    credit(wallet=user.wallet, amount_cents=2_000, kind="referral",
           description="Referral", details={"level": 2})
    db.session.commit()
    with pytest.raises(ServiceError, match="10th and 25th"):
        withdraw(user, 1_500, "scheduled")

def test_spot_form_submits_outside_scheduled_window(app, client, monkeypatch):
    from tests.conftest import login

    now = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    user = make_user(email="spot-route@example.com")
    credit_verified_spot(user, 1_000, now - timedelta(hours=24))
    db.session.commit()
    login(client, user.email)
    page = client.get("/wallet")
    assert page.status_code == 200
    assert b"Spot bonus withdrawal" in page.data
    response = client.post("/wallet/withdraw/spot", data={
        "spot-amount": "10.00", "spot-network": "tron",
        "spot-destination_address": "T" + "z" * 33, "spot-acknowledge": "y",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    response = client.post("/wallet/withdraw/verify", data={
        "code": app.extensions["email_otp_test_outbox"][user.email],
    })
    assert response.status_code == 302
    assert wallet_totals(user)["pending_cents"] == 1_000
    pending = db.session.scalar(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal",
        Transaction.status == "pending",
    ))
    assert pending.details["network"] == "bsc"
    assert pending.details["destination_address"] == "0x" + user.id.hex + "0" * 8
    assert eligible_earnings_summary(user)["spot_available_cents"] == 0

def test_repeated_request_token_reserves_only_once(app, monkeypatch):
    import uuid

    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="retry-withdrawal@example.com")
    credit(wallet=user.wallet, amount_cents=10_000, kind="return",
           description="Daily", details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    token = uuid.uuid4().hex
    args = dict(user=user, amount_cents=5_000, bucket="scheduled", request_token=token)
    first = request_withdrawal(**args)
    second = request_withdrawal(**args)
    assert first.id == second.id
    assert wallet_totals(user)["available_cents"] == 5_000
    assert wallet_totals(user)["pending_cents"] == 5_000
    with pytest.raises(ServiceError, match="different withdrawal details"):
        request_withdrawal(**{**args, "amount_cents": 4_000})
    with pytest.raises(ServiceError, match="different withdrawal details"):
        request_withdrawal(**{**args, "bucket": "spot"})


def test_pending_withdrawals_cannot_reuse_either_balance(app, monkeypatch):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    user = make_user(email="separate-reserves@example.com")
    credit_verified_spot(user, 3_000, now - timedelta(hours=24))
    credit(wallet=user.wallet, amount_cents=4_000, kind="return",
           description="Daily", details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    withdraw(user, 3_000, "spot")
    with pytest.raises(ServiceError, match="exceeds available"):
        withdraw(user, 1, "spot")
    withdraw(user, 4_000, "scheduled")
    with pytest.raises(ServiceError, match="exceeds available"):
        withdraw(user, 1_500, "scheduled")
    assert wallet_totals(user)["pending_cents"] == 7_000


def legacy_withdrawal(user, status):
    request = reserve_pending_withdrawal(
        wallet=user.wallet, amount_cents=1500, description="Legacy request", details={},
    )
    if status == "completed":
        user.wallet.pending_withdrawal_cents -= request.amount_cents
        request.status = "completed"
    db.session.commit()
    if status == "rejected":
        admin_reject_withdrawal(transaction_id=request.id, admin_email="admin@example.test")
    return request


@pytest.mark.parametrize("status", ["completed", "pending"])
@pytest.mark.parametrize("bucket", ["spot", "scheduled"])
def test_unclassified_withdrawal_holds_new_requests(app, monkeypatch, status, bucket):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    user = make_user(email="legacy-hold@example.com")
    credit_verified_spot(user, 5000, now - timedelta(days=2))
    credit(wallet=user.wallet, amount_cents=5000, kind="return", description="Settled",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    request = legacy_withdrawal(user, status)
    before = wallet_totals(user)
    assert "manual review" in request.withdrawal_label
    summary = eligible_earnings_summary(user)
    assert summary["withdrawal_review_required"]
    assert summary["spot_available_cents"] == summary["scheduled_available_cents"] == 0
    with pytest.raises(ServiceError, match="manual review"):
        withdraw(user, 1500, bucket)
    assert wallet_totals(user) == before
    assert db.session.get(Transaction, request.id).details.get("withdrawal_bucket") is None


def test_rejected_unclassified_withdrawal_does_not_hold_or_consume(app, monkeypatch):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    user = make_user(email="legacy-rejected@example.com")
    credit_verified_spot(user, 5000, now - timedelta(days=2))
    credit(wallet=user.wallet, amount_cents=5000, kind="return", description="Settled",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    legacy_withdrawal(user, "rejected")
    summary = eligible_earnings_summary(user)
    assert not summary["withdrawal_review_required"]
    assert summary["spot_available_cents"] == summary["scheduled_available_cents"] == 5000
    assert wallet_totals(user)["pending_cents"] == 0


@pytest.mark.parametrize("evidence", ["missing_link", "unverified", "missing_timestamp", "pending"])
def test_spot_requires_verified_deposit_approval_evidence(app, monkeypatch, evidence):
    now = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    user = make_user(email="spot-evidence@example.com")
    details = {"credit_type": "deposit_bonus"}
    if evidence != "missing_link":
        deposit = Transaction(
            tenant_id=user.tenant_id, user_id=user.id, kind="deposit", direction="credit",
            status="pending" if evidence == "pending" else "completed", amount_cents=100000,
            description="Test deposit",
            details={"verification_status": "not_verified" if evidence == "unverified" else "operator_reviewed"},
            settled_at=None if evidence == "missing_timestamp" else now - timedelta(days=2),
        )
        db.session.add(deposit)
        db.session.flush()
        details["deposit_id"] = str(deposit.id)
    credit(wallet=user.wallet, amount_cents=5000, kind="return", description="Spot",
           details=details, settled_at=now - timedelta(days=2))
    db.session.commit()
    assert eligible_earnings_summary(user)["spot_available_cents"] == 0


@pytest.mark.parametrize("same_tenant", [False, True])
def test_spot_cannot_use_another_members_deposit(app, monkeypatch, same_tenant):
    now = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    user = make_user(email="spot-owner@example.com")
    other = make_user(email="other-owner@example.com", referrer=user if same_tenant else None)
    deposit = Transaction(
        tenant_id=other.tenant_id, user_id=other.id, kind="deposit", direction="credit",
        status="completed", amount_cents=100000, description="Other deposit",
        details={"verification_status": "operator_reviewed"}, settled_at=now - timedelta(days=2),
    )
    db.session.add(deposit)
    db.session.flush()
    credit(wallet=user.wallet, amount_cents=5000, kind="return", description="Spot",
           details={"credit_type": "deposit_bonus", "deposit_id": str(deposit.id)})
    db.session.commit()
    assert eligible_earnings_summary(user)["spot_available_cents"] == 0


def test_eligibility_reads_preserve_wallet_and_ledger(app, monkeypatch):
    now = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    user = make_user(email="unchanged-ledger@example.com")
    credit_verified_spot(user, 5000, now - timedelta(days=2))
    db.session.commit()
    def snapshot():
        rows = db.session.scalars(db.select(Transaction).where(
            Transaction.user_id == user.id).order_by(Transaction.id)).all()
        return wallet_totals(user), [(r.id, r.amount_cents, r.status, dict(r.details)) for r in rows]
    before = snapshot()
    assert eligible_earnings_summary(user)["spot_available_cents"] == 5000
    assert snapshot() == before
