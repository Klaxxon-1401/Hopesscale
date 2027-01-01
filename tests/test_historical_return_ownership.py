"""Historical payment links are evidence only for their actual account owner."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import InvestmentReturnAccrual, Transaction
from app.services import ledger, wallet
from app.services.errors import ServiceError
from app.services.financial_display import credited_earnings_summary
from tests.conftest import fund_wallet, login, make_user


NOW = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)


@pytest.fixture
def member(app, monkeypatch):
    for module in ("wallet", "investment_returns", "investments"):
        monkeypatch.setattr(f"app.services.{module}.utcnow", lambda: NOW)
    monkeypatch.setattr(wallet, "utc_today", lambda: NOW.date())
    return make_user(email="credit@example.com")


def link(tx, investment_id, tenant_id, index=1, amount=3000):
    end = NOW - timedelta(days=3-index)
    db.session.add(InvestmentReturnAccrual(
        investment_id=investment_id, tenant_id=tenant_id, period_index=index,
        period_started_at=end - timedelta(days=1), period_ended_at=end,
        amount_cents=amount, calculation_version="test", historical_transaction_id=tx.id,
    ))


def payment(member, account, **changes):
    args = dict(wallet=member.wallet, amount_cents=3000, description="Historical",
                kind="return", investment_id=account, settled_at=NOW,
                details={"credit_type": "daily_deposit_growth"})
    return ledger.credit(**{**args, **changes})


@pytest.mark.parametrize("case", ["same", "cross", "tenant", "wrong_account", "duplicate",
                                  "missing_account", "unsettled", "wrong_amount", "early",
                                  "bonus", "referral", "debit", "pending", "split_daily",
                                  "split_unknown", "bad_month"])
def test_conflicting_evidence_excludes_credit_without_touching_cash(member, case):
    deposit = fund_wallet(member, 100_000)
    account = deposit.investment_id
    tenant = member.tenant_id
    if case in ("same", "cross", "tenant"):
        peer = make_user(email="peer@example.com", referrer=member if case == "same" else None)
        assert (peer.tenant_id == tenant) == (case == "same")
        tenant = peer.tenant_id
        if case != "tenant":
            account = fund_wallet(peer, 100_000).investment_id
    if case == "debit":
        tx = ledger.debit(wallet=member.wallet, amount_cents=3000, kind="return",
                          description="Reversal", details={"credit_type": "daily_deposit_growth"})
    elif case == "referral":
        tx = payment(member, account, kind="referral", details={"level": 1})
    elif case == "bonus":
        deposit.settled_at = NOW - timedelta(days=2)
        tx = payment(member, account, details={"credit_type": "deposit_bonus",
                                               "deposit_id": str(deposit.id)})
    else:
        tx = payment(member, None if case == "missing_account" else account)
    if case == "split_unknown":
        tx.details = {}
    if case == "bad_month":
        tx.details = {"month_number": 1, "scheduled_on": "invalid"}
    if case == "unsettled":
        tx.settled_at = None
    if case == "pending":
        tx.status = "pending"
    if case == "early":
        tx.settled_at = NOW - timedelta(days=5)
    if case == "wrong_account":
        account = fund_wallet(member, 100_000).investment_id
    split = case in ("split_daily", "split_unknown")
    amount = 1500 if split else 3000
    link(tx, account, tenant, amount=2999 if case == "wrong_amount" else amount)
    if case == "duplicate" or split:
        link(tx, account, tenant, index=2, amount=amount)
    db.session.commit()
    cash = member.wallet.available_balance_cents
    report = credited_earnings_summary(member)
    assert tx.id in report["disputed_link_ids"]
    assert tx.id not in report["historical_return_ids"]
    assert report["settled_return_cents"] == 0
    earnings = wallet.eligible_earnings_summary(member)
    assert earnings["daily_return_earned_cents"] == 0
    if case == "referral":
        assert earnings["referral_commission_cents"] == 0
        assert report["referrals"][tx.id]["ambiguous"]
    if case == "bonus":
        assert earnings["spot_bonus_cents"] == 5000
        assert report["spot"]["statuses"][tx.id] == "review"
    if case in ("same", "cross"):
        assert tx.id not in credited_earnings_summary(peer)["disputed_link_ids"]
    assert member.wallet.available_balance_cents == cash


def test_conflict_after_preview_blocks_final_reservation(member, app, client):
    account = fund_wallet(member, 100_000).investment_id
    tx = payment(member, account, details={})
    link(tx, account, member.tenant_id)
    db.session.commit()
    assert wallet.eligible_earnings_summary(member)["scheduled_requestable_cents"] == 3000
    assert credited_earnings_summary(member)["historical_return_ids"] == {tx.id}
    login(client, member.email)
    response = client.post("/wallet/withdraw", data={"amount": "30.00", "acknowledge": "y"})
    assert response.location.endswith("/wallet/withdraw/verify")
    code = app.extensions["email_otp_test_outbox"][member.email]
    other = make_user(email="other@example.com")
    foreign = fund_wallet(other, 100_000).investment_id
    link(tx, foreign, other.tenant_id)
    db.session.commit()
    cash = member.wallet.available_balance_cents
    assert wallet.eligible_earnings_summary(member)["scheduled_requestable_cents"] == 0
    with pytest.raises(ServiceError, match="exceeds available earnings"):
        wallet.preview_withdrawal_intent(user=member, amount_cents=3000, bucket="scheduled",
                                         request_token=str(uuid4()))
    response = client.post("/wallet/withdraw/verify", data={"code": code})
    assert b"Maximum withdrawal now: $0.00" in response.data
    db.session.expire_all()
    assert member.wallet.pending_withdrawal_cents == 0
    assert member.wallet.available_balance_cents == cash
    assert not db.session.scalar(select(Transaction.id).where(
        Transaction.user_id == member.id, Transaction.kind == "withdrawal"))
    assert b"Manual review" in client.get(f"/portfolio/accounts/{account}/accruals").data
    admin = make_user(email="admin-review@example.com")
    admin.role = "admin"
    db.session.commit()
    admin_client = app.test_client()
    login(admin_client, admin.email)
    assert b"Excluded return credits $30.00" in admin_client.get("/admin/finance").data


def test_valid_credit_survives_unrelated_conflict_and_otp(member, app, client):
    account = fund_wallet(member, 100_000).investment_id
    good = payment(member, account)
    bad = payment(member, account)
    link(good, account, member.tenant_id)
    link(bad, account, member.tenant_id, index=2, amount=2999)
    db.session.commit()
    cash = member.wallet.available_balance_cents
    report = credited_earnings_summary(member)
    assert report["settled_return_cents"] == report["ambiguous_earning_cents"] == 3000
    assert wallet.eligible_earnings_summary(member)["scheduled_requestable_cents"] == 3000
    login(client, member.email)
    response = client.post("/wallet/withdraw", data={"amount": "30.00", "acknowledge": "y"})
    assert response.location.endswith("/wallet/withdraw/verify")
    code = app.extensions["email_otp_test_outbox"][member.email]
    client.post("/wallet/withdraw/verify", data={"code": code})
    db.session.expire_all()
    assert member.wallet.pending_withdrawal_cents == 3000
    assert member.wallet.available_balance_cents == cash - 3000
    assert wallet.eligible_earnings_summary(member)["scheduled_requestable_cents"] == 0
