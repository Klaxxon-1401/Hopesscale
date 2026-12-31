"""Email OTP enrollment and sign-in regression tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import pytest

from sqlalchemy import select

from app.extensions import db
from app.models import EmailOTPChallenge, User
from app.services.email_otp import OTPError, issue_challenge, verify_challenge
from app.utils import normalize_mobile_number

from .conftest import DEFAULT_PASSWORD, complete_email_otp, login, make_user


def _pending_login(client, user):
    response = client.post("/login", data={"email": user.email, "password": DEFAULT_PASSWORD})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/verify-email")
    return db.session.scalar(
        select(EmailOTPChallenge).where(EmailOTPChallenge.user_id == user.id,
                                       EmailOTPChallenge.purpose == "login")
    )


def test_signup_requires_normalized_international_mobile_and_otp(client, app):
    page = client.get("/signup")
    assert b'name="mobile_number"' in page.data
    assert b'value="+91"' in page.data
    assert b'name="country_code"' not in page.data
    base = {
        "full_name": "Phone Member", "email": "phone@example.com",
        "password": DEFAULT_PASSWORD, "confirm_password": DEFAULT_PASSWORD,
        "referral_code": "", "accept_terms": "y",
    }
    missing = client.post("/signup", data=base)
    assert missing.status_code == 200
    assert db.session.scalar(select(User).where(User.email == "phone@example.com")) is None

    invalid = client.post("/signup", data={**base, "mobile_number": "12345"})
    assert invalid.status_code == 200
    assert db.session.scalar(select(User).where(User.email == "phone@example.com")) is None
    assert normalize_mobile_number("+91 (98765) 43210") == "+919876543210"

    response = client.post("/signup", data={**base, "mobile_number": "+91 (98765) 43210"})
    assert response.headers["Location"].endswith("/verify-email")
    user = db.session.scalar(select(User).where(User.email == "phone@example.com"))
    assert user.mobile_number == "+919876543210"
    assert user.email_verified_at is None
    with client.session_transaction() as browser_session:
        assert "user_id" not in browser_session
        assert browser_session["pending_otp_purpose"] == "registration"

    code = app.extensions["email_otp_test_outbox"][user.email]
    challenge = db.session.scalar(select(EmailOTPChallenge).where(EmailOTPChallenge.user_id == user.id))
    assert len(code) == 6 and code.isascii() and code.isdigit()
    assert challenge.code_digest != code
    assert code not in challenge.code_digest
    verified = complete_email_otp(client, user.email)
    assert verified.headers["Location"].endswith("/dashboard")
    assert user.email_verified_at is not None
    assert client.get("/dashboard").status_code == 200


def test_mobile_number_uniqueness_uses_canonical_value(client):
    first = {
        "full_name": "First Phone", "email": "first-phone@example.com",
        "mobile_number": "+91 (98765) 43210", "password": DEFAULT_PASSWORD,
        "confirm_password": DEFAULT_PASSWORD, "referral_code": "", "accept_terms": "y",
    }
    assert client.post("/signup", data=first).headers["Location"].endswith("/verify-email")
    complete_email_otp(client, first["email"])
    client.post("/logout")
    duplicate = client.post("/signup", data={
        **first, "full_name": "Second Phone", "email": "second-phone@example.com",
        "mobile_number": "+919876543210",
    })
    assert duplicate.status_code == 200
    assert b"mobile number already exists" in duplicate.data
    assert db.session.scalar(select(User).where(User.email == "second-phone@example.com")) is None


def test_login_requires_fresh_one_use_otp_for_member_owner_admin_and_old_mobileless_user(client, app):
    users = [
        make_user(email="otp-owner@example.com"),
        make_user(email="otp-admin@example.com"),
        make_user(email="otp-investor@example.com"),
        make_user(email="otp-no-mobile@example.com"),
    ]
    users[1].role = "admin"
    users[2].role = "investor"
    users[3].mobile_number = None
    db.session.commit()

    for user in users:
        response = client.post("/login", data={"email": user.email, "password": DEFAULT_PASSWORD})
        assert response.headers["Location"].endswith("/verify-email")
        with client.session_transaction() as browser_session:
            assert "user_id" not in browser_session
        code = app.extensions["email_otp_test_outbox"][user.email]
        verified = client.post("/verify-email", data={"code": code})
        assert verified.status_code == 302
        assert client.get("/wallet").status_code == 200
        client.post("/logout")

    # A second login generates a fresh challenge and cannot reuse the consumed code.
    old_challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == users[0].id,
        EmailOTPChallenge.purpose == "login",
        EmailOTPChallenge.consumed_at.is_not(None),
    ).order_by(EmailOTPChallenge.consumed_at.desc()))
    old_code = app.extensions["email_otp_test_outbox"][users[0].email]
    response = client.post("/login", data={"email": users[0].email, "password": DEFAULT_PASSWORD})
    new_code = app.extensions["email_otp_test_outbox"][users[0].email]
    assert response.headers["Location"].endswith("/verify-email")
    active = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == users[0].id,
        EmailOTPChallenge.purpose == "login",
        EmailOTPChallenge.consumed_at.is_(None),
        EmailOTPChallenge.invalidated_at.is_(None),
    ))
    assert active.id != old_challenge.id
    assert active.code_digest != old_challenge.code_digest
    assert client.post("/verify-email", data={"code": old_code}).status_code == 200
    assert client.get("/wallet").status_code == 302
    assert client.post("/verify-email", data={"code": new_code}).status_code == 302


def test_old_session_is_invalidated_and_protected_route_requires_otp(client):
    user = make_user(email="old-session@example.com")
    with client.session_transaction() as browser_session:
        browser_session["user_id"] = str(user.id)
        browser_session["tenant_id"] = str(user.tenant_id)
        browser_session["authenticated_at"] = datetime.now(timezone.utc).timestamp()
    assert client.get("/wallet").status_code == 302
    response = login(client, user.email)
    assert response.headers["Location"].endswith("/dashboard")


def test_invalid_attempt_limit_expiry_and_single_use(client):
    user = make_user(email="otp-attempts@example.com")
    challenge = _pending_login(client, user)
    wrong_code = "000000" if app_code(client, user.email) != "000000" else "000001"
    for index in range(5):
        response = client.post("/verify-email", data={"code": wrong_code})
        assert response.status_code == 200
        if index == 4:
            assert b"maximum number of attempts" in response.data
    db.session.refresh(challenge)
    assert challenge.attempt_count == 5
    assert challenge.invalidated_at is not None
    assert client.get("/wallet").status_code == 302

    client.post("/login", data={"email": user.email, "password": DEFAULT_PASSWORD})
    challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == user.id, EmailOTPChallenge.purpose == "login",
        EmailOTPChallenge.invalidated_at.is_(None), EmailOTPChallenge.consumed_at.is_(None)))
    challenge.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.session.commit()
    expired = client.post("/verify-email", data={"code": app_code(client, user.email)})
    assert expired.status_code == 200
    assert b"expired" in expired.data
    db.session.refresh(challenge)
    assert challenge.invalidated_at is not None

    client.post("/login", data={"email": user.email, "password": DEFAULT_PASSWORD})
    code = app_code(client, user.email)
    challenge = db.session.scalar(select(EmailOTPChallenge).where(
        EmailOTPChallenge.user_id == user.id,
        EmailOTPChallenge.consumed_at.is_(None), EmailOTPChallenge.invalidated_at.is_(None)))
    assert client.post("/verify-email", data={"code": code}).status_code == 302
    with pytest.raises(OTPError, match="no longer valid"):
        verify_challenge(challenge.id, "login", code)
    assert client.get("/wallet").status_code == 200


def app_code(client, email):
    return client.application.extensions["email_otp_test_outbox"][email]


def test_resend_cooldown_and_previous_challenge_invalidation(app, client):
    user = make_user(email="otp-resend@example.com")
    first = issue_challenge(user, "login")
    with pytest.raises(OTPError, match="wait 60 seconds"):
        issue_challenge(user, "login", resend_challenge_id=first.id)
    first.issued_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db.session.commit()
    second = issue_challenge(user, "login", resend_challenge_id=first.id)
    assert first.invalidated_at is not None
    assert second.id != first.id
    with pytest.raises(OTPError, match="no longer valid"):
        verify_challenge(first.id, "login", "000000")
    assert second.expires_at > second.issued_at
