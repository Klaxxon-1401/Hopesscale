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

    for cents in (99_999, 100_001):
        with pytest.raises(ServiceError, match="exactly"):
            request(cents)
    deposit = request(100_000)
    admin_confirm_deposit(transaction_id=deposit.id, admin_email="admin@example.com", external_tx_id="transfer123")
    assert [user.wallet.available_balance_cents for user in chain] == [
        250, 250, 500, 1000, 3000, 5000
    ]
    position = db.session.get(Investment, deposit.investment_id)
    schedule = investment_schedule(position)
    assert len(schedule) == 30
    assert schedule[0].due_on == date(2026, 12, 25)
    assert schedule[-1].due_on == position.matures_on == date(2028, 3, 10)
    assert {row.due_on.day for row in schedule} == {10, 25}
    assert [row.amount_cents for row in schedule[:2]] == [6190, 6191]
    settled = credit_due_returns(user_id=depositor.id, as_of=position.matures_on)
    assert settled.credited_cents == 15 * 12_381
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
