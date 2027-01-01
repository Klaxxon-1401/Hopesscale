"""Read-only spot reporting against isolated synthetic ledger entries."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Transaction
from app.services.financial_display import credited_earnings_summary, spot_bonus_summary
from app.services.ledger import credit, debit
from app.services.wallet import eligible_earnings_summary
from tests.conftest import fund_wallet, login, make_user


NOW = datetime(2027, 1, 11, 12, tzinfo=timezone.utc)


def deposit(user, **kwargs):
    return credit(wallet=user.wallet, kind="deposit", amount_cents=100_000,
                  description="Synthetic deposit", settled_at=NOW - timedelta(days=1),
                  details={"verification_status": "operator_reviewed"}, **kwargs)


def bonus(user, source, amount=5000, **kwargs):
    return credit(wallet=user.wallet, kind="return", amount_cents=amount,
                  description="Synthetic bonus", settled_at=NOW,
                  details={"credit_type": "deposit_bonus", "deposit_id": str(source.id)}, **kwargs)


@pytest.mark.parametrize("offset,vested,waiting", [
    (-1, 0, 5000), (0, 5000, 0), (1, 5000, 0),
])
def test_exact_utc_boundary_and_demo_gate(app, monkeypatch, offset, vested, waiting):
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: NOW)
    member = make_user(email="boundary@example.com")
    source = fund_wallet(member, 100_000)
    db.session.expire_all()  # SQLite reloads the settlement time as naive UTC.
    now = NOW + timedelta(days=1, microseconds=offset)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: now)
    summary = credited_earnings_summary(member)
    assert summary["spot_bonus_cents"] == 5000
    assert summary["spot"]["vested_cents"] == vested
    assert summary["spot"]["waiting_cents"] == waiting
    assert summary["spot"]["review_cents"] == 0
    assert member.wallet.available_balance_cents == 5000
    assert source.settled_at is not None
    monkeypatch.setattr("app.services.financial_display.demo_mode_enabled", lambda: False)
    assert credited_earnings_summary(member)["spot"]["review_cents"] == 5000


@pytest.mark.parametrize("issue", [
    "missing_id", "unknown_id", "wrong_reference", "unverified", "pending_deposit",
    "missing_settlement", "future_settlement", "missing_credit_time", "deposit_debit",
    "wrong_member", "wrong_tenant", "both_wrong_tenant",
])
def test_invalid_sources_are_review_only(app, monkeypatch, issue):
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: NOW)
    member = make_user(email="recipient@example.com")
    other = make_user(email="other@example.com", referrer=member if issue == "wrong_member" else None)
    tenant = other.tenant_id if issue in ("wrong_tenant", "both_wrong_tenant") else member.tenant_id
    source = deposit(other if issue == "wrong_member" else member, tenant_id=tenant)
    tx = bonus(member, source, tenant_id=tenant if issue == "both_wrong_tenant" else member.tenant_id)
    if issue == "missing_id":
        tx.details = {"credit_type": "deposit_bonus"}
    elif issue == "unknown_id":
        tx.details = {**tx.details, "deposit_id": "missing"}
    elif issue == "wrong_reference":
        tx.details = {**tx.details, "deposit_reference": "different"}
    elif issue == "unverified":
        source.details = {}
    elif issue == "pending_deposit":
        source.status = "pending"
    elif issue == "missing_settlement":
        source.settled_at = None
    elif issue == "future_settlement":
        source.settled_at = NOW + timedelta(seconds=1)
    elif issue == "missing_credit_time":
        tx.settled_at = None
    elif issue == "deposit_debit":
        source.direction = "debit"
    db.session.commit()
    original = (member.wallet.available_balance_cents, tx.amount_cents, dict(tx.details))
    report = spot_bonus_summary([source, tx, tx])
    assert report["statuses"] == {tx.id: "review"}
    assert report["review_cents"] == 5000
    assert report["verified_cents"] == report["waiting_cents"] == report["vested_cents"] == 0
    if issue != "both_wrong_tenant":
        assert credited_earnings_summary(member)["spot"]["review_cents"] == 5000
    assert original == (member.wallet.available_balance_cents, tx.amount_cents, tx.details)
    assert not db.session.dirty


def test_mixed_member_and_admin_reporting(app, client, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: NOW)
    member = make_user(email="mixed@example.com")
    other = make_user(email="other@example.com", referrer=member)
    admin = make_user(email="admin@example.com")
    admin.role = "admin"
    bonus(member, deposit(member))
    recent = deposit(member)
    recent.settled_at = NOW - timedelta(hours=23)
    bonus(member, recent, 2500)
    bonus(member, deposit(other), 777)
    db.session.commit()
    original = member.wallet.available_balance_cents
    assert eligible_earnings_summary(member)["spot_locked_cents"] == 3277
    assert credited_earnings_summary(member)["spot_bonus_cents"] == 7500
    login(client, member.email)
    for path in ("/dashboard", "/portfolio", "/wallet"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "Verified vested spot credits</span><strong>$50.00" in body
        assert "Verified spot credits within 24 hours</span><strong>$25.00" in body
        assert "Historical spot credits requiring review</span><strong>$7.77" in body
        assert "Spot requestable now</span><strong>$50.00" in body
        assert "$32.77" not in body
    assert "Historical spot bonus · Review required" in body
    admin_client = app.test_client()
    login(admin_client, admin.email)
    body = admin_client.get("/admin/finance").get_data(as_text=True)
    card = body.split("Spot Bonus credited")[1].split("</article>")[0]
    assert 'class="stat-value">$75.00' in card
    assert "Verified vested credits $50.00" in card and "Within 24 hours $25.00" in card
    assert "Historical spot credits requiring review $7.77" in card
    assert member.wallet.available_balance_cents == original


def test_reporting_excludes_debits_and_pending_credits(app, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: NOW)
    member = make_user(email="debits@example.com")
    source = deposit(member)
    pending = bonus(member, source)
    pending.status = "pending"
    for kind, details in (
        ("return", {"credit_type": "deposit_bonus", "deposit_id": str(source.id)}),
        ("return", {"credit_type": "daily_deposit_growth"}),
        ("referral", {"level": 1}),
    ):
        debit(wallet=member.wallet, kind=kind, amount_cents=100, details=details,
              description="Synthetic historical debit")
    db.session.commit()
    summary = credited_earnings_summary(member)
    assert summary["total_credited_earnings_cents"] == 0
    assert summary["spot"]["statuses"] == {}
    assert spot_bonus_summary(db.session.scalars(select(Transaction)).all())["statuses"] == {}
    assert member.wallet.available_balance_cents == 104_700
