"""Focused regression coverage for the member dashboard financial cards."""

from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual
from app.services.ledger import credit, debit, reserve_pending_withdrawal
from app.services.investments import credit_due_returns
from app.services.wallet import eligible_earnings_summary
from tests.conftest import fund_wallet, login, make_user


def test_dashboard_financial_cards_reconcile_without_double_counting(app, client, monkeypatch):
    now = datetime(2027, 1, 13, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.investments.utcnow", lambda: now)
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    user = make_user(email="dashboard-cards@example.com")
    deposit = fund_wallet(user, 100_000)
    deposit.settled_at = now - timedelta(days=2)
    investment = db.session.get(Investment, deposit.investment_id)

    settled_return = credit(
        wallet=user.wallet,
        amount_cents=2_000,
        kind="return",
        description="Synthetic settled daily return", settled_at=now,
        investment_id=investment.id,
        details={"credit_type": "daily_deposit_growth"},
    )
    credit(wallet=user.wallet, amount_cents=3_000, kind="referral",
           description="Synthetic level one", details={"level": 1})
    credit(wallet=user.wallet, amount_cents=1_000, kind="referral",
           description="Synthetic level two", details={"level": 2})
    debit(wallet=user.wallet, amount_cents=1_000, kind="withdrawal",
          description="Synthetic completed gross withdrawal",
          details={"withdrawal_bucket": "scheduled"})
    reserve_pending_withdrawal(wallet=user.wallet, amount_cents=500,
        description="Synthetic pending reservation", details={"withdrawal_bucket": "scheduled"})

    period_end = now - timedelta(days=1)
    db.session.add_all([
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investment.id, period_index=1,
            period_started_at=period_end - timedelta(days=1), period_ended_at=period_end,
            amount_cents=2_000, calculation_version="test", historical_transaction_id=settled_return.id,
        ),
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investment.id, period_index=2,
            period_started_at=period_end, period_ended_at=period_end + timedelta(hours=1),
            amount_cents=200, calculation_version="test",
        ),
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investment.id, period_index=3,
            period_started_at=period_end + timedelta(hours=1), period_ended_at=now,
            amount_cents=400, calculation_version="test",
        ),
    ])
    db.session.commit()

    assert login(client, user.email).status_code == 302
    response = client.get("/dashboard")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    for label in (
        "Investment Principal", "Daily Investment Returns", "Spot Bonus", "Level Income",
        "Total Net Earnings", "Available Wallet Balance", "Accumulated unsettled returns",
        "Settled investment returns", "Pending reservations", "Withdrawal eligible now",
    ):
        assert label in body
    # $1,000 active principal; one account.
    assert "$1,000.00" in body
    assert "1 active investment account" in body
    # Latest accrual is $4.00; unsettled accruals total $6.00.
    assert "$4.00" in body and "$6.00" in body
    # Spot $50 + settled returns $20 + level income $40 + unsettled $6 - gross withdrawal $10.
    assert "$106.00" in body
    assert "Combined daily earnings</span><strong>$4.00" in body
    assert "Jan 13, 2027 UTC" in body
    # Available cash $95, pending reservation $5, and unsettled accruals are not withdrawable.
    assert "$95.00" in body and "$5.00" in body
    # The $6 unsettled accrual is excluded from the wallet withdrawal calculation.
    assert eligible_earnings_summary(user)["requestable_cents"] == 5_000
    assert "Level 1" in body and "3.00%" in body
    assert "Level 2" in body and "1.00%" in body
    assert body.count("$20.00") >= 1


def _freeze_clock(monkeypatch, now):
    for module in ("wallet", "investments", "investment_returns"):
        monkeypatch.setattr(f"app.services.{module}.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.portfolio.utcnow", lambda: now)


def test_catch_up_combines_only_latest_utc_day_and_reconciles_portfolio(app, client, monkeypatch):
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)
    _freeze_clock(monkeypatch, start)
    member = make_user(email="combined-days@example.com")
    fund_wallet(member, 100_000)
    _freeze_clock(monkeypatch, start + timedelta(hours=23))
    fund_wallet(member, 50_000)
    login(client, member.email)
    empty = client.get("/dashboard").get_data(as_text=True)
    assert "Combined daily earnings</span><strong>$0.00" in empty
    assert "No daily accruals recorded yet" in empty

    # Nine days per account catch up in two settlement credits, not 18 credits.
    _freeze_clock(monkeypatch, start + timedelta(days=9, hours=23))
    settlement = credit_due_returns(user_id=member.id)
    assert (settlement.credited_count, settlement.credited_cents) == (2, 5400)
    settled = client.get("/dashboard").get_data(as_text=True)
    assert "Combined daily earnings</span><strong>$6.00" in settled
    assert "Jan 10, 2027 UTC" in settled
    assert "Settled investment returns</span><strong>$54.00" in settled
    assert "Accumulated unsettled returns</span><strong>$0.00" in settled

    debit(wallet=member.wallet, amount_cents=1500, kind="withdrawal",
          description="Completed gross", details={"withdrawal_bucket": "scheduled",
                                                  "service_fee_cents": 30})
    reserve_pending_withdrawal(wallet=member.wallet, amount_cents=500,
                               description="Pending", details={"withdrawal_bucket": "spot"})
    db.session.commit()
    # At midnight only the first account has completed another earning period.
    _freeze_clock(monkeypatch, start + timedelta(days=10))
    midnight = client.get("/dashboard").get_data(as_text=True)
    assert "Jan 11, 2027 UTC" in midnight
    assert "Combined daily earnings</span><strong>$4.00" in midnight
    _freeze_clock(monkeypatch, start + timedelta(days=10, hours=23))
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Combined daily earnings</span><strong>$6.00" in dashboard
    assert "$120.00" in dashboard.split("Total Net Earnings")[1].split("</article>")[0]
    portfolio = " ".join(client.get("/portfolio").get_data(as_text=True).split())
    for label, amount in (("Total credited earnings", "129.00"), ("Unsettled daily returns", "6.00"),
                          ("Completed gross withdrawals", "15.00"), ("Total Net Earnings", "120.00"),
                          ("Wallet cash", "109.00")):
        assert f"{label}</span> <strong>${amount}</strong>" in portfolio
    assert "Latest daily accrual</span><strong>$4.00" in portfolio
    assert "Latest daily accrual</span><strong>$2.00" in portfolio
    for page in (dashboard, portfolio):
        assert "Withdrawal eligible now (gross)</span><strong>$70.00" in page


def test_combined_day_exceeds_recent_list_and_excludes_other_members(app, client, monkeypatch):
    start = datetime(2027, 2, 1, 12, tzinfo=timezone.utc)
    _freeze_clock(monkeypatch, start)
    other = make_user(email="other-days@example.com")
    member = make_user(email="many-days@example.com", referrer=other)
    for _ in range(11):
        fund_wallet(member, 100_000)
    fund_wallet(other, 100_000)
    _freeze_clock(monkeypatch, start + timedelta(days=1))
    credit_due_returns()
    login(client, member.email)
    body = client.get("/dashboard").get_data(as_text=True)
    # February 2027 has 28 days. Each account records $4.43 on day one.
    assert "Combined daily earnings</span><strong>$48.73" in body
    assert "Feb 02, 2027 UTC" in body
