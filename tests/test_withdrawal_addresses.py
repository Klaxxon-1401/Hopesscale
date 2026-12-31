"""Permanent withdrawal destination verification and approval regressions."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import (
    EmailOTPChallenge,
    Transaction,
    WithdrawalAddress,
    WithdrawalAddressChangeRequest,
)
from app.services.errors import ServiceError
from app.services.wallet import request_withdrawal
from tests.conftest import make_user
from app.utils import utcnow


def _code(app, email):
    return app.extensions["email_otp_test_outbox"][email]


def _admin():
    admin = make_user(email="withdrawal-address-admin@example.test")
    admin.role = "admin"
    admin.email_verified_at = utcnow()
    db.session.commit()
    return admin


def _authenticate(client, user):
    with client.session_transaction() as browser_session:
        browser_session["user_id"] = str(user.id)
        browser_session["tenant_id"] = str(user.tenant_id)
        browser_session["authenticated_at"] = utcnow().timestamp()
        browser_session["otp_verified"] = True


def test_first_address_is_inactive_until_email_otp_is_verified(client, app):
    user = make_user(email="address-first@example.test", with_withdrawal_address=False)
    user.email_verified_at = utcnow()
    db.session.commit()
    _authenticate(client, user)

    response = client.post("/wallet/withdrawal-address/register", data={
        "network": "bsc", "address": "0x" + "a" * 40,
    })
    assert response.headers["Location"].endswith("/wallet/withdrawal-address/verify"), response.headers["Location"]
    assert response.status_code == 302
    assert db.session.scalar(select(WithdrawalAddress).where(
        WithdrawalAddress.user_id == user.id
    )) is None
    assert client.get("/wallet/withdrawal-address/verify").status_code == 200

    response = client.post("/wallet/withdrawal-address/verify", data={"code": "000000"})
    assert response.status_code == 200
    assert db.session.scalar(select(WithdrawalAddress).where(
        WithdrawalAddress.user_id == user.id
    )) is None

    response = client.post("/wallet/withdrawal-address/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 302
    address = db.session.scalar(select(WithdrawalAddress).where(
        WithdrawalAddress.tenant_id == user.tenant_id,
        WithdrawalAddress.user_id == user.id,
    ))
    assert address is not None
    assert (address.network, address.address, address.status) == ("bsc", "0x" + "a" * 40, "active")
    assert address.verification_challenge_id is not None


def test_change_requires_otp_and_admin_approval_then_rejection_keeps_old_address(client, app):
    user = make_user(email="address-change@example.test")
    user.email_verified_at = utcnow()
    db.session.commit()
    old = db.session.scalar(select(WithdrawalAddress).where(WithdrawalAddress.user_id == user.id))
    _authenticate(client, user)

    response = client.post("/wallet/withdrawal-address/change", data={
        "network": "bsc", "address": "0x" + "b" * 40,
    })
    assert response.status_code == 302
    assert (old.network, old.address) == ("bsc", "0x" + user.id.hex + "0" * 8)
    assert db.session.scalar(select(WithdrawalAddressChangeRequest).where(
        WithdrawalAddressChangeRequest.user_id == user.id
    )) is None

    response = client.post("/wallet/withdrawal-address/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 302
    request = db.session.scalar(select(WithdrawalAddressChangeRequest).where(
        WithdrawalAddressChangeRequest.user_id == user.id
    ))
    assert request.status == "pending"
    assert (old.network, old.address) == ("bsc", "0x" + user.id.hex + "0" * 8)

    client.post("/logout")
    admin = _admin()
    _authenticate(client, admin)
    rejected = client.post(
        f"/admin/withdrawal-address-changes/{request.id}",
        data={"decision": "rejected", "rejection_reason": "Destination details need correction."},
    )
    assert rejected.status_code == 302
    db.session.refresh(request)
    db.session.refresh(old)
    assert request.status == "rejected"
    assert request.rejection_reason == "Destination details need correction."
    assert (old.network, old.address) == ("bsc", "0x" + user.id.hex + "0" * 8)


def test_approved_change_updates_only_saved_destination(client, app):
    user = make_user(email="address-approved@example.test")
    user.email_verified_at = utcnow()
    db.session.commit()
    old = db.session.scalar(select(WithdrawalAddress).where(WithdrawalAddress.user_id == user.id))
    _authenticate(client, user)
    client.post("/wallet/withdrawal-address/change", data={
        "network": "bsc", "address": "0x" + "b" * 40,
    })
    client.post("/wallet/withdrawal-address/verify", data={"code": _code(app, user.email)})
    request = db.session.scalar(select(WithdrawalAddressChangeRequest).where(
        WithdrawalAddressChangeRequest.user_id == user.id
    ))
    client.post("/logout")
    admin = _admin()
    _authenticate(client, admin)
    response = client.post(
        f"/admin/withdrawal-address-changes/{request.id}",
        data={"decision": "approved", "rejection_reason": ""},
    )
    assert response.status_code == 302
    db.session.refresh(old)
    db.session.refresh(request)
    assert (old.network, old.address) == ("bsc", "0x" + "b" * 40)
    assert request.status == "approved"
    assert request.reviewed_by_id == admin.id


def test_withdrawal_uses_saved_destination_and_cannot_be_overridden_by_request_data(client, monkeypatch):
    from datetime import date

    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="address-withdrawal@example.test")
    address = db.session.scalar(select(WithdrawalAddress).where(WithdrawalAddress.user_id == user.id))
    _authenticate(client, user)
    response = client.post("/wallet/withdraw", data={
        "amount": "15.00", "request_token": "9d3efed2e5a54d46b170ee117472a04a", "acknowledge": "y",
        "network": "tron", "destination_address": "T" + "z" * 33,
    })
    from app.services.ledger import credit

    credit(wallet=user.wallet, amount_cents=2_000, kind="return", description="Settled test return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    response = client.post("/wallet/withdraw", data={
        "amount": "15.00", "request_token": "8d3efed2e5a54d46b170ee117472a04a", "acknowledge": "y",
        "network": "tron", "destination_address": "T" + "z" * 33,
    })
    assert response.status_code == 302
    withdrawal = db.session.scalar(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal"
    ))
    assert withdrawal.details["network"] == address.network
    assert withdrawal.details["destination_address"] == address.address


def test_member_without_active_destination_cannot_request_withdrawal(app):
    from app.services.wallet import request_withdrawal

    user = make_user(email="address-required@example.test", with_withdrawal_address=False)
    with pytest.raises(ServiceError, match="Register and verify a withdrawal address"):
        request_withdrawal(user=user, amount_cents=1_500, bucket="scheduled")
