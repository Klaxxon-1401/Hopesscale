"""Shared pytest fixtures and small factories for the prototype test suite."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from app import create_app
from app.extensions import db
from app.models import EmailOTPChallenge, Transaction, User, WithdrawalAddress
from app.services.auth import register_user
from app.models.base import utcnow

DEFAULT_PASSWORD = "CorrectHorse!2026"


def pytest_addoption(parser):
    parser.addoption(
        "--run-postgres-concurrency", action="store_true", default=False,
        help="Enable the isolated local PostgreSQL concurrency suite.",
    )
    parser.addoption(
        "--reuse-postgres-concurrency", action="store_true", default=False,
        help="Reuse the verified schema left by a previous local concurrency run.",
    )
    parser.addoption(
        "--postgres-settlement-database", action="store_true", default=False,
        help="Use the separate local settlement test database.",
    )
    parser.addoption(
        "--postgres-phase2g-database", action="store_true", default=False,
        help="Use the pre-initialized local Phase 2G test database.",
    )
    parser.addoption(
        "--postgres-phaseb-database", action="store_true", default=False,
        help="Use only the explicitly authorized local Phase B validation database.",
    )
    parser.addoption(
        "--postgres-step75-database", action="store_true", default=False,
        help="Use only the isolated local Step 75 validation database.",
    )

    parser.addoption(
        "--postgres-referral-schema", action="store_true", default=False,
        help="Allow additive referral test tables in the guarded Phase 2G database.",
    )


@pytest.fixture()
def app():
    application = create_app("testing")
    application.config.update(
        ALLOW_TEST_RETURN_CUTOFFS=True,
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        DEMO_MODE=True,
        DEPOSIT_ADDRESSES={"bsc": "0x" + "12" * 20},
    )
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        # Each test owns its in-memory SQLite database. Closing it releases all tables.
        db.engine.dispose()


@pytest.fixture()
def client(app):
    return app.test_client()


def make_user(
    *,
    email: str,
    full_name: str = "Test Person",
    workspace_name: str = "Test Workspace",
    referrer: User | None = None,
    password: str = DEFAULT_PASSWORD,
    with_withdrawal_address: bool = True,
) -> User:
    """Register a user directly through the service layer.

    When a referrer is supplied the new user joins that referrer's tenant and
    a direct referral edge is created, exactly like the public signup route.
    """
    result = register_user(
        full_name=full_name,
        email=email,
        password=password,
        workspace_name=workspace_name,
        referral_code=referrer.referral_code if referrer else "",
    )
    if with_withdrawal_address:
        now = utcnow()
        challenge = EmailOTPChallenge(
            tenant_id=result.user.tenant_id,
            user_id=result.user.id,
            purpose="withdrawal",
            code_digest="0" * 64,
            issued_at=now,
            expires_at=now + timedelta(minutes=10),
            attempt_count=0,
            max_attempts=5,
            consumed_at=now,
        )
        db.session.add(challenge)
        db.session.flush()
        db.session.add(WithdrawalAddress(
            tenant_id=result.user.tenant_id,
            user_id=result.user.id,
            network="bsc",
            address="0x" + result.user.id.hex + "0" * 8,
            status="active",
            verified_at=now,
            verification_challenge_id=challenge.id,
        ))
        db.session.commit()
    return result.user


def fund_wallet(user: User, cents: int) -> Transaction:
    from app.services.wallet import demo_confirm_deposit, request_deposit

    request = request_deposit(
        user=user,
        amount_cents=cents,
        network="bsc",
        transaction_id=f"LOCAL-TEST-BSC-{uuid4().hex.upper()}",
        source_address="0x" + "11" * 20,
    )
    return demo_confirm_deposit(user=user, transaction_id=request.id)


def login(client, email: str, password: str = DEFAULT_PASSWORD, *, next_target: str | None = None):
    data = {"email": email, "password": password}
    if next_target is not None:
        data["next"] = next_target
    response = client.post(
        "/login",
        data=data,
        follow_redirects=False,
    )
    if response.status_code == 302 and response.headers.get("Location", "").endswith("/verify-email"):
        code = client.application.extensions["email_otp_test_outbox"][email]
        return client.post("/verify-email", data={"code": code}, follow_redirects=False)
    return response


def complete_email_otp(client, email: str):
    code = client.application.extensions["email_otp_test_outbox"][email]
    return client.post("/verify-email", data={"code": code}, follow_redirects=False)
