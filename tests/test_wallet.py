"""Wallet deposit, withdrawal and tenant-isolation tests."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.extensions import db
from app.models import Investment, Transaction
from app.services.errors import ServiceError
from app.services.wallet import (
    credit_due_deposit_growth,
    demo_approve_withdrawal,
    demo_confirm_deposit,
    demo_reject_withdrawal,
    request_deposit,
    request_withdrawal,
    wallet_totals,
)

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
    user = make_user(email="withdraw@example.com")
    deposit = fund_wallet(user, 100_000)
    day = date(2027, 1, 10)
    deposit.details = {
        **deposit.details,
        "daily_growth_starts_on": (day - timedelta(days=17)).isoformat(),
    }
    db.session.commit()
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: day)
    credit_due_deposit_growth(user=user, as_of=day)
    return user, str(deposit.investment_id)


def test_withdrawal_reserves_and_rejection_refunds(app, eligible_account):
    user, account_id = eligible_account
    before = wallet_totals(user)["available_cents"]
    args = dict(user=user, account_id=account_id, amount_cents=3000,
                network="bsc", destination_address="0x" + "cd" * 20)
    request = request_withdrawal(**args)
    assert request.status == "pending"
    assert wallet_totals(user)["available_cents"] == before - 3030
    assert wallet_totals(user)["pending_cents"] == 3030

    demo_reject_withdrawal(user=user, transaction_id=request.id)
    assert wallet_totals(user)["available_cents"] == before
    assert wallet_totals(user)["pending_cents"] == 0
    assert request.status == "rejected"
    assert db.session.scalar(select(func.count(Transaction.id)).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal_refund"
    )) == 1

    again = request_withdrawal(**args)
    demo_approve_withdrawal(user=user, transaction_id=again.id)
    assert wallet_totals(user)["available_cents"] == before - 3030
    assert wallet_totals(user)["pending_cents"] == 0
    assert again.status == "completed"


def test_withdrawal_cannot_exceed_available_balance(app, eligible_account):
    user, account_id = eligible_account
    before = wallet_totals(user)["available_cents"]
    with pytest.raises(ServiceError, match="cannot cover"):
        request_withdrawal(
            user=user, account_id=account_id, amount_cents=before,
            network="bsc", destination_address="0x" + "cd" * 20,
        )
    assert wallet_totals(user)["available_cents"] == before
    assert wallet_totals(user)["pending_cents"] == 0


def test_cross_tenant_actions_are_denied(app, client):
    owner = make_user(email="owner-a@example.com")
    outsider = make_user(email="owner-b@example.com")
    confirmed = fund_wallet(owner, 100_000)
    pending = request_deposit(
        user=owner, amount_cents=100_000, network="bsc", transaction_id="pending123",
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
    form["transaction_id"] = "tron-transfer123"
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


def test_each_verified_deposit_adds_one_daily_credit(app, client):
    user = make_user(email="daily-wallet-growth@example.com")
    deposit = fund_wallet(user, 100_000)
    today = deposit.settled_at.date()
    assert credit_due_deposit_growth(user=user, as_of=today)["credited_cents"] == 433
    assert credit_due_deposit_growth(user=user, as_of=today)["credited_cents"] == 0

    fund_wallet(user, 100_000)
    assert credit_due_deposit_growth(user=user, as_of=today)["credited_cents"] == 433
    assert credit_due_deposit_growth(user=user, as_of=today)["credited_cents"] == 0
    assert credit_due_deposit_growth(user=user, as_of=today + timedelta(days=1))["credited_cents"] == 866

    login(client, user.email)
    dashboard = client.get("/dashboard")
    assert b"$8.66" in dashboard.data
    assert b"$4.33/day" in dashboard.data
