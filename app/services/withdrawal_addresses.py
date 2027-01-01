"""Verified permanent withdrawal destination lifecycle."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import (
    EmailOTPChallenge,
    Tenant,
    User,
    WithdrawalAddress,
    WithdrawalAddressChangeRequest,
)
from ..services.email_otp import OTPError, issue_challenge
from ..services.errors import ServiceError
from ..services.payments import validate_destination_address, validate_network
from ..utils import clean_text, utcnow


def _validated_pair(network: str, address: str) -> tuple[str, str]:
    checked_network = validate_network(network)
    checked_address = validate_destination_address(address, checked_network)
    return checked_network, checked_address


def _context(operation: str, network: str, address: str) -> str:
    return f"withdrawal-address-v1:{operation}:{network}:{address}"


def active_withdrawal_address(user: User) -> WithdrawalAddress | None:
    return db.session.scalar(
        select(WithdrawalAddress).where(
            WithdrawalAddress.tenant_id == user.tenant_id,
            WithdrawalAddress.user_id == user.id,
            WithdrawalAddress.status == "active",
        )
    )


def begin_address_verification(
    *, user: User, operation: str, network: str, address: str
) -> tuple[EmailOTPChallenge, str]:
    """Validate and send a purpose/context-bound OTP without activating anything."""
    if operation not in {"register", "change"}:
        raise ServiceError("That withdrawal address action is not valid.")
    if user.email_verified_at is None:
        raise ServiceError("Verify your email address before registering a withdrawal destination.")
    network, address = _validated_pair(network, address)
    current = active_withdrawal_address(user)
    if operation == "register" and current is not None:
        raise ServiceError("A withdrawal address is already registered. Request a change instead.")
    if operation == "change" and current is None:
        raise ServiceError("Register and verify a withdrawal address first.")
    if current and operation == "change" and (current.network, current.address) == (network, address):
        raise ServiceError("The proposed destination matches your active address.")
    if operation == "change" and db.session.scalar(
        select(WithdrawalAddressChangeRequest.id).where(
            WithdrawalAddressChangeRequest.tenant_id == user.tenant_id,
            WithdrawalAddressChangeRequest.user_id == user.id,
            WithdrawalAddressChangeRequest.status == "pending",
        )
    ):
        raise ServiceError("You already have an address change request awaiting administrator review.")
    context = _context(operation, network, address)
    try:
        challenge = issue_challenge(user, "withdrawal", context=context, context_kind="withdrawal_address")
    except OTPError as exc:
        raise ServiceError(str(exc)) from exc
    return challenge, context


def complete_address_verification(
    *, user: User, operation: str, network: str, address: str, challenge_id
) -> WithdrawalAddress | WithdrawalAddressChangeRequest:
    """Activate initial address or create a pending change after verified OTP."""
    network, address = _validated_pair(network, address)
    try:
        locked_user = db.session.scalar(
            select(User)
            .where(User.id == user.id, User.tenant_id == user.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None or locked_user.status != "active":
            raise ServiceError("This member account is not available for address changes.")
        challenge = db.session.scalar(
            select(EmailOTPChallenge).where(
                EmailOTPChallenge.id == challenge_id,
                EmailOTPChallenge.user_id == locked_user.id,
                EmailOTPChallenge.tenant_id == locked_user.tenant_id,
                EmailOTPChallenge.purpose == "withdrawal",
                EmailOTPChallenge.consumed_at.is_not(None),
                EmailOTPChallenge.invalidated_at.is_(None),
            )
        )
        if challenge is None:
            raise ServiceError("The email verification could not be confirmed. Request a new code.")

        current = db.session.scalar(
            select(WithdrawalAddress)
            .where(
                WithdrawalAddress.tenant_id == locked_user.tenant_id,
                WithdrawalAddress.user_id == locked_user.id,
                WithdrawalAddress.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation == "register":
            if current is not None:
                raise ServiceError("A withdrawal address was registered while verification was in progress.")
            record = WithdrawalAddress(
                tenant_id=locked_user.tenant_id,
                user_id=locked_user.id,
                network=network,
                address=address,
                status="active",
                verified_at=utcnow(),
                verification_challenge_id=challenge.id,
            )
            db.session.add(record)
        elif operation == "change":
            if current is None:
                raise ServiceError("The active withdrawal address is no longer available.")
            pending = db.session.scalar(
                select(WithdrawalAddressChangeRequest.id).where(
                    WithdrawalAddressChangeRequest.tenant_id == locked_user.tenant_id,
                    WithdrawalAddressChangeRequest.user_id == locked_user.id,
                    WithdrawalAddressChangeRequest.status == "pending",
                )
            )
            if pending:
                raise ServiceError("An address change request is already awaiting review.")
            record = WithdrawalAddressChangeRequest(
                tenant_id=locked_user.tenant_id,
                user_id=locked_user.id,
                current_network=current.network,
                current_address=current.address,
                proposed_network=network,
                proposed_address=address,
                otp_verified_at=utcnow(),
                otp_challenge_id=challenge.id,
            )
            db.session.add(record)
        else:
            raise ServiceError("That withdrawal address action is not valid.")
        db.session.commit()
        return record
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("The address request changed concurrently. Refresh and try again.") from exc
    except Exception:
        db.session.rollback()
        raise


def decide_address_change(
    *, request_id, admin: User, decision: str, rejection_reason: str | None = None
) -> WithdrawalAddressChangeRequest:
    if admin.role != "admin" or admin.status != "active":
        raise ServiceError("Administrator access is required.")
    if decision not in {"approved", "rejected"}:
        raise ServiceError("Choose an approval or rejection decision.")
    reason = clean_text(rejection_reason or "", max_length=500)
    if decision == "rejected" and not reason:
        raise ServiceError("Enter a reason when rejecting an address change.")

    try:
        item = db.session.scalar(
            select(WithdrawalAddressChangeRequest)
            .where(WithdrawalAddressChangeRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if item is None:
            raise ServiceError("Address change request not found.")
        if item.status != "pending":
            raise ServiceError("This address change request has already been reviewed.")
        user = db.session.scalar(
            select(User)
            .where(User.id == item.user_id, User.tenant_id == item.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = db.session.scalar(
            select(WithdrawalAddress)
            .where(
                WithdrawalAddress.tenant_id == item.tenant_id,
                WithdrawalAddress.user_id == item.user_id,
                WithdrawalAddress.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None or current is None:
            raise ServiceError("The member's active withdrawal address is unavailable.")
        if (current.network, current.address) != (item.current_network, item.current_address):
            raise ServiceError("The active address changed since this request was submitted; manual review is required.")
        if decision == "approved":
            current.network = item.proposed_network
            current.address = item.proposed_address
            current.verified_at = item.otp_verified_at
            current.verification_challenge_id = item.otp_challenge_id
        item.status = decision
        item.reviewed_by_id = admin.id
        item.reviewed_at = utcnow()
        item.rejection_reason = reason if decision == "rejected" else None
        db.session.commit()
        return item
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("The address decision could not be saved. Refresh and review the request again.") from exc
    except Exception:
        db.session.rollback()
        raise
