"""Wallet financial summary and eligibility display regressions."""

from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import Investment, InvestmentReturnAccrual
from app.services.ledger import credit, debit, reserve_pending_withdrawal
from tests.conftest import fund_wallet, login, make_user


def test_member_report_reads_completed_transactions_once(app):
    from sqlalchemy import event
    from app.models import Transaction
    from app.services.financial_display import member_financial_summary

    member = make_user(email="report@example.com")
    peer = make_user(email="peer@example.com", referrer=member)
    other = make_user(email="outside@example.com")
    for owner in (member, peer, other):
        credit(wallet=owner.wallet, amount_cents=12345, kind="deposit",
               description="Unverified deposit", details={})
        credit(wallet=owner.wallet, amount_cents=317, kind="return",
               description="Return", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=member.wallet, amount_cents=91, kind="return",
           description="Unknown credit", details={})
    db.session.commit()
    reads = []

    def count_reads(state):
        if state.is_select and state.statement.column_descriptions[0].get("expr") is Transaction:
            reads.append(state.statement)

    session = db.session()
    event.listen(session, "do_orm_execute", count_reads)
    try:
        totals, earnings = member_financial_summary(member)
    finally:
        event.remove(session, "do_orm_execute", count_reads)
    assert len(reads) == 1
    assert totals["lifetime_deposits_cents"] == 12345
    assert earnings["verified_deposit_cents"] == 0
    assert earnings["total_credited_earnings_cents"] == 317
    assert earnings["ambiguous_earning_cents"] == 91


def test_historical_link_cannot_reclassify_bonus_or_debit(app):
    from app.services.financial_display import is_settled_return_credit

    member = make_user(email="linked@example.com")
    bonus = credit(wallet=member.wallet, amount_cents=501, kind="return",
                   description="Bonus", details={"credit_type": "deposit_bonus"})
    legacy = credit(wallet=member.wallet, amount_cents=317, kind="return",
                    description="Historical return", details={})
    reversal = debit(wallet=member.wallet, amount_cents=99, kind="return",
                     description="Review debit", details={"credit_type": "daily_deposit_growth"})
    db.session.flush()
    linked = {bonus.id, legacy.id, reversal.id}
    assert is_settled_return_credit(legacy, linked)
    assert not is_settled_return_credit(legacy, set())
    assert not is_settled_return_credit(bonus, linked)
    assert not is_settled_return_credit(reversal, linked)


def test_wallet_reconciles_two_investments_without_double_deducting(app, client, monkeypatch):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: now.date())
    user = make_user(email="wallet-financial-display@example.com")
    deposits = [fund_wallet(user, 100_000), fund_wallet(user, 100_000)]
    investments = [db.session.get(Investment, deposit.investment_id) for deposit in deposits]
    for deposit in deposits:
        deposit.settled_at = now - timedelta(days=2)

    settled_return = credit(
        wallet=user.wallet, amount_cents=1_000, kind="return",
        description="Synthetic settled return", settled_at=now, investment_id=investments[0].id,
        details={"credit_type": "daily_deposit_growth"},
    )
    credit(wallet=user.wallet, amount_cents=2_000, kind="referral",
           description="Synthetic level income", details={"level": 1})
    debit(wallet=user.wallet, amount_cents=500, kind="withdrawal",
          description="Synthetic completed gross withdrawal",
          details={"withdrawal_bucket": "scheduled", "service_fee_cents": 10,
                   "requested_net_cents": 490, "requested_gross_cents": 500})
    reserve_pending_withdrawal(wallet=user.wallet, amount_cents=1_000,
        description="Synthetic pending withdrawal", details={"withdrawal_bucket": "scheduled"})
    db.session.add_all([
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investments[0].id, period_index=1,
            period_started_at=now - timedelta(days=3), period_ended_at=now - timedelta(days=2),
            amount_cents=1_000, calculation_version="base-calendar-v1",
            historical_transaction_id=settled_return.id,
        ),
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investments[0].id, period_index=2,
            period_started_at=now - timedelta(days=2), period_ended_at=now - timedelta(days=1),
            amount_cents=200, calculation_version="base-calendar-v1",
        ),
        InvestmentReturnAccrual(
            tenant_id=user.tenant_id, investment_id=investments[1].id, period_index=1,
            period_started_at=now - timedelta(days=2), period_ended_at=now - timedelta(days=1),
            amount_cents=200, calculation_version="base-calendar-v1",
        ),
    ])
    db.session.commit()
    assert login(client, user.email).status_code == 302

    response = client.get("/wallet")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "$100.00" in body  # two verified spot bonus credits
    assert "$20.00" in body  # one level income credit
    assert "$10.00" in body  # one settled return, represented by one linked accrual
    assert "$4.00" in body  # unsettled accruals across both investments
    assert "$130.00" in body  # credited earnings counted once
    assert "$5.00" in body  # completed gross withdrawal, including its fee
    assert "$10.00" in body  # reservation shown, not subtracted again in the view
    assert "$115.00" in body  # actual wallet cash after ledger mutations
    assert "$115.00" in body  # max eligible gross across types on the 10th
    assert "<span>Maximum eligible gross</span><strong>$115.00" in body
    assert "<span>Withdrawal eligible now (gross)</span><strong>$115.00" in body
    assert "$2.30" in body  # 2% of maximum requestable gross
    assert "$112.70" in body  # maximum net payout
    assert "Withdrawal eligible now" in body
    assert "Requests open today" in body
    assert "Level Income · Level 1" in body
    assert "Settled Investment Return" in body
    assert "Accumulated unsettled daily returns" in body


def test_wallet_separates_scheduled_eligibility_from_closed_window_requestability(app, client, monkeypatch):
    now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: now.date())
    user = make_user(email="wallet-window-display@example.com")
    deposit = fund_wallet(user, 100_000)
    deposit.settled_at = now - timedelta(days=2)
    credit(wallet=user.wallet, amount_cents=2_000, kind="return",
           description="Synthetic settled return", details={"credit_type": "daily_deposit_growth"})
    credit(wallet=user.wallet, amount_cents=2_000, kind="referral",
           description="Synthetic referral", details={"level": 1})
    db.session.commit()
    assert login(client, user.email).status_code == 302

    response = client.get("/wallet")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Eligible scheduled earnings" in body
    assert "Requests closed today (UTC)" in body
    assert "Jan 25, 2027" in body
    assert "$50.00" in body  # spot remains requestable outside scheduled dates
    assert "$1.00" in body  # fee estimated on the $50 requestable spot gross
    assert "$49.00" in body


def test_wallet_flags_unclassified_historical_earning_without_rewriting_it(app, client):
    user = make_user(email="wallet-ambiguous-display@example.com")
    tx = credit(wallet=user.wallet, amount_cents=777, kind="return",
                description="Unclassified historical credit", details={"credit_type": "legacy_unknown"})
    db.session.commit()
    original_details = dict(tx.details)
    assert login(client, user.email).status_code == 302

    response = client.get("/wallet")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "$7.77 in completed credits has ambiguous earning attribution" in body
    assert "Unclassified Historical Return · Review" in body
    assert tx.details == original_details
    portfolio_body = client.get("/portfolio").get_data(as_text=True)
    dashboard_body = client.get("/dashboard").get_data(as_text=True)
    for page_body in (portfolio_body, dashboard_body):
        assert "$7.77 in completed historical credits needs attribution review" in page_body


def test_wallet_does_not_show_a_payout_requestable_without_approved_address(app, client, monkeypatch):
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: now.date())
    user = make_user(email="wallet-no-address-display@example.com", with_withdrawal_address=False)
    deposit = fund_wallet(user, 100_000)
    deposit.settled_at = now - timedelta(days=2)
    db.session.commit()
    assert login(client, user.email).status_code == 302

    response = client.get("/wallet")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Eligible Spot Bonus" in body
    assert "Withdrawal eligible now (gross)" in body
    assert "An active approved withdrawal address is required" in body
    assert "$0.00" in body  # No payout request is actionable without a destination.
