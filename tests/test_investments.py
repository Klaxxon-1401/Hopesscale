"""Investment returns and five-level referral commission tests."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from app.constants import REFERRAL_RATES_BPS
from app.extensions import db
from app.models import DepositReferralCommission, Transaction, User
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


def test_return_settlement_catches_up_and_never_double_pays(app, monkeypatch):
    monkeypatch.setattr("app.services.investments.utc_today", lambda: date(2026, 12, 1))
    user = make_user(email="returns@example.com")
    fund_wallet(user, 100_000)
    account, = get_user_investments(user)
    schedule = investment_schedule(account)
    through = schedule[2].due_on

    first = credit_due_returns(user_id=user.id, as_of=through)
    assert first.credited_count == 3
    assert first.credited_cents == 18_571
    assert wallet_totals(user)["available_cents"] == 5_000 + first.credited_cents
    assert credit_due_returns(user_id=user.id, as_of=through).credited_count == 0

    transaction = demo_simulate_next_return(user=user, investment_id=account.id)
    assert transaction.details["month_number"] == 2
    assert transaction.details["installment_number"] == 2
    assert account.installments_credited == 4
    assert credit_due_returns(user_id=user.id, as_of=schedule[3].due_on).credited_count == 0


def test_investment_matures_after_full_term(app):
    user = make_user(email="mature@example.com")
    fund_wallet(user, 100_000)
    account, = get_user_investments(user)

    result = credit_due_returns(user_id=user.id, as_of=account.matures_on)

    assert account.months_credited == account.term_months
    assert account.installments_credited == 30
    assert account.status == "matured"
    assert result.credited_count == 30
    assert result.investments_matured == 1

    with pytest.raises(ServiceError):
        demo_simulate_next_return(user=user, investment_id=account.id)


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

