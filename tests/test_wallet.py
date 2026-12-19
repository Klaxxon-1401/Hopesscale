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
        network="ethereum",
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
            network="ethereum",
            source_address="0x" + "ab" * 20,
        )

    tx_hash = "0x" + "ef" * 32
    request_deposit(
        user=user,
        amount_cents=100_000,
        network="ethereum",
        source_address="0x" + "ab" * 20,
        tx_hash=tx_hash,
    )
    with pytest.raises(ServiceError):
        request_deposit(
            user=user,
            amount_cents=100_000,
            network="ethereum",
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
        "daily_growth_starts_on": (day - timedelta(days=249)).isoformat(),
    }
    db.session.commit()
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: day)
    credit_due_deposit_growth(user=user, as_of=day)
    return user, str(deposit.investment_id)


def test_withdrawal_reserves_and_rejection_refunds(app, eligible_account):
    user, account_id = eligible_account
    before = wallet_totals(user)["available_cents"]
    args = dict(user=user, account_id=account_id, amount_cents=3000,
                network="ethereum", destination_address="0x" + "cd" * 20)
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
            network="ethereum", destination_address="0x" + "cd" * 20,
        )
    assert wallet_totals(user)["available_cents"] == before
    assert wallet_totals(user)["pending_cents"] == 0


def test_cross_tenant_actions_are_denied(app, client):
    owner = make_user(email="owner-a@example.com")
    outsider = make_user(email="owner-b@example.com")
    confirmed = fund_wallet(owner, 100_000)
    pending = request_deposit(
        user=owner, amount_cents=100_000, network="ethereum",
        source_address="0x" + "ab" * 20,
    )

    with pytest.raises(ServiceError, match="not found"):
        demo_confirm_deposit(user=outsider, transaction_id=pending.id)
    assert pending.status == "pending"

    login(client, outsider.email)
    response = client.post(f"/portfolio/{confirmed.investment_id}/simulate-return")
    assert response.status_code == 302
    assert b"Investment not found" in client.get(response.location).data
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
    assert b"Funded Finpulse" not in table

    investments = client.get("/activity?kind=investment")
    assert investments.status_code == 200
    assert b"Funded Finpulse Capital account" in investments.data
    assert own.reference.encode() not in investments.data

