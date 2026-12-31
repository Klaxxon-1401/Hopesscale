"""Hosted-demo account repair tests.

The Render database was seeded by a release that predates the admin account.
``seed_demo`` returns early once the tenant exists, so ``ensure_demo_accounts``
must be able to add and repair sign-ins without disturbing ledger data.
"""

from __future__ import annotations

from sqlalchemy import select

import app.seed as seed_module
from app.extensions import db
from app.models import Transaction, User
from app.seed import DEMO_PEOPLE, ensure_demo_accounts, seed_demo
from app.services.auth import authenticate_user

ADMIN_EMAIL = "admin@hopesscale.com"


def test_ensure_demo_accounts_creates_missing_admin(app, monkeypatch):
    # Reproduce a database seeded before the administrator was added. In that
    # legacy state the administrator has no referral-set ownership to delete.
    legacy_people = tuple(person for person in DEMO_PEOPLE if person[1] != ADMIN_EMAIL)
    legacy_join_dates = {
        email: joined for email, joined in seed_module.DEMO_JOINED_MONTHS_AGO.items()
        if email != ADMIN_EMAIL
    }
    with monkeypatch.context() as patch:
        patch.setattr(seed_module, "DEMO_PEOPLE", legacy_people)
        patch.setattr(seed_module, "DEMO_JOINED_MONTHS_AGO", legacy_join_dates)
        assert seed_demo() is True
    transaction_count = db.session.scalar(select(Transaction.id).limit(1))
    assert transaction_count is not None

    result = ensure_demo_accounts()

    assert ADMIN_EMAIL in result["created"]
    admin = db.session.scalar(select(User).where(User.email == ADMIN_EMAIL))
    assert admin is not None
    assert admin.role == "admin"
    assert admin.status == "active"
    assert admin.tenant.slug == "hopesscale"
    assert admin.wallet is not None
    # An admin is created with a random initial password, never the shared
    # member-demo password. Set the private password via the CLI command.
    assert authenticate_user(ADMIN_EMAIL, app.config["DEMO_MEMBER_PASSWORD"]) is None


def test_ensure_demo_accounts_repairs_role_without_resetting_admin_password(app):
    assert seed_demo() is True
    admin = db.session.scalar(select(User).where(User.email == ADMIN_EMAIL))
    admin.role = "investor"
    admin.set_password("DifferentPassword!2026")
    db.session.commit()

    result = ensure_demo_accounts()

    assert ADMIN_EMAIL in result["repaired"]
    assert admin.role == "admin"
    assert authenticate_user(ADMIN_EMAIL, "DifferentPassword!2026") is not None
    assert authenticate_user(ADMIN_EMAIL, app.config["DEMO_MEMBER_PASSWORD"]) is None


def test_set_admin_password_command(app, monkeypatch):
    assert seed_demo() is True
    monkeypatch.setattr("app.cli.click.prompt", lambda *args, **kwargs: "PrivateAdmin!2026")
    result = app.test_cli_runner().invoke(args=["set-admin-password"])
    assert result.exit_code == 0, result.output
    assert authenticate_user(ADMIN_EMAIL, "PrivateAdmin!2026") is not None
    assert authenticate_user(ADMIN_EMAIL, app.config["DEMO_MEMBER_PASSWORD"]) is None


def test_ensure_demo_accounts_is_idempotent(app):
    assert seed_demo() is True

    first = ensure_demo_accounts()
    second = ensure_demo_accounts()

    assert first["created"] == []
    assert second["created"] == []
    assert second["repaired"] == []
    assert len(second) == 2


def test_login_page_does_not_expose_seeded_credentials(app, client):
    assert seed_demo() is True
    ensure_demo_accounts()

    response = client.get("/login")

    assert response.status_code == 200
    assert ADMIN_EMAIL.encode() not in response.data
    assert app.config["DEMO_MEMBER_PASSWORD"].encode() not in response.data
    assert ADMIN_EMAIL in {person[1] for person in DEMO_PEOPLE}


def test_ensure_demo_accounts_preserves_balances(app):
    assert seed_demo() is True
    alex = db.session.scalar(select(User).where(User.email == "alex@hopesscale.test"))
    before = alex.wallet.available_balance_cents
    pending = alex.wallet.pending_withdrawal_cents
    ensure_demo_accounts()
    db.session.refresh(alex.wallet)
    assert alex.wallet.available_balance_cents == before
    assert alex.wallet.pending_withdrawal_cents == pending
