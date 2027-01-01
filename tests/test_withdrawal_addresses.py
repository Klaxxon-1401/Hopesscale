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
from app.services.email_otp import OTPError, issue_challenge, verify_challenge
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


def test_withdrawal_uses_saved_destination_and_cannot_be_overridden_by_request_data(client, app, monkeypatch):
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
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 302
    withdrawal = db.session.scalar(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal"
    ))
    assert withdrawal.details["network"] == address.network
    assert withdrawal.details["destination_address"] == address.address


def test_approved_address_change_preserves_history_and_routes_future_withdrawals(
    app, client, monkeypatch,
):
    from datetime import date
    from uuid import uuid4

    from app.services.ledger import credit

    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="address-history@example.test")
    user.email_verified_at = utcnow()
    db.session.commit()
    old = db.session.scalar(select(WithdrawalAddress).where(
        WithdrawalAddress.user_id == user.id))
    original_address = (old.network, old.address)
    credit(wallet=user.wallet, amount_cents=5_000, kind="return", description="Settled test return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)

    first_token = uuid4().hex
    first_response = client.post("/wallet/withdraw", data={
        "amount": "15.00", "request_token": first_token, "acknowledge": "y",
    })
    assert first_response.status_code == 302
    first_response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert first_response.status_code == 302
    historical = db.session.scalar(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal"))
    historical_details = dict(historical.details)
    assert (historical_details["network"], historical_details["destination_address"]) == original_address

    new_address = "0x" + "c" * 40
    response = client.post("/wallet/withdrawal-address/change", data={
        "network": "bsc", "address": new_address,
    })
    assert response.status_code == 302
    response = client.post("/wallet/withdrawal-address/verify", data={
        "code": _code(app, user.email),
    })
    assert response.status_code == 302
    change = db.session.scalar(select(WithdrawalAddressChangeRequest).where(
        WithdrawalAddressChangeRequest.user_id == user.id,
        WithdrawalAddressChangeRequest.status == "pending",
    ))

    admin = _admin()
    _authenticate(client, admin)
    response = client.post(
        f"/admin/withdrawal-address-changes/{change.id}",
        data={"decision": "approved", "rejection_reason": ""},
    )
    assert response.status_code == 302
    db.session.refresh(old)
    assert (old.network, old.address) == ("bsc", new_address)

    _authenticate(client, user)
    second_response = client.post("/wallet/withdraw", data={
        "amount": "15.00", "request_token": uuid4().hex, "acknowledge": "y",
    })
    assert second_response.status_code == 302
    second_response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert second_response.status_code == 302
    db.session.refresh(historical)
    assert dict(historical.details) == historical_details
    withdrawals = db.session.scalars(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal",
    ).order_by(Transaction.created_at, Transaction.id)).all()
    assert len(withdrawals) == 2
    assert (withdrawals[0].details["network"], withdrawals[0].details["destination_address"]) == original_address
    assert (withdrawals[1].details["network"], withdrawals[1].details["destination_address"]) == (
        "bsc", new_address,
    )


def test_each_withdrawal_requires_a_fresh_email_otp(client, monkeypatch):
    """A login OTP alone must not authorize every payout request in that session."""
    from datetime import date

    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="withdrawal-fresh-otp@example.test")
    user.email_verified_at = utcnow()
    credit(wallet=user.wallet, amount_cents=2_000, kind="return", description="Settled test return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)

    response = client.post("/wallet/withdraw", data={
        "amount": "15.00", "request_token": "d" * 32, "acknowledge": "y",
    })
    assert response.status_code == 302
    assert db.session.scalar(select(Transaction.id).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal")) is None


def test_scheduled_withdrawal_is_created_only_after_fresh_email_otp(client, app, monkeypatch):
    from datetime import date
    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="withdrawal-confirm@example.test")
    credit(wallet=user.wallet, amount_cents=3_000, kind="return", description="Settled return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)
    data = {"amount": "15.00", "request_token": "f" * 32, "acknowledge": "y"}
    response = client.post("/wallet/withdraw", data=data)
    assert response.status_code == 302 and response.headers["Location"].endswith("/wallet/withdraw/verify")
    assert db.session.scalar(select(Transaction.id).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal")) is None
    assert user.wallet.pending_withdrawal_cents == 0
    challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == user.id, EmailOTPChallenge.context_kind == "withdrawal_request"))
    assert challenge is not None and challenge.context_digest
    response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 302
    db.session.expire(user.wallet)
    withdrawal = db.session.scalar(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind == "withdrawal"))
    assert withdrawal is not None and withdrawal.amount_cents == 1_500
    assert withdrawal.details["service_fee_cents"] == 30
    assert withdrawal.details["requested_net_cents"] == 1_470
    assert user.wallet.pending_withdrawal_cents == 1_500
    assert challenge.consumed_at is not None
    with pytest.raises(OTPError, match="no longer valid"):
        verify_challenge(challenge.id, "withdrawal", _code(app, user.email),
                         context="withdrawal-request-v1:already-consumed",
                         context_kind="withdrawal_request")


def test_wrong_expired_and_reused_withdrawal_otp_do_not_create_second_request(client, app, monkeypatch):
    from datetime import date
    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="withdrawal-otp-lifecycle@example.test")
    credit(wallet=user.wallet, amount_cents=4_000, kind="return", description="Settled return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)
    data = {"amount": "15.00", "request_token": "a" * 32, "acknowledge": "y"}
    client.post("/wallet/withdraw", data=data)
    actual_code = _code(app, user.email)
    wrong_code = "111111" if actual_code != "111111" else "000000"
    assert client.post("/wallet/withdraw/verify", data={"code": wrong_code}).status_code == 200
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user.id,
                                                          Transaction.kind == "withdrawal")) is None
    challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == user.id, EmailOTPChallenge.context_kind == "withdrawal_request"))
    challenge.expires_at = utcnow() - __import__("datetime").timedelta(seconds=1)
    db.session.commit()
    assert client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)}).status_code == 200
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user.id,
                                                          Transaction.kind == "withdrawal")) is None


@pytest.mark.parametrize("field,value", [("amount_cents", 1_600), ("destination", "T" + "x" * 33)])
def test_otp_cannot_authorize_changed_withdrawal_intent(client, app, monkeypatch, field, value):
    from datetime import date
    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email=f"withdrawal-intent-{field}@example.test")
    credit(wallet=user.wallet, amount_cents=5_000, kind="return", description="Settled return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)
    client.post("/wallet/withdraw", data={"amount": "15.00", "request_token": "b" * 32, "acknowledge": "y"})
    if field == "amount_cents":
        with client.session_transaction() as browser_session:
            intent = dict(browser_session["withdrawal_intent"])
            intent[field] = value
            browser_session["withdrawal_intent"] = intent
    else:
        destination = db.session.scalar(select(WithdrawalAddress).where(WithdrawalAddress.user_id == user.id))
        destination.address = value
        db.session.commit()
    response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 200
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user.id,
                                                          Transaction.kind == "withdrawal")) is None
    assert user.wallet.pending_withdrawal_cents == 0


def test_address_otp_context_cannot_authorize_withdrawal(client, app, monkeypatch):
    from datetime import date
    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    user = make_user(email="withdrawal-address-context@example.test")
    credit(wallet=user.wallet, amount_cents=3_000, kind="return", description="Settled return",
           details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    _authenticate(client, user)
    client.post("/wallet/withdraw", data={"amount": "15.00", "request_token": "c" * 32, "acknowledge": "y"})
    challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == user.id, EmailOTPChallenge.context_kind == "withdrawal_request"))
    # Address registration creates a separate challenge namespace and invalidates only address OTPs.
    address_challenge = issue_challenge(user, "withdrawal", context="withdrawal-address-v1:register:bsc:" + "0x" + "d" * 40,
                                        context_kind="withdrawal_address")
    with client.session_transaction() as browser_session:
        browser_session["withdrawal_intent"]["challenge_id"] = str(address_challenge.id)
    response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 200
    assert challenge.consumed_at is None
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user.id,
                                                          Transaction.kind == "withdrawal")) is None


def test_spot_withdrawal_uses_fresh_otp_and_remains_available_off_window(client, app, monkeypatch):
    from datetime import date, timedelta
    from app.models import Transaction as Tx
    from app.services.ledger import credit
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 11))
    user = make_user(email="withdrawal-spot-otp@example.test")
    deposit = Tx(tenant_id=user.tenant_id, user_id=user.id, kind="deposit", direction="credit",
                 amount_cents=50_000, description="Verified synthetic spot deposit", status="completed",
                 settled_at=utcnow() - timedelta(hours=25),
                 reference="spot-otp-deposit", details={"verification_status": "operator_reviewed"})
    db.session.add(deposit)
    db.session.flush()
    credit(wallet=user.wallet, amount_cents=100, kind="return", description="Spot bonus",
           details={"credit_type": "deposit_bonus", "deposit_id": str(deposit.id)})
    db.session.commit()
    _authenticate(client, user)
    response = client.post("/wallet/withdraw/spot", data={
        "spot-amount": "1.00", "spot-request_token": "e" * 32, "spot-acknowledge": "y",
    })
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user.id,
                                                          Transaction.kind == "withdrawal")) is None
    response = client.post("/wallet/withdraw/verify", data={"code": _code(app, user.email)})
    assert response.status_code == 302
    withdrawal = db.session.scalar(select(Transaction).where(Transaction.user_id == user.id,
                                                              Transaction.kind == "withdrawal"))
    assert withdrawal is not None and withdrawal.amount_cents == 100


def test_member_without_active_destination_cannot_request_withdrawal(app):
    from app.services.wallet import request_withdrawal

    user = make_user(email="address-required@example.test", with_withdrawal_address=False)
    with pytest.raises(ServiceError, match="Register and verify a withdrawal address"):
        request_withdrawal(user=user, amount_cents=1_500, bucket="scheduled")
