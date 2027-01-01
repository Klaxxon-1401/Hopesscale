"""Synthetic member-to-admin withdrawal journeys using the SQLite fixture."""

from datetime import datetime, timedelta, timezone

import pytest
from flask import template_rendered
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import AdminFeeCredit, AdminFeeWallet, Transaction, Wallet
from app.services.investments import credit_due_returns
from app.services.wallet import eligible_earnings_summary
from tests.conftest import fund_wallet, login, make_user


@pytest.mark.parametrize("bucket", ["spot", "scheduled"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_member_to_admin_withdrawal(app, client, monkeypatch, bucket, decision):
    start = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: clock[0].date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: clock[0].date())
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: clock[0])
    monkeypatch.setattr("app.services.investments.utcnow", lambda: clock[0])

    member = make_user(email="withdraw-e2e@example.com")
    downline = make_user(email="referral-e2e@example.com", referrer=member)
    admin = make_user(email="admin-e2e@example.com")
    admin.role = "admin"
    db.session.commit()
    fund_wallet(member, 100_000)
    fund_wallet(downline, 100_000)
    member_id, tenant_id = member.id, member.tenant_id

    clock[0] = start + timedelta(hours=24, microseconds=-1)
    assert eligible_earnings_summary(member)["spot_available_cents"] == 0
    clock[0] += timedelta(microseconds=1)
    assert eligible_earnings_summary(member)["spot_available_cents"] == 5_000
    assert eligible_earnings_summary(member)["daily_return_earned_cents"] == 0
    clock[0] = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    assert credit_due_returns(user_id=member_id, as_of=clock[0]).credited_cents == 3_600
    if bucket == "spot":
        clock[0] += timedelta(days=1)  # Outside the scheduled withdrawal window.

    admin_client = app.test_client()
    assert login(client, member.email).status_code == 302
    assert login(admin_client, admin.email).status_code == 302

    def check(cash, reserved, spot, scheduled, fee, status=None):
        with Session(db.engine) as fresh:
            wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == member_id))
            fee_wallet = fresh.get(AdminFeeWallet, tenant_id)
            credits = fresh.scalars(select(AdminFeeCredit).where(AdminFeeCredit.tenant_id == tenant_id)).all()
            assert (wallet.available_balance_cents, wallet.pending_withdrawal_cents) == (cash, reserved)
            assert (fee_wallet.balance_cents if fee_wallet else 0) == fee
            assert len(credits) == (1 if fee else 0)
            assert sum(c.amount_cents for c in credits) == fee
            if status:
                assert fresh.get(Transaction, withdrawal_id).status == status
        figures = eligible_earnings_summary(member)
        assert (figures["spot_available_cents"], figures["scheduled_available_cents"]) == (spot, scheduled)
        contexts = []
        def capture(sender, template, context, **extra):
            contexts.append(context)
        with template_rendered.connected_to(capture, app):
            for path in ("/wallet", "/dashboard", "/portfolio"):
                assert client.get(path).status_code == 200
        assert len(contexts) == 3
        for context in contexts:
            assert context["totals"]["available_cents"] == cash
            assert context["totals"]["pending_cents"] == reserved
            assert context["eligible_earnings"]["spot_available_cents"] == spot
            assert context["eligible_earnings"]["scheduled_available_cents"] == scheduled

    check(11_600, 0, 5_000, 6_600, 0)
    gross = 1_000 if bucket == "spot" else 6_000
    prefix = "spot-" if bucket == "spot" else ""
    endpoint = "/wallet/withdraw/spot" if bucket == "spot" else "/wallet/withdraw"
    form = {prefix + "amount": f"{gross / 100:.2f}", prefix + "acknowledge": "y",
            prefix + "network": "tron", prefix + "destination_address": "T" + "z" * 33}
    response = client.post(endpoint, data=form)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    response = client.post("/wallet/withdraw/verify", data={
        "code": app.extensions["email_otp_test_outbox"][member.email],
    })
    assert response.status_code == 302
    withdrawal = db.session.scalar(select(Transaction).where(
        Transaction.user_id == member_id, Transaction.kind == "withdrawal"))
    withdrawal_id = withdrawal.id
    assert withdrawal.details["requested_net_cents"] == gross * 98 // 100
    assert withdrawal.details["service_fee_cents"] == gross * 2 // 100
    assert withdrawal.details["network"] == "bsc"
    assert withdrawal.details["destination_address"] == "0x" + member_id.hex + "0" * 8
    cash, spot, scheduled = (10_600, 4_000, 6_600) if bucket == "spot" else (5_600, 5_000, 600)
    check(cash, gross, spot, scheduled, 0, "pending")
    admin_endpoint = f"/admin/withdrawals/{withdrawal_id}/{decision}"
    data = {"external_transaction_id": "SYNTHETIC-PAYOUT"} if decision == "approve" else {}
    assert admin_client.post(admin_endpoint, data=data).status_code == 302
    assert admin_client.post(admin_endpoint, data=data).status_code == 302
    if decision == "approve":
        check(cash, 0, spot, scheduled, gross * 2 // 100, "completed")
        with Session(db.engine) as fresh:
            assert fresh.get(Transaction, withdrawal_id).details["sent_net_cents"] == gross * 98 // 100
    else:
        check(11_600, 0, 5_000, 6_600, 0, "rejected")
        with Session(db.engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(Transaction).where(
                Transaction.user_id == member_id, Transaction.kind == "withdrawal_refund",
                Transaction.amount_cents == gross)) == 1

    if bucket == "scheduled" and decision == "approve":
        # The $6 remainder carries forward and combines with the next settlement.
        clock[0] = datetime(2027, 1, 25, 12, tzinfo=timezone.utc)
        credit_due_returns(user_id=member_id, as_of=clock[0])
        check(11_588, 0, 5_000, 6_588, 120, "completed")
