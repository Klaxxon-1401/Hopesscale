from datetime import date

import pytest

from app.cli import ensure_tier_columns
from app.extensions import db
from app.models import Investment
from app.services.errors import ServiceError
from app.services.investments import credit_due_returns, investment_schedule
from app.services.wallet import admin_confirm_deposit, request_deposit
from tests.conftest import make_user


def test_verified_deposit_pays_single_plan_and_all_five_levels(app, monkeypatch):
    monkeypatch.setattr("app.services.investments.utc_today", lambda: date(2026, 12, 11))
    chain = []
    for index in range(6):
        chain.append(make_user(email=f"member{index}@example.com",
                               referrer=chain[-1] if chain else None))
    depositor = chain[-1]

    def request(cents):
        return request_deposit(user=depositor, amount_cents=cents, network="bsc",
                               transaction_id="transfer123", source_address="0x" + "11" * 20)

    with pytest.raises(ServiceError, match="minimum"):
        request(49_999)

    deposit = request(50_000)
    admin_confirm_deposit(transaction_id=deposit.id, admin_email="admin@example.com", external_tx_id="transfer123")
    assert [user.wallet.available_balance_cents for user in chain] == [
    125, 125, 250, 500, 1500, 2500
    ]
    position = db.session.get(Investment, deposit.investment_id)
    schedule = investment_schedule(position)
    assert len(schedule) == 30
    assert schedule[0].due_on == date(2026, 12, 25)
    assert schedule[-1].due_on == position.matures_on == date(2028, 3, 10)
    assert {row.due_on.day for row in schedule} == {10, 25}
    assert [row.amount_cents for row in schedule[:2]] == [3095, 3096]
    settled = credit_due_returns(user_id=depositor.id, as_of=position.matures_on)
    assert settled.credited_cents == 15 * 6_191
    assert settled.credited_count == 30
    assert credit_due_returns(user_id=depositor.id, as_of=position.matures_on).credited_count == 0


def test_upgrade_preserves_funded_account_schedule(app):
    user = make_user(email="existing@example.com")
    user.tier_code = "tier2"
    account = Investment(user_id=user.id, tenant_id=user.tenant_id, plan_code="tier2",
                         plan_name="Tier 2", principal_cents=50_000, term_months=20,
                         monthly_rate_bps=952, monthly_return_base_cents=9524,
                         start_on=date(2026, 12, 11), next_credit_on=date(2026, 12, 20),
                         matures_on=date(2028, 8, 10))
    db.session.add(account)
    db.session.commit()
    ensure_tier_columns()
    ensure_tier_columns()
    db.session.expire_all()
    assert user.tier_code == "finpulse"
    schedule = investment_schedule(account)
    assert len(schedule) == 40
    assert schedule[0].due_on == date(2026, 12, 20)
    assert schedule[0].amount_cents == 2381

def test_larger_deposit_scales_bonus_and_monthly_return(app, monkeypatch):
    monkeypatch.setattr(
        "app.services.investments.utc_today",
        lambda: date(2026, 12, 11),
    )

    user = make_user(email="member750@example.com")

    deposit = request_deposit(
        user=user,
        amount_cents=75_000,
        network="bsc",
        transaction_id="transfer750",
        source_address="0x" + "11" * 20,
    )

    admin_confirm_deposit(
        transaction_id=deposit.id,
        admin_email="admin@example.com",
        external_tx_id="transfer750",
    )

    account = db.session.get(Investment, deposit.investment_id)

    assert account.principal_cents == 75_000
    assert account.monthly_rate_bps == 1_238
    assert account.monthly_return_cents == 9_286

    schedule = investment_schedule(account)
    assert [item.amount_cents for item in schedule[:2]] == [4_643, 4_643]

    # $750 deposit plus the actual 5% bonus of $37.50.
    assert user.wallet.available_balance_cents == 3_750