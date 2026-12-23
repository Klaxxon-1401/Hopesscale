from datetime import date

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Investment, Transaction
from app.services.wallet import withdrawal_sources
from app.services.ledger import credit
from app.utils import add_months
from tests.conftest import fund_wallet, login, make_user


@pytest.mark.parametrize("window_day", [10, 25])
def test_member_request_and_admin_review(app, client, monkeypatch, window_day):
    member = make_user(email="member@example.com")
    affiliate = make_user(email="affiliate@example.com", referrer=member)
    admin = make_user(email="reviewer@example.com")
    admin.role = "admin"
    db.session.commit()
    fixed_account_day = date(2027, 1, 1)
    monkeypatch.setattr("app.services.investments.utc_today", lambda: fixed_account_day)
    fund_wallet(member, 100_000)
    fund_wallet(member, 100_000)
    fund_wallet(affiliate, 100_000)
    first, second = db.session.scalars(select(Investment).where(
        Investment.user_id == member.id).order_by(Investment.created_at)).all()
    day = date(2027, 1, window_day)
    # A scheduled installment, not a daily-credit threshold, makes this
    # account eligible for a withdrawal request on the payout date.
    scheduled_amount = first.monthly_return_cents // 2
    credit(
        wallet=member.wallet,
        amount_cents=scheduled_amount,
        kind="return",
        description="Test scheduled installment",
        investment_id=first.id,
        details={"scheduled_on": day.isoformat(), "installment_number": 1},
        idempotency_key=f"test-scheduled-payout-{window_day}",
    )
    db.session.commit()
    today = day
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: today)
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: today)
    login(client, member.email)
    reviewer = app.test_client()
    login(reviewer, admin.email)
    wallet = client.get("/wallet")
    assert wallet.status_code == 200
    next_window = day.replace(day=25) if window_day == 10 else add_months(day.replace(day=10), 1)
    assert next_window.strftime("%b %d, %Y").encode() in wallet.data
    assert b"Requests open today" in wallet.data
    assert b"Daily progress tracks the next installment" in wallet.data
    assert b"scheduled payout available before the fee" in wallet.data
    assert b"Spot bonus and referral balance available: $130.00" in wallet.data
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert b"Payment schedule" in dashboard.data
    assert b"Five-level commission summary" in dashboard.data
    assert b"$2,191.90" in dashboard.data
    assert b"Next 12 months" in dashboard.data
    assert b"Scheduled credits to your wallet" not in dashboard.data
    rows, commissions = withdrawal_sources(member)
    assert 0 <= rows[str(first.id)]["daily"] <= rows[str(first.id)]["required"]
    assert commissions == 13000
    available = rows[str(first.id)]["available"]
    form = dict(account_id=str(first.id), amount=f"{available / 100:.2f}",
                network="bsc", destination_address="0x" + "cd" * 20,
                acknowledge="y", include_affiliate="y")
    today = day.replace(day=9)
    assert b"Requests closed today" in client.get("/wallet").data
    assert client.post("/wallet/withdraw", data=form).status_code == 400
    today = day
    assert client.post("/wallet/withdraw", data={**form, "account_id": str(second.id)}).status_code == 400
    assert client.post("/wallet/withdraw", data={**form, "include_affiliate": ""}).status_code == 400
    for action in ("reject", "approve"):
        assert client.post("/wallet/withdraw", data=form).status_code == 302
        tx = db.session.scalar(select(Transaction).where(Transaction.kind == "withdrawal", Transaction.status == "pending"))
        assert tx.investment_id == first.id
        assert tx.details["affiliate_debit_cents"] == tx.details["service_fee_cents"]
        queue = reviewer.get("/admin")
        assert tx.reference.encode() in queue.data
        assert client.post("/wallet/withdraw", data=form).status_code == 400
        assert reviewer.post(f"/admin/withdrawals/{tx.id}/{action}", data={"external_transaction_id": "demo-001"}).status_code == 302
        assert tx.status == ("rejected" if action == "reject" else "completed")
        assert member.wallet.pending_withdrawal_cents == 0
        remaining, affiliates = withdrawal_sources(member)
        assert remaining[str(first.id)]["available"] == (available if action == "reject" else 0)
        assert affiliates == commissions - (0 if action == "reject" else tx.details["service_fee_cents"])
