"""Route-level tests for earnings-only withdrawals on fixed request dates."""

from datetime import date

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Transaction
from app.services.ledger import credit
from app.services.wallet import admin_confirm_withdrawal, wallet_totals
from tests.conftest import login, make_user


@pytest.mark.parametrize("window_day", [10, 25])
def test_member_can_withdraw_any_available_earnings_on_10th_or_25th(
    app, client, monkeypatch, window_day
):
    member = make_user(email=f"withdraw-member-{window_day}@example.com")
    admin = make_user(email=f"withdraw-admin-{window_day}@example.com")
    admin.role = "admin"
    db.session.commit()

    # The spendable wallet consists only of earnings credits, not principal.
    credit(wallet=member.wallet, amount_cents=5_000, kind="return",
           description="Daily return", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=member.wallet, amount_cents=4_000, kind="return",
           description="Daily return", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=member.wallet, amount_cents=4_000, kind="referral",
           description="Level 1 referral commission", details={"level": 1})
    db.session.commit()
    assert wallet_totals(member)["available_cents"] == 13_000

    today = date(2027, 1, window_day)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: today)
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: today)
    login(client, member.email)
    admin_client = app.test_client()
    login(admin_client, admin.email)

    wallet_page = client.get("/wallet")
    assert wallet_page.status_code == 200
    assert b"Requests open today" in wallet_page.data
    assert b"Scheduled returns and commissions balance" in wallet_page.data
    assert b"Requestable now" in wallet_page.data
    assert b"$130.00" in wallet_page.data
    assert b"on the 10th and 25th" in wallet_page.data
    assert b"account_id" not in wallet_page.data

    # Date windows are enforced server-side, not only by a disabled button.
    closed_day = date(2027, 1, 9 if window_day == 10 else 24)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: closed_day)
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: closed_day)
    closed = client.post("/wallet/withdraw", data={
        "amount": "120.00",
        "acknowledge": "y",
    })
    assert closed.status_code == 400
    assert wallet_totals(member)["available_cents"] == 13_000

    monkeypatch.setattr("app.services.wallet.utc_today", lambda: today)
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: today)
    response = client.post("/wallet/withdraw", data={
        "amount": "120.00",
        "acknowledge": "y",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    response = client.post("/wallet/withdraw/verify", data={
        "code": app.extensions["email_otp_test_outbox"][member.email],
    })
    assert response.status_code == 302

    withdrawal = db.session.scalar(select(Transaction).where(
        Transaction.user_id == member.id,
        Transaction.kind == "withdrawal",
        Transaction.status == "pending",
    ))
    assert withdrawal is not None
    assert withdrawal.investment_id is None
    assert withdrawal.details["requested_net_cents"] == 11_760
    assert withdrawal.details["service_fee_cents"] == 240
    assert withdrawal.amount_cents == 12_000
    assert withdrawal.details["earnings_debit_cents"] == 12_000
    assert wallet_totals(member)["available_cents"] == 1_000
    assert wallet_totals(member)["pending_cents"] == 12_000

    queue = admin_client.get("/admin")
    assert withdrawal.reference.encode() in queue.data
    assert admin_confirm_withdrawal(
        transaction_id=withdrawal.id,
        external_tx_id=f"LOCAL-WITHDRAW-{window_day}",
        admin_email=admin.email,
    ).status == "completed"
    assert wallet_totals(member)["pending_cents"] == 0
    assert wallet_totals(member)["available_cents"] == 1_000
