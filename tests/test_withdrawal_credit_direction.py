"""Malformed earnings debits must never fund a withdrawal."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Transaction
from app.services.errors import ServiceError
from app.services.ledger import credit, debit, reserve_pending_withdrawal
from app.services.wallet import eligible_earnings_summary, preview_withdrawal_intent
from tests.conftest import login, make_user


@pytest.fixture
def earnings(app, monkeypatch):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: now.date())
    member = make_user(email="direction@example.com")
    # Surplus non-earnings cash keeps the wallet cap from masking inflated eligibility.
    deposit = credit(wallet=member.wallet, kind="deposit", amount_cents=100_000,
                     description="Synthetic deposit", settled_at=now - timedelta(hours=24),
                     details={"verification_status": "operator_reviewed"})
    return member, {
        "spot": dict(kind="return", details={"credit_type": "deposit_bonus",
                                             "deposit_id": str(deposit.id)}),
        "daily": dict(kind="return", details={"credit_type": "daily_deposit_growth"}),
        "referral": dict(kind="referral", details={"level": 5}),
    }


@pytest.mark.parametrize("category", ["spot", "daily", "referral"])
def test_debit_only_cannot_pass_preview(earnings, category):
    member, kinds = earnings
    debit(wallet=member.wallet, amount_cents=1500, description="Malformed", **kinds[category])
    db.session.commit()
    bucket = "spot" if category == "spot" else "scheduled"
    with pytest.raises(ServiceError, match="exceeds available earnings"):
        preview_withdrawal_intent(user=member, amount_cents=1500, bucket=bucket,
                                  request_token=str(uuid4()))
    summary = eligible_earnings_summary(member)
    assert summary["requestable_cents"] == summary["net_earnings_cents"] == 0
    assert member.wallet.pending_withdrawal_cents == 0


def test_mixed_earnings_and_real_withdrawal_deductions(earnings, monkeypatch):
    member, kinds = earnings
    for category, valid, malformed in [("spot", 5000, 500), ("daily", 1000, 700),
                                       ("referral", 2000, 800)]:
        credit(wallet=member.wallet, amount_cents=valid, description="Valid", **kinds[category])
        debit(wallet=member.wallet, amount_cents=malformed, description="Malformed", **kinds[category])
    debit(wallet=member.wallet, amount_cents=1000, description="Completed spot withdrawal",
          kind="withdrawal", details={"withdrawal_bucket": "spot"})
    reserve_pending_withdrawal(wallet=member.wallet, amount_cents=1500, description="Scheduled hold",
                               details={"withdrawal_bucket": "scheduled"})
    db.session.commit()
    summary = eligible_earnings_summary(member)
    assert (summary["spot_bonus_cents"], summary["daily_return_earned_cents"],
            summary["referral_commission_cents"]) == (5000, 1000, 2000)
    assert summary["spot_available_cents"] == 4000
    assert summary["scheduled_requestable_cents"] == 1500
    assert summary["requestable_cents"] == 5500
    assert summary["net_earnings_cents"] == 7000
    assert member.wallet.available_balance_cents == 103_500
    assert member.wallet.pending_withdrawal_cents == 1500
    monkeypatch.setattr("app.services.wallet.utcnow",
                        lambda: datetime(2027, 1, 10, 11, 59, 59, tzinfo=timezone.utc))
    waiting = eligible_earnings_summary(member)
    assert waiting["spot_available_cents"] == 0
    assert waiting["spot_locked_cents"] == 4000


@pytest.mark.parametrize("category", ["spot", "daily", "referral"])
def test_otp_confirmation_rechecks_after_another_reservation(earnings, app, client, category):
    member, kinds = earnings
    spot = category == "spot"
    bucket = "spot" if spot else "scheduled"
    credit(wallet=member.wallet, amount_cents=3000, description="Valid", **kinds[category])
    debit(wallet=member.wallet, amount_cents=1500, description="Malformed", **kinds[category])
    db.session.commit()
    login(client, member.email)
    prefix = "spot-" if spot else ""
    response = client.post("/wallet/withdraw/spot" if spot else "/wallet/withdraw", data={
        prefix + "amount": "30.00", prefix + "acknowledge": "y",
    })
    assert response.status_code == 302 and response.location.endswith("/wallet/withdraw/verify")
    code = app.extensions["email_otp_test_outbox"][member.email]
    hold = reserve_pending_withdrawal(wallet=member.wallet, amount_cents=1500,
                                      description="Other request", details={"withdrawal_bucket": bucket})
    db.session.commit()
    cash = member.wallet.available_balance_cents
    response = client.post("/wallet/withdraw/verify", data={"code": code})
    assert b"Maximum withdrawal now: $15.00" in response.data
    db.session.expire_all()
    assert member.wallet.available_balance_cents == cash
    assert member.wallet.pending_withdrawal_cents == 1500
    assert db.session.scalars(select(Transaction.id).where(
        Transaction.user_id == member.id, Transaction.kind == "withdrawal"
    )).all() == [hold.id]
