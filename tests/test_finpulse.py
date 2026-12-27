from calendar import monthrange
from datetime import date, datetime, timedelta, timezone

import pytest

from app.cli import ensure_tier_columns
from app.extensions import db
from app.models import Investment
from app.services.errors import ServiceError
from app.services.investments import (
    credit_due_returns,
    daily_return_amount_cents,
    investment_schedule,
)
from app.services.wallet import admin_confirm_deposit, request_deposit
from tests.conftest import make_user

UTC = timezone.utc


def test_verified_deposit_pays_bonus_and_all_five_levels_but_no_immediate_daily_return(app, monkeypatch):
    approval_at = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    chain = []
    for index in range(6):
        chain.append(make_user(email=f"member{index}@example.com",
                               referrer=chain[-1] if chain else None))
    depositor = chain[-1]

    def request(cents):
        return request_deposit(
            user=depositor,
            amount_cents=cents,
            network="bsc",
            transaction_id="0x" + "12" * 32,
            source_address="0x" + "11" * 20,
        )

    with pytest.raises(ServiceError, match="minimum"):
        request(49_999)

    deposit = request(50_000)
    admin_confirm_deposit(
        transaction_id=deposit.id,
        admin_email="admin@example.com",
        external_tx_id="0x" + "12" * 32,
    )
    assert [user.wallet.available_balance_cents for user in chain] == [125, 125, 250, 500, 1500, 2500]

    position = db.session.get(Investment, deposit.investment_id)
    assert position.principal_cents == 50_000
    assert position.monthly_return_cents == 6_191
    assert position.daily_credits_credited == 0
    assert position.next_credit_on == date(2027, 1, 16)
    assert depositor.wallet.available_balance_cents == 2_500
    before_24h = approval_at + timedelta(hours=23, minutes=59, seconds=59)
    assert credit_due_returns(user_id=depositor.id, as_of=before_24h).credited_count == 0
    first_due = approval_at + timedelta(hours=24)
    first = credit_due_returns(user_id=depositor.id, as_of=first_due)
    assert first.credited_count == 0
    expected_first = daily_return_amount_cents(6_191, approval_at.date())
    assert first.credited_cents == 0
    assert depositor.wallet.available_balance_cents == 2_500
    settled = credit_due_returns(user_id=depositor.id, as_of=datetime(2027, 1, 25, 12, tzinfo=UTC))
    assert settled.credited_count == 1
    assert settled.credited_cents > expected_first
    assert depositor.wallet.available_balance_cents == 2_500 + settled.credited_cents


def test_calendar_month_daily_returns_sum_to_exact_monthly_amount(app):
    monthly = 6_191
    for year, month in ((2027, 1), (2027, 2), (2028, 2), (2027, 4)):
        days = monthrange(year, month)[1]
        total = sum(
            daily_return_amount_cents(monthly, date(year, month, day))
            for day in range(1, days + 1)
        )
        assert total == monthly


def test_upgrade_preserves_existing_tier_columns(app):
    user = make_user(email="existing@example.com")
    user.tier_code = "tier2"
    account = Investment(
        user_id=user.id,
        tenant_id=user.tenant_id,
        plan_code="tier2",
        plan_name="Tier 2",
        principal_cents=50_000,
        term_months=20,
        monthly_rate_bps=952,
        monthly_return_base_cents=None,
        start_on=date(2026, 12, 11),
        next_credit_on=date(2026, 12, 20),
        matures_on=date(2028, 8, 10),
    )
    db.session.add(account)
    db.session.commit()
    ensure_tier_columns()
    ensure_tier_columns()
    db.session.expire_all()
    assert user.tier_code == "finpulse"
    assert account.monthly_return_base_cents is None
    assert account.principal_cents == 50_000


def test_larger_deposit_scales_bonus_and_daily_return(app, monkeypatch):
    approval_at = datetime(2027, 2, 10, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    user = make_user(email="member750@example.com")
    deposit = request_deposit(
        user=user,
        amount_cents=75_000,
        network="bsc",
        transaction_id="0x" + "34" * 32,
        source_address="0x" + "11" * 20,
    )
    admin_confirm_deposit(
        transaction_id=deposit.id,
        admin_email="admin@example.com",
        external_tx_id="0x" + "34" * 32,
    )
    account = db.session.get(Investment, deposit.investment_id)
    assert account.principal_cents == 75_000
    assert account.monthly_rate_bps == 1_238
    assert account.monthly_return_cents == 9_286
    assert account.daily_credits_credited == 0
    assert user.wallet.available_balance_cents == 3_750

    schedule = investment_schedule(account)
    assert schedule[0].due_on == date(2027, 2, 11)
    assert schedule[0].amount_cents == daily_return_amount_cents(9_286, date(2027, 2, 10))
    assert schedule[1].amount_cents == daily_return_amount_cents(9_286, date(2027, 2, 11))
    assert credit_due_returns(user_id=user.id, as_of=approval_at + timedelta(hours=23)).credited_count == 0
    assert credit_due_returns(user_id=user.id, as_of=approval_at + timedelta(hours=24)).credited_count == 0
    assert user.wallet.available_balance_cents == 3_750
    assert credit_due_returns(user_id=user.id, as_of=datetime(2027, 2, 25, 12, tzinfo=UTC)).credited_count == 1
