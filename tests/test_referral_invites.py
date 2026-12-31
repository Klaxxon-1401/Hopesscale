"""Member ID generation and referral invitation regression tests."""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.forms import AdminUserForm
from app.models import Referral, User
from app.models.user import generate_referral_code
from app.utils import is_valid_referral_code
from .conftest import DEFAULT_PASSWORD, login, make_user


def test_generated_member_ids_are_ten_characters_and_unique():
    codes = [generate_referral_code() for _ in range(1000)]
    assert all(len(code) == 10 and is_valid_referral_code(code) for code in codes)
    assert len(set(codes)) == len(codes)


def test_database_rejects_duplicate_member_ids(app):
    owner = make_user(email="id-owner@example.com")
    duplicate = User(
        tenant_id=owner.tenant_id,
        email="id-duplicate@example.com",
        full_name="Duplicate Member",
        role="investor",
        referral_code=owner.referral_code,
    )
    duplicate.set_password(DEFAULT_PASSWORD)
    db.session.add(duplicate)
    with pytest.raises(IntegrityError):
        db.session.flush()
    db.session.rollback()


def test_valid_member_link_redirects_to_signup_with_code(client):
    referrer = make_user(email="link-owner@example.com")
    response = client.get(f"/{referrer.referral_code}")
    assert response.status_code == 302
    target = urlparse(response.headers["Location"])
    assert target.path == "/signup"
    assert parse_qs(target.query)["ref"] == [referrer.referral_code]


def test_invalid_unknown_and_suspended_member_links_return_404(client):
    assert client.get("/ABCD2345").status_code == 404  # legacy eight-character ID
    assert client.get("/AAAAAAAAAA").status_code == 404  # valid shape, unknown ID

    suspended = make_user(email="suspended-link@example.com")
    suspended.status = "suspended"
    db.session.commit()
    assert client.get(f"/{suspended.referral_code}").status_code == 404


def test_signup_through_invite_link_records_referrer(client):
    referrer = make_user(email="invite-owner@example.com", full_name="Invite Owner")
    invite_response = client.get(f"/{referrer.referral_code}")
    assert invite_response.status_code == 302

    signup_page = client.get(invite_response.headers["Location"])
    assert signup_page.status_code == 200
    assert referrer.referral_code.encode() in signup_page.data

    response = client.post(
        "/signup",
        data={
            "full_name": "Invited Member",
            "email": "invited-through-link@example.com",
            "mobile_number": "+447700900123",
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
            "referral_code": referrer.referral_code,
            "accept_terms": "y",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    from .conftest import complete_email_otp
    complete_email_otp(client, "invited-through-link@example.com")

    invited = db.session.scalar(
        select(User).where(User.email == "invited-through-link@example.com")
    )
    assert invited is not None
    assert invited.referral_code != referrer.referral_code
    assert len(invited.referral_code) == 10
    edge = db.session.scalar(
        select(Referral).where(Referral.referred_user_id == invited.id)
    )
    assert edge is not None
    assert edge.referrer_id == referrer.id
    assert edge.code_used == referrer.referral_code


def test_member_dashboard_keeps_invite_tools_off_dashboard(client):
    member = make_user(email="dashboard-invite@example.com")
    assert login(client, member.email).status_code == 302

    response = client.get("/dashboard")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    # The member ID may remain in the global account sidebar, but invitation
    # links and social-share controls belong only on the Affiliate Network page.
    assert member.referral_code in page
    assert "invite-share-compact" not in page
    assert f"http://localhost/{member.referral_code}" not in page
    assert "https://wa.me/?text=" not in page
    assert "https://t.me/share/url?url=" not in page


def test_member_affiliate_page_shows_compact_invite_and_social_share_links(client):
    member = make_user(email="affiliate-invite@example.com")
    assert login(client, member.email).status_code == 302

    response = client.get("/referrals")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    invite_link = f"http://localhost/{member.referral_code}"
    assert "invite-share-panel-compact" in page
    assert member.referral_code in page
    assert invite_link in page
    assert 'data-copy=' in page
    assert "WhatsApp ID" in page
    assert "WhatsApp link" in page

    # WhatsApp has distinct actions: one sends the ID only, one sends the URL only.
    wa_urls = re.findall(r'href="(https://wa\.me/\?text=[^"]+)"', page)
    assert len(wa_urls) == 2
    decoded_messages = [
        parse_qs(urlparse(html.unescape(value)).query)["text"][0]
        for value in wa_urls
    ]
    assert decoded_messages == [
        f"Hopesscale Member ID: {member.referral_code}",
        invite_link,
    ]

    for destination in (
        "https://t.me/share/url?url=",
        "https://www.facebook.com/sharer/sharer.php?u=",
        "https://twitter.com/intent/tweet?url=",
        "https://www.linkedin.com/sharing/share-offsite/?url=",
    ):
        assert destination in page

    assert 'data-share-url="' in page
    assert 'data-share-text=' not in page


def test_admin_member_id_form_requires_exactly_ten_characters(app):
    def build_form(code: str) -> AdminUserForm:
        return AdminUserForm(data={
            "full_name": "Admin Test",
            "email": "admin-form@example.com",
            "role": "owner",
            "tier_code": "finpulse",
            "status": "active",
            "referral_code": code,
            "new_password": "",
        })

    assert not build_form("ABCD2345").validate()
    assert build_form("ABCDEFGH23").validate()


def test_member_id_migration_updates_legacy_codes(app):
    member = make_user(email="legacy-id@example.com")
    # Eight-character codes from the approved legacy alphabet remain valid.
    member.referral_code = "ABCD234!"
    db.session.commit()

    result = app.test_cli_runner().invoke(
        args=["migrate-member-ids", "--confirm", "MIGRATE"]
    )
    assert result.exit_code == 0, result.output
    db.session.refresh(member)
    assert len(member.referral_code) == 10
    assert is_valid_referral_code(member.referral_code)
