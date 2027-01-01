"""Referral reporting must neither re-credit nor reinterpret disputed evidence."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import (
    DepositReferralCommission, ReferralAward, ReferralCommission, ReferralLevelSet,
)
from app.services.financial_display import credited_earnings_summary, referral_commission_history
from app.services.ledger import credit
from app.services.referral_display import classify_referrals
from app.services.wallet import eligible_earnings_summary
from tests.conftest import fund_wallet, login, make_user


def commission(user, details, cents=2500):
    return credit(wallet=user.wallet, kind="referral", amount_cents=cents,
                  description="Historical commission", details=details)


def test_missing_and_malformed_ledger_levels(app):
    member = make_user(email="levels@example.com")
    invalid = [commission(member, {"level": value}) for value in
               (True, False, 1.5, 2.0, "1.5", " 2", "01", 0, 6, None, [], {})]
    invalid.append(commission(member, {}))
    valid = commission(member, {"level": 4})
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["level_income_cents"] == 2500
    assert summary["unclassified_referral_cents"] == 2500 * len(invalid)
    assert all(summary["referrals"][tx.id]["ambiguous"] for tx in invalid)
    assert summary["referrals"][valid.id]["rate_bps"] is None
    assert len(referral_commission_history(member, [valid, valid])) == 1


def test_legacy_investment_recovery_does_not_change_withdrawals(app, client, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    source = make_user(email="legacy-source@example.com")
    member = make_user(email="legacy-recipient@example.com", referrer=source)
    deposit = fund_wallet(source, 100_000)
    tx = commission(member, {})
    db.session.add(ReferralCommission(
        tenant_id=source.tenant_id, source_user_id=source.id, beneficiary_id=member.id,
        investment_id=deposit.investment_id, transaction_id=tx.id, level=2,
        rate_bps=250, amount_cents=2500,
    ))
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["level_income_by_level"][2] == summary["recovered_referral_cents"] == 2500
    assert summary["referrals"][tx.id]["source_label"] == "Legacy investment basis"
    assert eligible_earnings_summary(member)["scheduled_requestable_cents"] == 0
    login(client, member.email)
    for path in ("/referrals", "/dashboard", "/portfolio", "/wallet"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "Historically attributed income" in body and "$25.00" in body
        assert "Combined scheduled requestable now" in body
        if path == "/referrals":
            assert "Level 2 · Historical" in body and "2.50%" in body
            assert "Legacy investment basis" in body
    assert tx.details == {} and member.wallet.available_balance_cents == 2500


@pytest.mark.parametrize("conflict", [
    "level", "rate", "source", "amount", "basis", "wrong_owner", "wrong_set",
    "missing_tenant", "bad_rate", "source_user", "investment", "bad_level", "wrong_payout",
])
def test_disputed_cross_workspace_evidence_is_not_disclosed(app, conflict):
    member = make_user(email="recipient@example.com")
    source = make_user(email="source@example.com")
    other = make_user(email="other@example.com")
    deposit = fund_wallet(source, 100_000)
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == (source.id if conflict == "wrong_set" else member.id)))
    details = {
        "source_deposit_id": str(uuid4() if conflict == "source" else deposit.id),
        "deposit_amount_cents": 99999 if conflict == "basis" else 100000,
        "source_user_id": str(other.id if conflict == "source_user" else source.id),
        "level": 1.2 if conflict == "bad_level" else 1,
        "rate_bps": True if conflict == "bad_rate" else 250,
    }
    if conflict == "investment":
        details["investment_id"] = str(uuid4())
    tx = commission(member, details, 2501 if conflict == "wrong_payout" else 2500)
    common = dict(tenant_id=source.tenant_id, deposit_id=deposit.id, transaction_id=tx.id,
                  beneficiary_id=member.id, beneficiary_tenant_id=member.tenant_id)
    db.session.add(ReferralAward(**common, level_set_id=entry.id, level_set_tenant_id=entry.tenant_id,
                                 level=1, rate_bps=250, amount_cents=tx.amount_cents))
    if conflict == "wrong_owner":
        common.update(beneficiary_id=other.id, beneficiary_tenant_id=None)
    if conflict == "missing_tenant":
        common["beneficiary_tenant_id"] = None
    db.session.add(DepositReferralCommission(
        **common, source_user_id=source.id, level=2 if conflict == "level" else 1,
        rate_bps=300 if conflict == "rate" else 250,
        amount_cents=1 if conflict == "amount" else tx.amount_cents,
    ))
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["level_income_cents"] == 0
    assert summary["unclassified_referral_cents"] == tx.amount_cents
    assert summary["referral_sets"] == {}
    row = summary["referrals"][tx.id]
    assert row["ambiguous"] and row["amount_cents"] == tx.amount_cents
    assert row["level"] is row["rate_bps"] is row["source_amount_cents"] is None
    assert classify_referrals([tx], user=other) == {}
    assert classify_referrals([tx])[tx.id]["ambiguous"]


def test_real_award_and_commission_count_once_and_admin_matches(app, client):
    member = make_user(email="owner@example.com")
    source = make_user(email="downline@example.com", referrer=member)
    fund_wallet(source, 100_000)
    admin = make_user(email="admin@example.com")
    admin.role = "admin"
    disputed = commission(member, {"level": 1, "source_deposit_id": str(uuid4())}, 777)
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["level_income_cents"] == 3000
    assert summary["unclassified_referral_cents"] == 777
    assert list(summary["referral_sets"].values()) == [{1: 3000}]
    assert eligible_earnings_summary(member)["referral_commission_cents"] == 3777
    login(client, member.email)
    page = client.get("/referrals").get_data(as_text=True)
    assert "Unclassified referral credits" in page and "$37.77" in page
    history = page.split('id="commission-history-title"')[1].split("</section>")[0]
    assert history.count("$30.00") == history.count("$7.77") == 1
    assert "Manual review" in history
    assert disputed.amount_cents == 777
    admin_client = app.test_client()
    login(admin_client, admin.email)
    finance = admin_client.get("/admin/finance").get_data(as_text=True)
    assert "$30.00" in finance.split("Level Income credited")[1].split("</article>")[0]
    assert "$7.77" in finance.split("Unclassified referral credits")[1].split("</article>")[0]


def test_deposit_only_attribution_and_unverified_source(app):
    member = make_user(email="historical@example.com")
    source = make_user(email="source@example.com")
    verified = fund_wallet(source, 100_000)
    unverified = credit(wallet=source.wallet, kind="deposit", amount_cents=100_000,
                        description="No verification evidence")
    for deposit in (verified, unverified):
        tx = commission(member, {})
        db.session.add(DepositReferralCommission(
            tenant_id=source.tenant_id, source_user_id=source.id, deposit_id=deposit.id,
            beneficiary_id=member.id, beneficiary_tenant_id=member.tenant_id,
            transaction_id=tx.id, amount_cents=2500, level=3, rate_bps=250,
        ))
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["recovered_referral_cents"] == summary["level_income_by_level"][3] == 2500
    assert summary["unclassified_referral_cents"] == 2500
    assert summary["referrals"][tx.id]["source_amount_cents"] is None
