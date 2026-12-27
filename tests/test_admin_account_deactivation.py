"""Account deactivation preserves the synthetic financial ledger."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import User
from app.services.investments import credit_due_returns
from app.services.wallet import admin_reject_withdrawal, request_withdrawal
from tests.conftest import fund_wallet, login, make_user


def financial_snapshot():
    # Compare all persisted columns, including relationship and settlement rows.
    with Session(db.engine) as session:
        return {
            table.name: sorted(
                (tuple(row) for row in session.execute(select(table))),
                key=lambda row: str(row[0]),
            )
            for table in sorted(db.metadata.tables.values(), key=lambda table: table.name) if table.name != "users"
        }


def test_deactivation_retains_history_and_reactivation_restores_access(app, client, monkeypatch):
    start = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: start)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.services.investment_returns.utcnow", lambda: now)
    monkeypatch.setattr("app.services.investments.utcnow", lambda: now)
    member = make_user(email="member-deactivate@example.com")
    downline = make_user(email="downline-deactivate@example.com", referrer=member)
    admin = make_user(email="admin-deactivate@example.com")
    admin.role = "admin"
    db.session.commit()
    deposit = fund_wallet(member, 100_000)
    fund_wallet(downline, 100_000)
    credit_due_returns(user_id=member.id, as_of=now)
    withdrawal = request_withdrawal(user=member, amount_cents=1500, network="bsc",
                                    destination_address="0x" + "cd" * 20)
    admin_reject_withdrawal(transaction_id=withdrawal.id, admin_email=admin.email)
    member_id, deposit_ref, withdrawal_ref = member.id, deposit.reference, withdrawal.reference
    admin_client = app.test_client()
    assert login(admin_client, admin.email).status_code == 302
    assert login(client, member.email).status_code == 302
    before = financial_snapshot()

    response = admin_client.post(f"/admin/users/{member_id}/deactivate", follow_redirects=True)
    assert response.status_code == 200
    assert db.session.get(User, member_id).status == "suspended"
    assert financial_snapshot() == before
    assert client.get("/dashboard").status_code == 302
    new_client = app.test_client()
    login(new_client, member.email)
    assert new_client.get("/dashboard").status_code == 302
    detail = admin_client.get(f"/admin/users/{member_id}/edit")
    assert detail.status_code == 200
    assert deposit_ref.encode() in detail.data and withdrawal_ref.encode() in detail.data

    assert admin_client.post(f"/admin/users/{member_id}/reactivate").status_code == 302
    assert db.session.get(User, member_id).status == "active"
    assert financial_snapshot() == before
    assert login(new_client, member.email).status_code == 302
    assert new_client.get("/dashboard").status_code == 200


def test_administrator_cannot_be_deactivated_and_legacy_delete_is_safe(app, client):
    admin = make_user(email="only-admin@example.com")
    admin.role = "admin"
    member = make_user(email="legacy-action@example.com")
    db.session.commit()
    admin_id, member_id = admin.id, member.id
    assert login(client, admin.email).status_code == 302
    assert client.post(f"/admin/users/{admin_id}/deactivate").status_code == 302
    assert db.session.get(User, admin_id).status == "active"
    before = financial_snapshot()
    assert client.post(f"/admin/users/{member_id}/delete").status_code == 302
    assert db.session.get(User, member_id).status == "suspended"
    assert financial_snapshot() == before


def test_account_edit_preserves_history_and_protects_last_admin(app, client):
    admin = make_user(email="edit-admin@example.com")
    admin.role = "admin"
    member = make_user(email="edit-member@example.com")
    db.session.commit()
    admin_id, member_id = admin.id, member.id
    assert login(client, admin.email).status_code == 302
    before = financial_snapshot()

    def edit(user, **changes):
        data = {"full_name": user.full_name, "email": user.email, "role": user.role,
                "tier_code": user.tier_code, "status": user.status,
                "referral_code": user.referral_code, "new_password": ""}
        return client.post(f"/admin/users/{user.id}/edit", data={**data, **changes})

    assert edit(admin, role="investor").status_code == 200
    assert db.session.get(User, admin_id).role == "admin"
    assert edit(admin, status="suspended").status_code == 200
    assert db.session.get(User, admin_id).status == "active"
    assert edit(member, full_name="Updated Member").status_code == 302
    assert db.session.get(User, member_id).full_name == "Updated Member"
    assert financial_snapshot() == before
