"""Member profile requests are reviewed without replacing account identities."""

from sqlalchemy import func, select
import pytest

from app.extensions import db
from app.models import ProfileChangeRequest, Transaction, User, Wallet
from app.services.errors import ServiceError
from app.services.profile_changes import decide_profile_change_request, submit_profile_change_request
from tests.conftest import login, make_user


def _admin_in_member_tenant(member, email="profile-admin@example.com"):
    admin = make_user(email=email, referrer=member)
    admin.role = "admin"
    db.session.commit()
    return admin


def test_member_request_does_not_change_profile_or_create_account_records(app, client):
    member = make_user(email="profile-member@example.com")
    member.mobile_number = "+919876543210"
    db.session.commit()
    user_id = member.id
    wallet_id = member.wallet.id

    assert login(client, member.email).status_code == 302
    response = client.post(
        "/profile",
        data={
            "full_name": "Updated Member",
            "email": "updated-member@example.com",
            "mobile_number": "+91 (98765) 43211",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"submitted for administrator review" in response.data
    db.session.expire_all()
    persisted = db.session.get(User, user_id)
    assert (persisted.full_name, persisted.email, persisted.mobile_number) == (
        "Test Person", "profile-member@example.com", "+919876543210"
    )
    request = db.session.scalar(select(ProfileChangeRequest).where(ProfileChangeRequest.user_id == user_id))
    assert request.status == "pending"
    assert request.original_email == "profile-member@example.com"
    assert request.requested_email == "updated-member@example.com"
    assert db.session.scalar(select(Wallet.id).where(Wallet.user_id == user_id)) == wallet_id
    assert db.session.scalar(select(Transaction.id).where(Transaction.user_id == user_id)) is None


def test_profile_fields_are_editable_until_a_request_is_pending(app, client):
    member = make_user(email="profile-editable@example.com")
    member.mobile_number = "+919876543226"
    db.session.commit()
    assert login(client, member.email).status_code == 302

    page = client.get("/profile")
    assert page.status_code == 200
    for field_name in ("full_name", "email", "mobile_number"):
        field = page.data.split(f'name="{field_name}"'.encode(), 1)[1].split(b">", 1)[0]
        assert b"readonly" not in field

    item = submit_profile_change_request(
        user=member,
        full_name="Pending Profile",
        email="pending-profile@example.com",
        mobile_number="+919876543227",
    )
    pending_page = client.get("/profile")
    assert pending_page.status_code == 200
    assert b"Awaiting review" in pending_page.data
    assert b"readonly" in pending_page.data
    assert item.status == "pending"


def test_admin_approval_updates_existing_identity_and_email_uses_new_otp(app):
    member = make_user(email="profile-approve@example.com")
    member.mobile_number = "+919876543212"
    admin = _admin_in_member_tenant(member, "profile-approve-admin@example.com")
    db.session.commit()
    user_id, wallet_id = member.id, member.wallet.id
    item = submit_profile_change_request(
        user=member,
        full_name="Approved Member",
        email="approved-member@example.com",
        mobile_number="+919876543213",
    )

    reviewed = decide_profile_change_request(
        request_id=item.id, admin=admin, decision="approved", review_note="Identity checked"
    )
    db.session.expire_all()
    persisted = db.session.get(User, user_id)
    assert (persisted.full_name, persisted.email, persisted.mobile_number) == (
        "Approved Member", "approved-member@example.com", "+919876543213"
    )
    assert persisted.email_verified_at is None
    assert reviewed.status == "approved" and reviewed.reviewed_by_id == admin.id
    assert reviewed.review_note == "Identity checked"
    assert db.session.scalar(select(Wallet.id).where(Wallet.user_id == user_id)) == wallet_id
    assert db.session.scalar(select(func.count(User.id))) == 2

    client = app.test_client()
    result = login(client, "approved-member@example.com")
    assert result.status_code == 302
    assert client.get("/profile").status_code == 200


def test_admin_rejection_preserves_current_profile(app):
    member = make_user(email="profile-reject@example.com")
    member.mobile_number = "+919876543214"
    admin = _admin_in_member_tenant(member, "profile-reject-admin@example.com")
    db.session.commit()
    original = (member.full_name, member.email, member.mobile_number)
    item = submit_profile_change_request(
        user=member,
        full_name="Rejected Member",
        email="rejected-member@example.com",
        mobile_number="+919876543215",
    )
    result = decide_profile_change_request(request_id=item.id, admin=admin, decision="rejected")
    db.session.expire_all()
    persisted = db.session.get(User, member.id)
    assert (persisted.full_name, persisted.email, persisted.mobile_number) == original
    assert result.status == "rejected" and result.reviewed_by_id == admin.id


def test_only_one_pending_request_and_duplicate_values_are_rejected(app):
    member = make_user(email="profile-pending@example.com")
    member.mobile_number = "+919876543216"
    other = make_user(email="profile-other@example.com")
    other.mobile_number = "+919876543217"
    db.session.commit()
    submit_profile_change_request(
        user=member,
        full_name="New Name",
        email="new-profile@example.com",
        mobile_number="+919876543218",
    )
    for values in (
        ("Another Name", "another-profile@example.com", "+919876543219"),
        ("Another Name", other.email, "+919876543220"),
        ("Another Name", "another-profile@example.com", other.mobile_number),
    ):
        try:
            submit_profile_change_request(
                user=member, full_name=values[0], email=values[1], mobile_number=values[2]
            )
        except ServiceError as exc:
            assert "already" in exc.message or "awaiting review" in exc.message
        else:
            raise AssertionError("Conflicting profile request was accepted")


@pytest.mark.parametrize("field_name", ["email", "mobile_number"])
def test_approval_rechecks_email_and_mobile_uniqueness(app, field_name):
    member = make_user(email="profile-approval-member@example.com")
    member.mobile_number = "+919876543230"
    other = make_user(email="profile-approval-other@example.com")
    other.mobile_number = "+919876543231"
    admin = _admin_in_member_tenant(member, "profile-approval-admin@example.com")
    db.session.commit()
    user_id, other_id = member.id, other.id
    original = (member.full_name, member.email, member.mobile_number)
    item = submit_profile_change_request(
        user=member,
        full_name="Requested Profile",
        email="profile-approval-new@example.com",
        mobile_number="+919876543232",
    )

    # A different account claims each requested value after submission but
    # before administrator approval. Approval must reject the stale request.
    setattr(other, field_name, getattr(item, f"requested_{field_name}"))
    db.session.commit()
    try:
        decide_profile_change_request(
            request_id=item.id, admin=admin, decision="approved",
        )
    except ServiceError as exc:
        assert "already associated" in exc.message
    else:
        raise AssertionError("Approval accepted email/mobile values claimed after submission")

    db.session.expire_all()
    persisted = db.session.get(User, user_id)
    pending = db.session.get(ProfileChangeRequest, item.id)
    assert (persisted.full_name, persisted.email, persisted.mobile_number) == original
    assert pending.status == "pending"
    assert getattr(db.session.get(User, other_id), field_name) == getattr(
        item, f"requested_{field_name}"
    )


def test_platform_admin_can_review_member_request_across_tenants(app, client):
    member = make_user(email="profile-tenant-member@example.com")
    member.mobile_number = "+919876543220"
    other_admin = make_user(email="profile-other-admin@example.com")
    other_admin.role = "admin"
    db.session.commit()
    item = submit_profile_change_request(
        user=member, full_name="Tenant Member", email="tenant-member@example.com",
        mobile_number="+919876543221",
    )
    reviewed = decide_profile_change_request(
        request_id=item.id, admin=other_admin, decision="approved"
    )
    db.session.expire_all()
    assert reviewed.status == "approved"
    assert db.session.get(User, member.id).email == "tenant-member@example.com"


def test_admin_profile_request_page_approves_complete_request(app):
    member = make_user(email="profile-route-member@example.com")
    member.mobile_number = "+919876543222"
    admin = _admin_in_member_tenant(member, "profile-route-admin@example.com")
    db.session.commit()
    item = submit_profile_change_request(
        user=member,
        full_name="Route Approved",
        email="route-approved@example.com",
        mobile_number="+919876543223",
    )
    admin_client = app.test_client()
    assert login(admin_client, admin.email).status_code == 302
    assert admin_client.get("/admin/profile-requests").status_code == 200
    response = admin_client.post(
        f"/admin/profile-requests/{item.id}",
        data={"decision": "approved", "review_note": "Checked"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Profile changes approved and applied" in response.data
    db.session.expire_all()
    assert db.session.get(User, member.id).email == "route-approved@example.com"


def test_platform_admin_request_page_shows_member_from_another_tenant(app):
    member = make_user(email="profile-visible-member@example.com")
    member.mobile_number = "+919876543228"
    admin = make_user(email="profile-visible-admin@example.com")
    admin.role = "admin"
    db.session.commit()
    item = submit_profile_change_request(
        user=member,
        full_name="Visible Request",
        email="visible-request@example.com",
        mobile_number="+919876543229",
    )
    admin_client = app.test_client()
    assert login(admin_client, admin.email).status_code == 302
    response = admin_client.get("/admin/profile-requests")
    assert response.status_code == 200
    assert b"visible-request@example.com" in response.data
    assert str(item.id).encode() in response.data


def test_member_cannot_open_global_administrator_review_pages(app, client):
    member = make_user(email="profile-no-admin-access@example.com")
    assert login(client, member.email).status_code == 302
    assert client.get("/admin/profile-requests").status_code == 403
    assert client.get("/admin/withdrawal-address-changes").status_code == 403


def test_decided_request_cannot_be_decided_again(app):
    member = make_user(email="profile-repeat-member@example.com")
    member.mobile_number = "+919876543224"
    admin = _admin_in_member_tenant(member, "profile-repeat-admin@example.com")
    db.session.commit()
    item = submit_profile_change_request(
        user=member,
        full_name="One-time decision",
        email="one-time@example.com",
        mobile_number="+919876543225",
    )
    decide_profile_change_request(request_id=item.id, admin=admin, decision="rejected")
    try:
        decide_profile_change_request(request_id=item.id, admin=admin, decision="approved")
    except ServiceError as exc:
        assert "already been reviewed" in exc.message
    else:
        raise AssertionError("A decided profile request was processed twice")
