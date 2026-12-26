"""Wallet deposit, withdrawal and tenant-isolation tests."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.extensions import db
from app.models import Investment, Transaction
from app.services.errors import ServiceError
from app.services.wallet import (
    demo_approve_withdrawal,
    demo_confirm_deposit,
    demo_reject_withdrawal,
    request_deposit,
    request_withdrawal,
    wallet_totals,
)
from app.services.investments import (
    credit_due_returns,
    daily_return_amount_cents,
    payout_accrual_for_investment,
)
from app.services.ledger import credit

from .conftest import fund_wallet, login, make_user


def test_deposit_is_pending_until_confirmed(app):
    user = make_user(email="deposit@example.com", workspace_name="Deposit House")
    request = request_deposit(
        user=user,
        amount_cents=100_000,
        network="bsc",
        source_address="0x" + "ab" * 20,
        tx_hash="0x" + "cd" * 32,
    )
    assert request.status == "pending"
    assert wallet_totals(user)["available_cents"] == 0

    confirmed = demo_confirm_deposit(user=user, transaction_id=request.id)
    assert confirmed.status == "completed"
    assert confirmed.settled_at is not None
    assert wallet_totals(user)["available_cents"] == 5_000

    with pytest.raises(ServiceError):
        demo_confirm_deposit(user=user, transaction_id=request.id)


def test_deposit_amount_limits_and_duplicate_hash(app):
    user = make_user(email="limits@example.com", workspace_name="Limit House")
    with pytest.raises(ServiceError):
        request_deposit(
            user=user,
            amount_cents=100,
            network="bsc",
            source_address="0x" + "ab" * 20,
        )

    tx_hash = "0x" + "ef" * 32
    request_deposit(
        user=user,
        amount_cents=100_000,
        network="bsc",
        source_address="0x" + "ab" * 20,
        tx_hash=tx_hash,
    )
    with pytest.raises(ServiceError):
        request_deposit(
            user=user,
            amount_cents=100_000,
            network="bsc",
            source_address="0x" + "ab" * 20,
            tx_hash=tx_hash,
        )


@pytest.fixture
def eligible_account(monkeypatch):
    """Build an earnings-only wallet with bonus, daily return and referral credits."""
    user = make_user(email="withdraw@example.com")
    day = date(2027, 1, 10)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: day)
    credit(wallet=user.wallet, amount_cents=5_000, kind="return",
           description="Test spot bonus", details={"credit_type": "deposit_bonus"})
    credit(wallet=user.wallet, amount_cents=4_000, kind="return",
           description="Test daily return", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=user.wallet, amount_cents=4_000, kind="referral",
           description="Test referral commission", details={"level": 1})
    db.session.commit()
    return user


def test_withdrawal_reserves_total_earnings_and_rejection_refunds(app, eligible_account):
    user = eligible_account
    before = wallet_totals(user)["available_cents"]
    assert before == 13_000
    request = request_withdrawal(
        user=user, amount_cents=10_000,
        network="bsc", destination_address="0x" + "cd" * 20,
    )
    assert request.status == "pending"
    assert request.investment_id is None
    assert request.details["requested_net_cents"] == 10_000
    assert request.details["earnings_debit_cents"] == 10_100
    assert request.details["service_fee_cents"] == 100
    assert wallet_totals(user)["available_cents"] == before - 10_100
    assert wallet_totals(user)["pending_cents"] == 10_100

    demo_reject_withdrawal(user=user, transaction_id=request.id)
    assert wallet_totals(user)["available_cents"] == before
    assert wallet_totals(user)["pending_cents"] == 0
    assert request.status == "rejected"
    assert db.session.scalar(select(func.count(Transaction.id)).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal_refund"
    )) == 1

    again = request_withdrawal(
        user=user, amount_cents=10_000,
        network="bsc", destination_address="0x" + "cd" * 20,
    )
    demo_approve_withdrawal(user=user, transaction_id=again.id)
    assert wallet_totals(user)["available_cents"] == before - 10_100
    assert wallet_totals(user)["pending_cents"] == 0
    assert again.status == "completed"


def test_withdrawal_cannot_spend_invested_principal(app, monkeypatch):
    from datetime import datetime, timezone

    approval_at = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="withdraw-only-earnings@example.com")
    deposit = fund_wallet(user, 100_000)
    account = db.session.get(Investment, deposit.investment_id)

    # Approval immediately credits the $50 spot bonus and allocates the $1,000
    # principal to the account. No daily return is due before 24 hours.
    assert wallet_totals(user)["available_cents"] == 5_000
    assert account.principal_cents == 100_000
    assert account.daily_credits_credited == 0

    withdrawal = request_withdrawal(
        user=user,
        amount_cents=4_950,
        network="bsc",
        destination_address="0x" + "cd" * 20,
    )
    assert withdrawal.amount_cents == 5_000  # $49.50 net + $0.50 fee.
    assert withdrawal.investment_id is None
    assert wallet_totals(user)["available_cents"] == 0
    assert wallet_totals(user)["pending_cents"] == 5_000
    assert db.session.get(Investment, account.id).principal_cents == 100_000


def test_withdrawal_can_use_all_available_earnings_not_half_month_limit(app, eligible_account):
    user = eligible_account
    before = wallet_totals(user)["available_cents"]
    # With $130 available, the max net request is $128.71 after the 1% fee.
    request = request_withdrawal(
        user=user, amount_cents=12_871,
        network="bsc", destination_address="0x" + "cd" * 20,
    )
    assert request.amount_cents == 13_000
    assert request.details["requested_net_cents"] == 12_871
    assert request.details["service_fee_cents"] == 129
    assert wallet_totals(user)["available_cents"] == 0
    assert wallet_totals(user)["pending_cents"] == 13_000

    with pytest.raises(ServiceError, match="exceeds available earnings"):
        request_withdrawal(
            user=user, amount_cents=1,
            network="bsc", destination_address="0x" + "cd" * 20,
        )


def test_withdrawals_are_only_available_on_the_10th_and_25th(app, eligible_account, monkeypatch):
    user = eligible_account
    for blocked_day in (date(2027, 1, 9), date(2027, 1, 11), date(2027, 1, 24), date(2027, 1, 26)):
        monkeypatch.setattr("app.services.wallet.utc_today", lambda value=blocked_day: value)
        with pytest.raises(ServiceError, match="10th and 25th"):
            request_withdrawal(
                user=user, amount_cents=1_000,
                network="bsc", destination_address="0x" + "cd" * 20,
            )
    for open_day in (date(2027, 1, 10), date(2027, 1, 25)):
        monkeypatch.setattr("app.services.wallet.utc_today", lambda value=open_day: value)
        request = request_withdrawal(
            user=user, amount_cents=1_000,
            network="bsc", destination_address="0x" + "cd" * 20,
        )
        demo_reject_withdrawal(user=user, transaction_id=request.id)


def test_cross_tenant_actions_are_denied(app, client):
    owner = make_user(email="owner-a@example.com")
    outsider = make_user(email="owner-b@example.com")
    confirmed = fund_wallet(owner, 100_000)
    pending = request_deposit(
        user=owner, amount_cents=100_000, network="bsc", transaction_id="0x" + "ab" * 32,
        source_address="0x" + "ab" * 20,
    )

    with pytest.raises(ServiceError, match="not found"):
        demo_confirm_deposit(user=outsider, transaction_id=pending.id)
    assert pending.status == "pending"

    login(client, outsider.email)
    response = client.post(f"/portfolio/{confirmed.investment_id}/simulate-return")
    assert response.status_code == 404
    assert db.session.get(Investment, confirmed.investment_id).installments_credited == 0


def test_activity_filters_scope_to_current_user(app, client):
    user = make_user(email="activity@example.com", workspace_name="Activity House")
    own = fund_wallet(user, 100_000)
    other = fund_wallet(make_user(email="other-activity@example.com"), 100_000)
    login(client, user.email)

    deposits = client.get("/activity?kind=deposit")
    assert deposits.status_code == 200
    table = deposits.data.split(b"<tbody>", 1)[1].split(b"</tbody>", 1)[0]
    assert own.reference.encode() in table
    assert other.reference.encode() not in table
    assert b"Funded Hopesscale" not in table

    investments = client.get("/activity?kind=investment")
    assert investments.status_code == 200
    assert b"Funded Hopesscale account" in investments.data
    assert own.reference.encode() not in investments.data



def test_deposit_uses_only_the_configured_receiving_address(app, client):
    user = make_user(email="wallet-networks@example.com")
    tron_address = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"
    bsc_address = app.config["DEPOSIT_ADDRESSES"]["bsc"]
    app.config["DEPOSIT_ADDRESSES"] = {"bsc": bsc_address, "tron": tron_address}
    login(client, user.email)

    wallet = client.get("/wallet")
    assert bsc_address.encode() in wallet.data
    assert tron_address.encode() in wallet.data
    assert b"Binance Smart Chain" in wallet.data
    assert b"Tron Chain" in wallet.data
    assert b'<option value="ethereum">' not in wallet.data

    form = {"amount": "1000.00", "network": "tron", "source_address": tron_address}
    assert client.post("/wallet/deposit", data=form).status_code == 400
    form["transaction_id"] = "ab" * 32
    assert client.post("/wallet/deposit", data=form).status_code == 302
    deposit = db.session.scalar(select(Transaction).where(Transaction.user_id == user.id))
    assert deposit.details["platform_address"] == tron_address
    assert deposit.details["asset"] == "USDT"
    assert deposit.status == "pending"

    app.config["DEPOSIT_ADDRESSES"]["tron"] = tron_address[:-1] + "1"
    response = client.post("/wallet/deposit", data=form)
    assert response.status_code == 400
    assert b"Deposits on Tron Chain are currently unavailable." in response.data
    assert db.session.scalar(select(func.count(Transaction.id))) == 1


def test_daily_return_is_credited_after_24_hours_and_dashboard_shows_posted_amount(app, client, monkeypatch):
    from datetime import datetime, timezone

    approval_at = datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    user = make_user(email="daily-wallet-growth@example.com")
    deposit = fund_wallet(user, 100_000)
    account = db.session.get(Investment, deposit.investment_id)

    before_due = approval_at + timedelta(hours=23, minutes=59, seconds=59)
    progress = payout_accrual_for_investment(account, as_of=before_due)
    assert progress["accrued_cents"] == 0
    assert credit_due_returns(user_id=user.id, as_of=before_due).credited_count == 0
    assert wallet_totals(user)["available_cents"] == 5_000  # 5% bonus only

    due_at = approval_at + timedelta(hours=24)
    monkeypatch.setattr("app.services.investments.utcnow", lambda: due_at)
    result = credit_due_returns(user_id=user.id, as_of=due_at)
    expected_daily = daily_return_amount_cents(12_381, date(2027, 1, 5))
    assert expected_daily == 400  # January's first 12 earning days receive the remainder cents.
    assert result.credited_count == 1
    assert result.credited_cents == expected_daily
    assert wallet_totals(user)["available_cents"] == 5_000 + expected_daily
    assert credit_due_returns(user_id=user.id, as_of=due_at).credited_count == 0

    monkeypatch.setattr("app.services.investments.utcnow", lambda: due_at)
    login(client, user.email)
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert b"Daily return credited today" in dashboard.data
    assert b"Daily returns are credited after each completed 24-hour period" in dashboard.data
    assert b"$4.00" in dashboard.data
