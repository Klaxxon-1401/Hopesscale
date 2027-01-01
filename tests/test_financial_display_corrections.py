"""Regression checks for forecast wording, future periods and deposit reporting."""

from datetime import datetime, timedelta, timezone

import pytest
from flask import g

from app.extensions import db
from app.forms import InvestmentForm
from app.models import Investment, InvestmentReturnAccrual
from app.routes.portfolio import _portfolio_context
from app.services.ledger import credit
from tests.conftest import fund_wallet, login, make_user


@pytest.mark.parametrize("offset,expected", [
    (-1, [3, 5, 6, 7]),  # Today's period still has one microsecond left.
    (0, [5, 6, 7, 8]),
    (1, [5, 6, 7, 8]),
])
def test_upcoming_excludes_recorded_and_overdue_periods(app, monkeypatch, offset, expected):
    start = datetime(2027, 1, 1, 16, 30, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: start)
    member = make_user(email="future@example.com")
    deposit = fund_wallet(member, 100_000)
    account = db.session.get(Investment, deposit.investment_id)
    # Simulate a stale schedule with gaps. Period 2 is overdue, and period 4
    # already has a record despite its future scheduled completion time.
    for index in (1, 4):
        db.session.add(InvestmentReturnAccrual(
            tenant_id=member.tenant_id, investment_id=account.id, period_index=index,
            period_started_at=start + timedelta(days=index - 1),
            period_ended_at=start + timedelta(days=index), amount_cents=400,
            calculation_version="base-calendar-v1",
        ))
    db.session.commit()
    now = start + timedelta(days=3, microseconds=offset)
    monkeypatch.setattr("app.routes.portfolio.utcnow", lambda: now)
    # Inspect the read-only view before the normal request hook catches up.
    with app.test_request_context("/portfolio"):
        g.user = member
        context = _portfolio_context(InvestmentForm())
    items = context["schedules"][account.id]
    assert [item.installment_number for item in items] == expected
    assert all(item.amount_cents == 400 for item in items)
    assert context["accrual_metrics"][account.id]["unsettled_cents"] == 800
    assert context["paid_counts"][account.id] == 0


def test_matured_account_keeps_unpaid_history_without_future_estimates(app, client, monkeypatch):
    now = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: now)
    member = make_user(email="matured@example.com")
    deposit = fund_wallet(member, 100_000)
    account = db.session.get(Investment, deposit.investment_id)
    account.status = "matured"
    start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    db.session.add(InvestmentReturnAccrual(
        tenant_id=member.tenant_id, investment_id=account.id, period_index=1,
        period_started_at=start, period_ended_at=start + timedelta(days=1),
        amount_cents=399, calculation_version="base-calendar-v1",
    ))
    db.session.commit()
    login(client, member.email)
    body = client.get("/portfolio").get_data(as_text=True)
    assert "Accumulated unsettled returns</span><strong>$3.99" in body
    assert "Upcoming daily accrual estimates" not in body
    assert "View full recorded daily accrual history" in body


def test_wallet_and_admin_use_same_verification_with_distinct_scopes(app, client):
    member = make_user(email="principal@example.com")
    other = make_user(email="other@example.com", referrer=member)
    admin = make_user(email="finance@example.com")
    admin.role = "admin"
    fund_wallet(member, 100_000)
    matured = fund_wallet(member, 50_000)
    db.session.get(Investment, matured.investment_id).status = "matured"
    fund_wallet(other, 60_000)
    credit(wallet=member.wallet, amount_cents=12_500, kind="deposit",
           description="Historical deposit without verification", details={})
    missing_time = credit(wallet=member.wallet, amount_cents=7_500, kind="deposit",
                          description="Missing settlement timestamp",
                          details={"verification_status": "operator_reviewed"})
    missing_time.settled_at = None
    db.session.commit()
    cash = member.wallet.available_balance_cents
    login(client, member.email)
    wallet = client.get("/wallet").get_data(as_text=True)
    assert "Lifetime completed deposits $1,700.00" in wallet
    assert "Verified deposit principal</span> <strong>$1,500.00" in " ".join(wallet.split())
    assert "Active investment principal $1,000.00" in wallet
    admin_client = app.test_client()
    login(admin_client, admin.email)
    finance = admin_client.get("/admin/finance").get_data(as_text=True)
    deposits = finance.split("Total verified deposits")[1].split("</article>")[0]
    assert "$2,100.00" in deposits and "3 verified deposits" in deposits
    assert "$1,600.00" in finance.split("Active investment principal")[1].split("</article>")[0]
    assert "Estimated daily accruals" in finance and "Daily credit date" not in finance
    assert "Returns settle to wallets on the 10th and 25th UTC" in finance
    assert "scheduled withdrawals of settled returns and referral income" in finance
    assert "Spot bonuses can be requested separately" in finance
    assert member.wallet.available_balance_cents == cash
