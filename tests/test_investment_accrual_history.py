"""Portfolio and dashboard views for recorded daily return accruals."""

from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual
from app.services.ledger import credit
from tests.conftest import fund_wallet, login, make_user


def _accrual(user, investment, index, started, amount, *, settled_tx=None):
    return InvestmentReturnAccrual(
        tenant_id=user.tenant_id,
        investment_id=investment.id,
        period_index=index,
        period_started_at=started,
        period_ended_at=started + timedelta(days=1),
        amount_cents=amount,
        calculation_version="base-calendar-v1",
        historical_transaction_id=settled_tx,
    )


def test_portfolio_and_history_reconcile_two_accounts_and_matured_unpaid_returns(app, client, monkeypatch):
    now = datetime(2027, 1, 23, 12, tzinfo=timezone.utc)
    for module in ("wallet", "investments", "investment_returns"):
        monkeypatch.setattr(f"app.services.{module}.utcnow", lambda: now)
    user = make_user(email="accrual-history@example.com")
    first_deposit = fund_wallet(user, 100_000)
    second_deposit = fund_wallet(user, 100_000)
    first = db.session.get(Investment, first_deposit.investment_id)
    matured = db.session.get(Investment, second_deposit.investment_id)
    matured.status = "matured"
    settled_credit = credit(
        wallet=user.wallet,
        amount_cents=300,
        kind="return",
        description="Synthetic linked settlement credit", settled_at=now,
        investment_id=first.id,
        details={"credit_type": "daily_deposit_growth"},
    )
    start = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    db.session.add_all([
        _accrual(user, first, 1, start, 300, settled_tx=settled_credit.id),
        _accrual(user, first, 2, start + timedelta(days=1), 200),
        *[
            _accrual(user, matured, index, start + timedelta(days=index - 1), 20)
            for index in range(1, 22)
        ],
    ])
    db.session.commit()

    assert login(client, user.email).status_code == 302
    portfolio = client.get("/portfolio")
    assert portfolio.status_code == 200
    body = portfolio.get_data(as_text=True)
    assert first.account_code in body and matured.account_code in body
    assert "Total recorded daily returns" in body
    assert "Accumulated unsettled returns" in body
    assert "Settled investment returns" in body
    assert "$5.00" in body  # first account: $3 settled + $2 unsettled
    assert "$4.20" in body  # matured account: 21 recorded, unpaid periods
    assert "$0.20" in body  # latest period on matured account
    assert "21 days remaining" not in body
    assert "View full recorded daily accrual history" in body

    history = client.get(f"/portfolio/accounts/{matured.id}/accruals")
    assert history.status_code == 200
    history_body = history.get_data(as_text=True)
    assert "Page 1 of 2" in history_body
    assert "Accumulating" in history_body
    assert "Running accumulated" in history_body
    assert "$4.20" in history_body
    assert "Period start (UTC)" in history_body and "Period completed (UTC)" in history_body
    older_page = client.get(f"/portfolio/accounts/{matured.id}/accruals?page=2")
    assert older_page.status_code == 200
    assert "Page 2 of 2" in older_page.get_data(as_text=True)
    assert "$0.20" in older_page.get_data(as_text=True)

    first_history = client.get(f"/portfolio/accounts/{first.id}/accruals")
    first_body = first_history.get_data(as_text=True)
    assert "Settled" in first_body and "Accumulating" in first_body
    assert "Running accumulated" in first_body

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    dashboard_body = dashboard.get_data(as_text=True)
    assert "Recent daily accruals" in dashboard_body
    assert "Combined daily earnings</span><strong>$0.20" in dashboard_body
    assert "Jan 22, 2027 UTC" in dashboard_body
    assert "Accumulated unsettled returns</span><strong>$6.20" in dashboard_body
    assert first.account_code in dashboard_body or matured.account_code in dashboard_body


def test_accrual_history_rejects_another_members_investment(app, client):
    owner = make_user(email="accrual-owner@example.com")
    other = make_user(email="accrual-other@example.com", workspace_name="Other Workspace")
    deposit = fund_wallet(owner, 100_000)
    assert login(client, other.email).status_code == 302

    response = client.get(f"/portfolio/accounts/{deposit.investment_id}/accruals")
    assert response.status_code == 404
