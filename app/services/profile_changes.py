"""Member profile request and administrator decision workflow."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import ProfileChangeRequest, Tenant, User
from ..services.errors import ServiceError
from ..utils import clean_text, is_valid_email, normalize_email, normalize_mobile_number, utcnow


def _normalized_profile(full_name: str, email: str, mobile_number: str) -> tuple[str, str, str]:
    name = clean_text(full_name, max_length=80)
    normalized_email = normalize_email(email)
    normalized_mobile = normalize_mobile_number(mobile_number)
    if len(name) < 2:
        raise ServiceError("Enter a valid full name.")
    if not is_valid_email(normalized_email):
        raise ServiceError("Enter a valid email address.")
    if not normalized_mobile:
        raise ServiceError("Enter a valid international mobile number, including country code.")
    return name, normalized_email, normalized_mobile


def _assert_profile_values_available(
    *, user_id, email: str, mobile_number: str,
    current_email: str | None = None, current_mobile_number: str | None = None,
) -> None:
    email_taken = None if email == current_email else db.session.scalar(
        select(User.id).where(User.email == email, User.id != user_id)
    )
    mobile_taken = None if mobile_number == current_mobile_number else db.session.scalar(
        select(User.id).where(User.mobile_number == mobile_number, User.id != user_id)
    )
    if email_taken or mobile_taken:
        raise ServiceError("That email address or mobile number is already associated with another account.")


def submit_profile_change_request(
    *, user: User, full_name: str, email: str, mobile_number: str
) -> ProfileChangeRequest:
    """Save a proposed snapshot without changing the live User identity."""
    name, normalized_email, normalized_mobile = _normalized_profile(full_name, email, mobile_number)
    try:
        locked_user = db.session.scalar(
            select(User)
            .where(User.id == user.id, User.tenant_id == user.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None or locked_user.status != "active" or locked_user.role == "admin":
            raise ServiceError("This account cannot submit a member profile request.")
        pending = db.session.scalar(
            select(ProfileChangeRequest.id).where(
                ProfileChangeRequest.tenant_id == locked_user.tenant_id,
                ProfileChangeRequest.user_id == locked_user.id,
                ProfileChangeRequest.status == "pending",
            )
        )
        if pending:
            raise ServiceError("You already have a profile change request awaiting review.")
        _assert_profile_values_available(
            user_id=locked_user.id,
            email=normalized_email,
            mobile_number=normalized_mobile,
            current_email=locked_user.email,
            current_mobile_number=locked_user.mobile_number,
        )
        if (
            name == locked_user.full_name
            and normalized_email == locked_user.email
            and normalized_mobile == locked_user.mobile_number
        ):
            raise ServiceError("The requested profile details are unchanged.")
        request_record = ProfileChangeRequest(
            tenant_id=locked_user.tenant_id,
            user_id=locked_user.id,
            original_full_name=locked_user.full_name,
            original_email=locked_user.email,
            original_mobile_number=locked_user.mobile_number,
            requested_full_name=name,
            requested_email=normalized_email,
            requested_mobile_number=normalized_mobile,
        )
        db.session.add(request_record)
        db.session.commit()
        return request_record
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("A profile request or account value changed at the same time. Review the current details and try again.") from exc
    except Exception:
        db.session.rollback()
        raise


def decide_profile_change_request(
    *, request_id, admin: User, decision: str, review_note: str | None = None
) -> ProfileChangeRequest:
    """Apply the complete requested snapshot or retain current values."""
    if admin.role != "admin" or admin.status != "active" or decision not in {"approved", "rejected"}:
        raise ServiceError("That profile request decision is not allowed.")
    try:
        item = db.session.scalar(
            select(ProfileChangeRequest)
            .where(ProfileChangeRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if item is None:
            raise ServiceError("Profile change request not found.")
        if item.status != "pending":
            raise ServiceError("This profile request has already been reviewed.")

        # Mobile uniqueness is global, and the existing local database cannot
        # yet carry its declared unique index because of pre-existing duplicate
        # values. Serialize profile approvals across tenants before checking.
        list(db.session.scalars(select(Tenant.id).order_by(Tenant.id).with_for_update()).all())
        user = db.session.scalar(
            select(User)
            .where(User.id == item.user_id, User.tenant_id == item.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None:
            raise ServiceError("The member account is unavailable for review.")
        if decision == "approved":
            _assert_profile_values_available(
                user_id=user.id,
                email=item.requested_email,
                mobile_number=item.requested_mobile_number,
                current_email=user.email,
                current_mobile_number=user.mobile_number,
            )
            user.full_name = item.requested_full_name
            email_changed = user.email != item.requested_email
            user.email = item.requested_email
            user.mobile_number = item.requested_mobile_number
            if email_changed:
                # The next sign-in OTP is sent to the approved address.
                user.email_verified_at = None

        item.status = decision
        item.reviewed_by_id = admin.id
        item.reviewed_at = utcnow()
        item.review_note = clean_text(review_note or "", max_length=500) or None
        db.session.commit()
        return item
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("The profile could not be updated because an account value is already in use.") from exc
    except Exception:
        db.session.rollback()
        raise
