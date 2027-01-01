"""Referral and admin financial display reconciliation tests."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.extensions import db
from app.models import (
    AdminFeeCredit,
    AdminFeeWallet,
    DepositReferralCommission,
    Investment,
    InvestmentReturnAccrual,
    ReferralAward,
    ReferralLevelSet,
)
from app.services.ledger import credit, debit, reserve_pending_withdrawal
from app.services.financial_display import credited_earnings_summary
from tests.conftest import fund_wallet, login, make_user


def test_referral_page_uses_unique_ledger_credit_and_separates_current_historical_rates(app, client):
    source = make_user(email="commission-source@example.com", workspace_name="Source Workspace")
    beneficiary = make_user(email="commission-beneficiary@example.com", workspace_name="Beneficiary Workspace")
    deposit = fund_wallet(source, 100_000)
    beneficiary_set = db.session.scalar(
        select(ReferralLevelSet).where(ReferralLevelSet.owner_id == beneficiary.id)
    )
    commission = credit(
        wallet=beneficiary.wallet,
        amount_cents=2_500,
        kind="referral",
        description="Synthetic cross-workspace historical commission",
        details={
            "level": 1,
            "rate_bps": 250,
            "source_user_id": str(source.id),
            "source_deposit_id": str(deposit.id),
            "level_set_id": str(beneficiary_set.id),
            "deposit_amount_cents": 100_000,
        },
    )
    credit(
        wallet=beneficiary.wallet,
        amount_cents=100,
        kind="referral",
        description="Synthetic unclassified historical commission",
        details={},
    )
    db.session.add(DepositReferralCommission(
        tenant_id=source.tenant_id,
        beneficiary_id=beneficiary.id,
        beneficiary_tenant_id=beneficiary.tenant_id,
        source_user_id=source.id,
        deposit_id=deposit.id,
        transaction_id=commission.id,
        level=1,
        rate_bps=250,
        amount_cents=2_500,
    ))
    db.session.add(ReferralAward(
        tenant_id=source.tenant_id,
        deposit_id=deposit.id,
        beneficiary_id=beneficiary.id,
        beneficiary_tenant_id=beneficiary.tenant_id,
        level_set_id=beneficiary_set.id,
        level_set_tenant_id=beneficiary.tenant_id,
        transaction_id=commission.id,
        level=1,
        rate_bps=250,
        amount_cents=2_500,
    ))
    db.session.commit()

    summary = credited_earnings_summary(beneficiary)
    assert summary["level_income_cents"] == 2500
    assert summary["referral_sets"] == {beneficiary_set.id: {1: 2500}}
    assert summary["unclassified_referral_cents"] == 100
    assert login(client, beneficiary.email).status_code == 302
    response = client.get("/referrals")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Total Level Income" in body
    assert "$25.00" in body
    assert "Current policy rates" in body
    assert "3.00%" in body  # current policy is distinct from the historical credit
    assert "2.50%" in body  # rate recorded on the credited transaction/award
    assert "$1,000.00" in body  # source deposit amount
    assert "Manual review" in body  # ambiguous historical credit is not guessed
    commission_section = body.split('id="commission-history-title"', 1)[1].split("</section>", 1)[0]
    assert commission_section.count("$25.00") == 1  # one ledger row despite duplicate metadata records


def test_admin_finance_totals_include_matured_unpaid_returns_without_double_counting(app, client):
    admin = make_user(email="finance-display-admin@example.com")
    admin.role = "admin"
    admin.wallet.available_balance_cents = 999_999
    member = make_user(email="finance-display-member@example.com")
    first_deposit = fund_wallet(member, 100_000)
    matured_deposit = fund_wallet(member, 100_000)
    first = db.session.get(Investment, first_deposit.investment_id)
    matured = db.session.get(Investment, matured_deposit.investment_id)
    matured.status = "matured"
    settled = credit(wallet=member.wallet, amount_cents=2_000, kind="return",
        description="Synthetic settled daily return", settled_at=datetime(2027, 1, 10, tzinfo=timezone.utc), investment_id=first.id,
        details={"credit_type": "daily_deposit_growth"})
    credit(wallet=member.wallet, amount_cents=3_000, kind="referral",
           description="Synthetic level income", details={"level": 1})
    completed = debit(wallet=member.wallet, amount_cents=1_000, kind="withdrawal",
        description="Synthetic completed gross withdrawal",
        details={"withdrawal_bucket": "scheduled", "service_fee_cents": 20,
                 "requested_net_cents": 980, "requested_gross_cents": 1_000})
    db.session.flush()
    reserve_pending_withdrawal(wallet=member.wallet, amount_cents=500,
        description="Synthetic pending reservation", details={"withdrawal_bucket": "scheduled"})
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    db.session.add_all([
        InvestmentReturnAccrual(
            tenant_id=member.tenant_id, investment_id=first.id, period_index=1,
            period_started_at=now - timedelta(days=2), period_ended_at=now - timedelta(days=1),
            amount_cents=2_000, calculation_version="base-calendar-v1",
            historical_transaction_id=settled.id,
        ),
        InvestmentReturnAccrual(
            tenant_id=member.tenant_id, investment_id=first.id, period_index=2,
            period_started_at=now - timedelta(days=1), period_ended_at=now,
            amount_cents=500, calculation_version="base-calendar-v1",
        ),
        InvestmentReturnAccrual(
            tenant_id=member.tenant_id, investment_id=matured.id, period_index=1,
            period_started_at=now - timedelta(days=3), period_ended_at=now - timedelta(days=2),
            amount_cents=1_000, calculation_version="base-calendar-v1",
        ),
    ])
    fee_wallet = AdminFeeWallet(tenant_id=member.tenant_id, balance_cents=20)
    db.session.add(fee_wallet)
    db.session.flush()
    db.session.add(AdminFeeCredit(tenant_id=member.tenant_id, withdrawal_id=completed.id, amount_cents=20))
    db.session.commit()
    assert login(client, admin.email).status_code == 302

    response = client.get("/admin/finance")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Total verified deposits" in body and "$2,000.00" in body
    assert "Active investment principal" in body and "$1,000.00" in body
    assert "Recorded daily investment returns" in body and "$35.00" in body
    assert "Accumulated unsettled investment returns" in body and "$15.00" in body
    assert "Settled investment returns" in body and "$20.00" in body
    assert "Spot Bonus credited" in body and "$100.00" in body
    assert "Level Income credited" in body and "$30.00" in body
    assert "Completed gross withdrawals" in body and "$10.00" in body
    assert "Pending withdrawal reservations" in body and "$5.00" in body
    member_wallet_total = f"${member.wallet.available_balance_cents / 100:,.2f}"
    assert "Member wallet balances" in body and member_wallet_total in body
    assert "$9,999.99" not in body  # administrator wallet is excluded
    assert "Admin withdrawal service fees" in body and "$0.20" in body


def test_finance_dashboard_remains_admin_only(app, client):
    member = make_user(email="finance-display-access@example.com")
    assert login(client, member.email).status_code == 302
    assert client.get("/admin/finance").status_code == 403
