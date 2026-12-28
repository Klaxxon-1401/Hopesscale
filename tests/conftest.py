"""Shared pytest fixtures and small factories for the prototype test suite."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app import create_app
from app.extensions import db
from app.models import Transaction, User
from app.services.auth import register_user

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


def login(client, email: str, password: str = DEFAULT_PASSWORD):
    return client.post(
        "/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )
