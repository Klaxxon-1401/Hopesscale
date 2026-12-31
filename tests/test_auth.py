"""Authentication, registration and session tests."""

from __future__ import annotations

from sqlalchemy import func, select

from app.extensions import db
from app.models import Referral, Tenant, User, Wallet

from .conftest import DEFAULT_PASSWORD, complete_email_otp, login, make_user


def test_public_pages_render(client):
    for path in ("/", "/login", "/signup"):
        response = client.get(path)
        assert response.status_code == 200
        assert b"Hopesscale" in response.data


def test_health_probe(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"


def test_signup_creates_tenant_user_and_wallet(client):
    response = client.post(
        "/signup",
        data={
            "full_name": "Jordan Lee",
            "email": "jordan@example.com",
            "mobile_number": "+91 98765 43210",
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
            "referral_code": "",
            "accept_terms": "y",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/verify-email")
    with client.session_transaction() as session:
        assert "user_id" not in session
    response = complete_email_otp(client, "jordan@example.com")
    assert response.headers["Location"].endswith("/dashboard")

    dashboard = client.get("/dashboard")
    assert b"Welcome, <em>Jordan." in dashboard.data
    assert b"Welcome back" not in dashboard.data

    user = db.session.scalar(select(User).where(User.email == "jordan@example.com"))
    assert user is not None
    assert user.role == "owner"
    assert user.password_hash != DEFAULT_PASSWORD
    assert user.check_password(DEFAULT_PASSWORD)
    assert user.tenant.name == "Jordan Lee account"
    assert user.wallet.available_balance_cents == 0

    with client.session_transaction() as session:
        assert session["user_id"] == str(user.id)
        assert session["tenant_id"] == str(user.tenant_id)


def test_signup_with_invite_joins_referrer_workspace(client):
    referrer = make_user(
        email="owner@example.com",
        full_name="Owner Person",
        workspace_name="Shared House",
    )
    response = client.post(
        "/signup",
        data={
            "full_name": "Invited Person",
            "email": "invited@example.com",
            "mobile_number": "+1 (202) 555-0100",
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
            "referral_code": referrer.referral_code,
            "accept_terms": "y",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    complete_email_otp(client, "invited@example.com")

    invited = db.session.scalar(
        select(User).where(User.email == "invited@example.com")
    )
    assert invited.tenant_id == referrer.tenant_id
    assert invited.role == "investor"

    edge = db.session.scalar(
        select(Referral).where(Referral.referred_user_id == invited.id)
    )
    assert edge is not None
    assert edge.referrer_id == referrer.id
    assert edge.code_used == referrer.referral_code


def test_signup_rejects_short_password_and_missing_acknowledgment(client):
    short = client.post(
        "/signup",
        data={
            "full_name": "Short Pass",
            "email": "short@example.com",
            "mobile_number": "+12025550101",
            "password": "short",
            "confirm_password": "short",
            "referral_code": "",
            "accept_terms": "y",
        },
    )
    assert short.status_code == 200
    assert db.session.scalar(select(func.count(User.id))) == 0
    assert db.session.scalar(select(func.count(Tenant.id))) == 0

    missing = client.post(
        "/signup",
        data={
            "full_name": "Missing Acknowledgment",
            "email": "none@example.com",
            "mobile_number": "+12025550102",
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
            "referral_code": "",
        },
    )
    assert missing.status_code == 200
    assert b"Please acknowledge that credits shown in projections are estimates." in missing.data
    assert db.session.scalar(select(func.count(User.id))) == 0


def test_duplicate_email_is_rejected(client):
    make_user(email="taken@example.com", workspace_name="First")
    response = client.post(
        "/signup",
        data={
            "full_name": "Another Person",
            "email": "taken@example.com",
            "mobile_number": "+12025550103",
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
            "referral_code": "",
            "accept_terms": "y",
        },
    )
    assert response.status_code == 200
    assert b"already exists" in response.data
    assert db.session.scalar(select(func.count(Tenant.id))) == 1


def test_login_generic_failure_and_success(client):
    user = make_user(email="login@example.com", workspace_name="Login House")

    wrong = login(client, user.email, "not-the-right-password")
    assert wrong.status_code == 200
    assert b"Email or password is incorrect" in wrong.data

    unknown = login(client, "missing@example.com", "whatever-password")
    assert unknown.status_code == 200
    assert b"Email or password is incorrect" in unknown.data

    success = login(client, user.email)
    assert success.status_code == 302
    assert success.headers["Location"].endswith("/dashboard")

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert b"Welcome, <em>Test." in dashboard.data
    assert b"Welcome back" not in dashboard.data

    logout = client.post("/logout", follow_redirects=False)
    assert logout.status_code == 302
    assert client.get("/dashboard").status_code == 302
    login(client, user.email)
    assert b"Welcome back, <em>Test." in client.get("/dashboard").data


def test_open_redirect_target_is_ignored(client):
    user = make_user(email="redirect@example.com", workspace_name="Redirect House")
    response = login(client, user.email, next_target="//attacker.example/steal")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")



def test_login_page_includes_forgot_password_link(client):
    response = client.get("/login")
    assert response.status_code == 200
    assert b"Forgot password?" in response.data
    assert b"/forgot-password" in response.data


def test_password_reset_request_and_password_change(app, client):
    user = make_user(email="reset@example.com")
    response = client.post(
        "/forgot-password",
        data={"email": user.email},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"If an active Hopesscale account matches that email" in response.data

    reset_url = app.extensions["password_reset_test_links"][user.email]
    from urllib.parse import urlparse

    reset_path = urlparse(reset_url).path
    reset_page = client.get(reset_path)
    assert reset_page.status_code == 200
    assert b"Choose a new password" in reset_page.data

    new_password = "NewSecurePassword!2026"
    changed = client.post(
        reset_path,
        data={
            "password": new_password,
            "confirm_password": new_password,
        },
        follow_redirects=True,
    )
    assert changed.status_code == 200
    assert b"Your password has been updated" in changed.data
    assert user.check_password(new_password)
    assert not user.check_password(DEFAULT_PASSWORD)

    # A successfully used reset token is invalidated by the changed password hash.
    reused = client.get(reset_path)
    assert reused.status_code == 400

    wrong_old_password = login(client, user.email, DEFAULT_PASSWORD)
    assert wrong_old_password.status_code == 200
    new_password_login = login(client, user.email, new_password)
    assert new_password_login.status_code == 302


def test_password_reset_unknown_email_does_not_reveal_account(client, app):
    response = client.post(
        "/forgot-password",
        data={"email": "not-registered@example.com"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"If an active Hopesscale account matches that email" in response.data
    assert "password_reset_test_links" not in app.extensions


def test_password_reset_rejects_short_password(app, client):
    user = make_user(email="short-reset@example.com")
    client.post("/forgot-password", data={"email": user.email})
    from urllib.parse import urlparse

    reset_path = urlparse(app.extensions["password_reset_test_links"][user.email]).path
    response = client.post(
        reset_path,
        data={"password": "short", "confirm_password": "short"},
    )
    assert response.status_code == 200
    assert b"Use 12" in response.data
    assert user.check_password(DEFAULT_PASSWORD)


def test_protected_pages_require_session(client):
    response = client.get("/wallet")
    assert response.status_code == 302
    assert "/login?next=/wallet" in response.headers["Location"]


def test_wallet_created_once_per_user(app):
    user = make_user(email="wallet@example.com", workspace_name="Wallet House")
    count = db.session.scalar(
        select(func.count(Wallet.id)).where(Wallet.user_id == user.id)
    )
    assert count == 1
