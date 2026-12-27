"""Investment returns and five-level referral commission tests."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from .conftest import fund_wallet, login, make_user
from app.constants import REFERRAL_RATES_BPS
from app.extensions import db
from app.models import DepositReferralCommission, Investment, Transaction, User
from app.services.errors import ServiceError
from app.services.investments import (
    credit_due_returns,
    demo_simulate_next_return,
    get_user_investments,
    investment_schedule,
    portfolio_summary,
)
from app.services.referrals import (
    get_referral_overview,
    pay_commissions_for_deposit,
    upline_chain,
)
from app.services.wallet import wallet_totals

from .conftest import fund_wallet, make_user


def _chain(depth: int) -> list[User]:
    """Create a referral chain from a root down to ``depth`` users."""
    users = [
        make_user(
            email="root@example.com",
            full_name="Root Person",
            workspace_name="Chain House",
        )
    ]
    for index in range(1, depth + 1):
        users.append(
            make_user(
                email=f"member{index}@example.com",
                full_name=f"Member {index}",
                referrer=users[-1],
            )
        )
    return users


def test_verified_deposit_funds_account_and_snapshots_terms(app):
    user = make_user(email="invest@example.com")
    deposit = fund_wallet(user, 100_000)
    account, = get_user_investments(user)

    assert account.source_deposit_id == deposit.id
    assert account.principal_cents == 100_000
    assert account.term_months == 15
    assert account.installments_credited == 0
    assert account.next_credit_on == investment_schedule(account)[0].due_on
    assert account.monthly_return_cents == 12_381
    assert wallet_totals(user)["available_cents"] == 5_000

    funding = db.session.scalar(select(Transaction).where(
        Transaction.investment_id == account.id, Transaction.kind == "investment"
    ))
    assert funding.amount_cents == 100_000
    assert funding.direction == "debit"


def test_five_level_commission_distribution_and_cap(app):
    # root -> A -> B -> C -> D -> E -> investor
    users = _chain(6)
    root, a, b, c, d, e, investor = users
    deposit = fund_wallet(investor, 100_000)
    commissions = db.session.scalars(
        select(DepositReferralCommission)
        .where(DepositReferralCommission.deposit_id == deposit.id)
        .order_by(DepositReferralCommission.level)
    ).all()
    assert len(commissions) == 5
    assert [row.level for row in commissions] == [1, 2, 3, 4, 5]
    assert [row.rate_bps for row in commissions] == list(REFERRAL_RATES_BPS)
    assert [row.amount_cents for row in commissions] == [
        3_000,
        1_000,
        500,
        250,
        250,
    ]
    assert [row.beneficiary_id for row in commissions] == [
        e.id,
        d.id,
        c.id,
        b.id,
        a.id,
    ]

    chain = [beneficiary.id for _, beneficiary in upline_chain(investor)]
    assert chain == [e.id, d.id, c.id, b.id, a.id]
    assert root.id not in chain

    assert wallet_totals(e)["available_cents"] == 3_000
    assert wallet_totals(d)["available_cents"] == 1_000
    assert wallet_totals(c)["available_cents"] == 500
    assert wallet_totals(b)["available_cents"] == 250
    assert wallet_totals(a)["available_cents"] == 250
    assert wallet_totals(root)["available_cents"] == 0

    overview = get_referral_overview(a)
    assert overview.downline_count == 5
    assert overview.direct_count == 1
    assert overview.max_depth == 5
    assert overview.total_earned_cents == 250

    root_overview = get_referral_overview(root)
    assert root_overview.max_depth == 5
    assert root_overview.downline_count == 5


def test_commission_payout_is_idempotent(app):
    users = _chain(2)
    _, a, b = users
    deposit = fund_wallet(b, 100_000)
    count = select(func.count(DepositReferralCommission.id))
    assert db.session.scalar(count) == 2
    before = wallet_totals(a)["available_cents"]

    assert pay_commissions_for_deposit(b, deposit) == []
    assert wallet_totals(a)["available_cents"] == before
    assert db.session.scalar(count) == 2


def test_return_settlement_waits_24_hours_catches_up_and_never_double_pays(app, monkeypatch):
    approval_at = datetime(2027, 1, 30, 10, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    user = make_user(email="returns@example.com")
    fund_wallet(user, 100_000)
    account, = get_user_investments(user)
    schedule = investment_schedule(account, include_paid=True)
    assert schedule[0].due_on == date(2027, 1, 31)
    assert credit_due_returns(user_id=user.id, as_of=approval_at + timedelta(hours=23)).credited_count == 0
    assert account.accrued_periods == 0
    assert credit_due_returns(user_id=user.id, as_of=approval_at + timedelta(days=3)).credited_count == 0
    assert account.accrued_periods == 3
    assert wallet_totals(user)["available_cents"] == 5_000
    settlement = datetime(2027, 2, 10, 10, tzinfo=timezone.utc)
    result = credit_due_returns(user_id=user.id, as_of=settlement)
    assert result.credited_count == 1
    assert result.credited_cents == sum(item.amount_cents for item in schedule[:11])
    assert wallet_totals(user)["available_cents"] == 5_000 + result.credited_cents
    assert credit_due_returns(user_id=user.id, as_of=settlement).credited_count == 0


def test_investment_matures_after_full_term(app, monkeypatch):
    approval_at = datetime(2027, 1, 1, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    user = make_user(email="mature@example.com")
    fund_wallet(user, 100_000)
    account, = get_user_investments(user)
    periods = investment_schedule(account, include_paid=True)
    term_end = approval_at + timedelta(days=len(periods))
    result = credit_due_returns(user_id=user.id, as_of=term_end)
    assert account.accrued_periods == len(periods)
    assert account.status == "matured"
    assert result.credited_count == 0
    assert result.investments_matured == 1
    result = credit_due_returns(user_id=user.id, as_of=datetime(2028, 4, 10, tzinfo=timezone.utc))
    assert result.credited_cents == sum(item.amount_cents for item in periods)
    assert credit_due_returns(user_id=user.id, as_of=datetime(2028, 4, 10, tzinfo=timezone.utc)).credited_count == 0


def test_portfolio_summary_isolated_by_user(app):
    first = make_user(email="first@example.com", workspace_name="First House")
    second = make_user(email="second@example.com", workspace_name="Second House")
    fund_wallet(first, 100_000)

    first_summary = portfolio_summary(first)
    second_summary = portfolio_summary(second)

    assert first_summary["active_principal_cents"] == 100_000
    assert first_summary["monthly_income_cents"] == 12_381
    assert second_summary["active_principal_cents"] == 0
    assert second_summary["investments"] == []



def test_completed_portfolio_shows_actual_daily_schedule_total(app, client, monkeypatch):
    approval_at = datetime(2027, 1, 15, 12, tzinfo=timezone.utc)
    settlement = datetime(2028, 4, 25, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    user = make_user(email="daily-total-display@example.com")
    deposit = fund_wallet(user, 100_000)
    account = db.session.get(Investment, deposit.investment_id)
    periods = investment_schedule(account, include_paid=True)
    expected = sum(item.amount_cents for item in periods)
    result = credit_due_returns(user_id=user.id, as_of=settlement)
    assert result.credited_cents == expected
    assert account.status == "matured"
    monkeypatch.setattr("app.services.investments.utcnow", lambda: settlement)
    login(client, user.email)
    response = client.get("/portfolio")
    assert response.status_code == 200
    assert f"${expected / 100:,.2f}".encode() in response.data
