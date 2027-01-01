"""Wallet, deposit and withdrawal request orchestration."""

from __future__ import annotations

import uuid
import json
from datetime import date, datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import (
    DepositReferralCommission, EmailOTPChallenge, Investment, Transaction, User, Wallet,
    WithdrawalAddress, utcnow,
)
from ..constants import (
    ACCOUNT_DEPOSIT_CENTS,
    ACCOUNT_DEPOSIT_ERROR,
    NETWORKS,
    TIERS,
    WITHDRAWAL_FEE_BPS,
    WITHDRAWAL_REQUEST_DAYS,
)
from ..utils import basis_points, mask_wallet_address, utc_today
from . import ledger
from .errors import ServiceError
from .service_fees import credit_withdrawal_fee, verified_withdrawal_fee
from .payments import (
    demo_mode_enabled,
    deposit_address_for,
    validate_destination_address,
    validate_network,
    validate_source_address,
    validate_tx_hash,
    is_local_demo_tx_id,
)
from .referrals import pay_commissions_for_deposit
from .investments import create_account_from_verified_deposit


def _validate_amount(amount_cents: int, *, kind: str) -> None:
    if kind == "deposit":
        if amount_cents < ACCOUNT_DEPOSIT_CENTS:
            raise ServiceError(ACCOUNT_DEPOSIT_ERROR)
        return
    minimum = current_app.config["WITHDRAWAL_MIN_CENTS"]
    if amount_cents < minimum:
        raise ServiceError(f"Minimum amount is ${minimum / 100:,.2f}.")


def _user_wallet(user: User) -> Wallet:
    return ledger.get_wallet_for_update(user_id=user.id, tenant_id=user.tenant_id)


def _withdrawal_intent_context(user: User, intent: dict) -> str:
    payload = {
        "member_id": str(user.id), "tenant_id": str(user.tenant_id),
        "type": intent["bucket"], "amount_cents": int(intent["amount_cents"]),
        "fee_cents": int(intent["fee_cents"]), "net_cents": int(intent["net_cents"]),
        "network": intent["network"], "destination": intent["destination"],
        "request_token": intent["request_token"],
    }
    return "withdrawal-request-v1:" + json.dumps(payload, sort_keys=True, separators=(",", ":"))


def preview_withdrawal_intent(*, user: User, amount_cents: int, bucket: str,
                              request_token: str) -> dict:
    """Validate and display a withdrawal intent without reserving or debiting funds."""
    if bucket not in {"spot", "scheduled"}:
        raise ServiceError("Choose a valid withdrawal type.")
    try:
        uuid.UUID(request_token)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ServiceError("Invalid withdrawal request token.") from exc
    address = db.session.scalar(select(WithdrawalAddress).where(
        WithdrawalAddress.tenant_id == user.tenant_id,
        WithdrawalAddress.user_id == user.id,
        WithdrawalAddress.status == "active",
    ))
    if address is None:
        raise ServiceError("Register and verify a withdrawal address before requesting a withdrawal.")
    network = validate_network(address.network)
    destination = validate_destination_address(address.address, network)
    if bucket == "scheduled":
        if utc_today().day not in WITHDRAWAL_REQUEST_DAYS:
            raise ServiceError("Withdrawal requests open only on the 10th and 25th (UTC).")
        _validate_amount(amount_cents, kind="withdrawal")
    elif amount_cents <= 0:
        raise ServiceError("Withdrawal amount must be positive.")
    earnings = eligible_earnings_summary(user)
    if earnings["withdrawal_review_required"]:
        raise ServiceError("A previous withdrawal requires manual review before new withdrawals can be requested.")
    available = earnings["spot_available_cents" if bucket == "spot" else "scheduled_available_cents"]
    if amount_cents > available:
        raise ServiceError(f"The requested amount exceeds available earnings. Maximum withdrawal now: ${available / 100:,.2f}.")
    fee = basis_points(amount_cents, WITHDRAWAL_FEE_BPS)
    intent = {"bucket": bucket, "amount_cents": amount_cents, "fee_cents": fee,
              "net_cents": amount_cents - fee, "network": network,
              "destination": destination, "request_token": uuid.UUID(request_token).hex}
    intent["context"] = _withdrawal_intent_context(user, intent)
    return intent


def _spot_bonus_bps(user: User) -> int:
    return TIERS[user.tier_code].spot_bonus_bps


def request_deposit(
    *,
    user: User,
    amount_cents: int,
    network: str,
    source_address: str,
    tx_hash: str | None = None,
    transaction_id: str | None = None,
) -> Transaction:
    """Create a pending deposit intent after format validation.

    No balance changes yet: an admin must verify receipt outside the site
    before confirming the request. Browser input cannot mint spendable funds.
    """
    _validate_amount(amount_cents, kind="deposit")
    network = validate_network(network)
    source_address = validate_source_address(source_address, network)

    if tx_hash and transaction_id and tx_hash.strip().casefold() != transaction_id.strip().casefold():
        raise ServiceError("Submit one transaction hash only; the two supplied values differ.")
    submitted_tx_id = (transaction_id or tx_hash or "").strip()
    if not submitted_tx_id or len(submitted_tx_id) > 128:
        raise ServiceError("Enter the blockchain transaction hash.")
    canonical_tx_id = validate_tx_hash(submitted_tx_id, network)
    verification_mode = (
        "local_demo" if is_local_demo_tx_id(canonical_tx_id, network)
        else "manual_external_review"
    )

    # One chain transaction can only be credited once, across all members and tenants.
    duplicate = db.session.scalar(
        select(Transaction).where(
            Transaction.kind == "deposit",
            func.lower(Transaction.external_reference) == canonical_tx_id.casefold(),
        ).limit(1)
    )
    if duplicate:
        raise ServiceError("That blockchain transaction has already been submitted.")

    return _record_deposit_request(
        user=user, amount_cents=amount_cents, network=network, source_address=source_address,
        platform_address=deposit_address_for(network), tx_hash=canonical_tx_id,
        transaction_id=canonical_tx_id, verification_mode=verification_mode,
    )

def _record_deposit_request(
    *, user: User, amount_cents: int, network: str, source_address: str,
    platform_address: str | None, tx_hash: str | None = None,
    transaction_id: str | None = None, verification_mode: str | None = None,
) -> Transaction:
    if verification_mode is None:
        verification_mode = "local_demo" if not platform_address else "manual_external_review"
    details = {
        "network": network,
        "source_address": source_address,
        "platform_address": platform_address,
        "asset": "USDT" if platform_address else None,
        "provider": "manual" if platform_address else "manual-demo",
        "user_transaction_id": transaction_id,
        "requested_amount_cents": amount_cents,
        "verification_mode": verification_mode,
        "verification_status": "not_verified",
    }
    deposit_idempotency_key = (
        f"deposit:{network}:{tx_hash.casefold()}" if tx_hash else None
    )
    request = Transaction(
        tenant_id=user.tenant_id,
        user_id=user.id,
        kind="deposit",
        direction="credit",
        status="pending",
        amount_cents=amount_cents,
        balance_after_cents=None,
        description=f"Deposit via {NETWORKS[network]} awaiting confirmation",
        external_reference=tx_hash,
        idempotency_key=deposit_idempotency_key,
        details=details,
    )
    db.session.add(request)
    try:
        db.session.flush()
        from .referral_sets import snapshot_deposit
        snapshot_deposit(user, request)
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("That blockchain transaction has already been submitted.") from exc
    except Exception:
        db.session.rollback()
        raise
    return request


def demo_confirm_deposit(*, user: User, transaction_id: uuid.UUID) -> Transaction:
    """Simulate a verified provider webhook confirming a deposit.

    This method is deliberately demo-only. In production the equivalent
    mutation must live behind provider signature verification and an
    idempotency check against the provider event id.
    """
    try:
        if not demo_mode_enabled():
            raise ServiceError("Deposit simulation is disabled.", code="demo_disabled")

        request = db.session.scalar(
            select(Transaction).where(
                Transaction.id == transaction_id,
                Transaction.user_id == user.id,
                Transaction.tenant_id == user.tenant_id,
                Transaction.kind == "deposit",
            ).with_for_update().execution_options(populate_existing=True)
        )
        if request is None:
            raise ServiceError("Deposit request not found.", code="not_found")
        if request.status != "pending":
            raise ServiceError("That deposit has already been processed.")
        _validate_amount(request.amount_cents, kind="deposit")

        from .referral_sets import lock_deposit_wallets
        wallet = lock_deposit_wallets(user, request)
        # The provider, not the account owner, is the authority for this state
        # transition in production. DEMO_MODE makes the shortcut explicit.
        request.status = "completed"
        request.settled_at = utcnow()
        request.details = {
            **request.details,
            "confirmed_by": "demo-simulation",
        }
        wallet.available_balance_cents += request.amount_cents
        request.balance_after_cents = wallet.available_balance_cents
        bonus_bps = _spot_bonus_bps(user)
        bonus_cents = basis_points(request.amount_cents, bonus_bps)
        if bonus_cents:
            ledger.credit(
                wallet=wallet,
                amount_cents=bonus_cents,
                kind="return",
                description=f"{bonus_bps / 100:g}% spot bonus",
                details={
                    "credit_type": "deposit_bonus",
                    "deposit_id": str(request.id),
                    "deposit_reference": request.reference,
                    "rate_bps": bonus_bps,
                },
                idempotency_key=f"deposit-bonus:{request.id}",
            )
        create_account_from_verified_deposit(user=user, deposit=request, wallet=wallet)
        pay_commissions_for_deposit(user, request)
        db.session.commit()
        return request
    except Exception:
        db.session.rollback()
        raise

def admin_confirm_deposit(
    *, transaction_id: uuid.UUID, admin_email: str, external_tx_id: str,
    verified_amount_cents: int | None = None,
) -> Transaction:
    """Approve a deposit after an operator reviews the external transfer.

    ``verified_amount_cents`` is the actual USDT amount the operator observed
    in the chain explorer, expressed in USD cents. It drives the deposit
    credit, account principal, spot bonus, and referral commission calculation.
    """
    try:
        request = db.session.scalar(
            select(Transaction).where(Transaction.id == transaction_id).with_for_update().execution_options(populate_existing=True)
        )
        if request is None or request.kind != "deposit":
            raise ServiceError("Deposit request not found.", code="not_found")
        if request.status != "pending":
            raise ServiceError("That deposit has already been processed.")

        request_details = request.details or {}
        network = validate_network(request_details.get("network", ""))
        asset = str(request_details.get("asset") or "USDT").upper()
        if asset != "USDT":
            raise ServiceError("Only USDT deposit requests can be approved.")
        canonical_tx_id = validate_tx_hash(external_tx_id, network)
        submitted = request_details.get("user_transaction_id") or request.external_reference
        if submitted and submitted.casefold() != canonical_tx_id.casefold():
            raise ServiceError("The verified transaction ID must match the submitted deposit ID.")

        duplicate = db.session.scalar(
            select(Transaction).where(
                Transaction.kind == "deposit",
                Transaction.id != request.id,
                func.lower(Transaction.external_reference) == canonical_tx_id.casefold(),
            ).limit(1)
        )
        if duplicate:
            raise ServiceError("That blockchain transaction has already been credited to another request.")

        actual_amount_cents = (
            request.amount_cents if verified_amount_cents is None else int(verified_amount_cents)
        )
        _validate_amount(actual_amount_cents, kind="deposit")
        if actual_amount_cents <= 0:
            raise ServiceError("Enter the actual USDT amount received.")

        requested_amount_cents = int(
            (request.details or {}).get("requested_amount_cents", request.amount_cents)
        )
        request.amount_cents = actual_amount_cents
        request.external_reference = canonical_tx_id

        from .referral_sets import lock_deposit_wallets
        wallet = lock_deposit_wallets(request.user, request)
        wallet.available_balance_cents += actual_amount_cents
        request.balance_after_cents = wallet.available_balance_cents
        request.status = "completed"
        request.settled_at = utcnow()
        local_demo = is_local_demo_tx_id(canonical_tx_id, network)
        request.details = {
            **request.details,
            "requested_amount_cents": requested_amount_cents,
            "verified_amount_cents": actual_amount_cents,
            "verified_asset": (request.details or {}).get("asset") or "USDT",
            "verified_network": network,
            "verified_tx_hash": canonical_tx_id,
            "verification_status": "local_demo_simulated" if local_demo else "operator_reviewed",
            "verification_mode": "local_demo" if local_demo else "manual_external_review",
            "review": "received_and_credited",
            "reviewed_by": f"admin:{admin_email}",
            "reviewed_at": utcnow().isoformat(),
        }
        bonus_bps = _spot_bonus_bps(request.user)
        bonus_cents = basis_points(actual_amount_cents, bonus_bps)
        if bonus_cents:
            ledger.credit(
                wallet=wallet,
                amount_cents=bonus_cents,
                kind="return",
                description=f"{bonus_bps / 100:g}% spot bonus",
                details={
                    "credit_type": "deposit_bonus",
                    "deposit_id": str(request.id),
                    "deposit_reference": request.reference,
                    "rate_bps": bonus_bps,
                },
                idempotency_key=f"deposit-bonus:{request.id}",
            )
        create_account_from_verified_deposit(user=request.user, deposit=request, wallet=wallet)
        pay_commissions_for_deposit(request.user, request)
        db.session.commit()
        return request
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("That blockchain transaction has already been credited to another request.") from exc
    except Exception:
        db.session.rollback()
        raise

def admin_reject_deposit(*, transaction_id: uuid.UUID, admin_email: str) -> Transaction:
    """Reject an uncredited deposit after checking the external transfer."""
    try:
        request = db.session.scalar(
            select(Transaction).where(Transaction.id == transaction_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if request is None or request.kind != "deposit":
            raise ServiceError("Deposit request not found.", code="not_found")
        if request.status != "pending":
            raise ServiceError("That deposit has already been processed.")

        # A pending request with existing accounting evidence needs review.
        # Never reverse or rewrite financial history as part of rejection.
        linked_account = db.session.scalar(
            select(Investment.id).where(Investment.source_deposit_id == request.id).limit(1)
        )
        linked_commission = db.session.scalar(
            select(DepositReferralCommission.id).where(
                DepositReferralCommission.deposit_id == request.id
            ).limit(1)
        )
        linked_credit = db.session.scalar(
            select(Transaction.id).where(
                Transaction.id != request.id,
                (Transaction.idempotency_key == f"deposit-bonus:{request.id}")
                | (Transaction.idempotency_key == f"tier-account-funding:{request.id}")
                | (Transaction.details["deposit_id"].as_string() == str(request.id))
                | (Transaction.details["source_deposit_id"].as_string() == str(request.id)),
            ).limit(1)
        )
        if (request.investment_id is not None or request.balance_after_cents is not None
                or linked_account is not None or linked_commission is not None
                or linked_credit is not None):
            raise ServiceError("Deposit has existing financial records and requires manual review.")

        request.status = "rejected"
        request.settled_at = utcnow()
        request.details = {
            **request.details,
            "review": "rejected",
            "verification_status": "rejected_by_admin",
            "reviewed_by": f"admin:{admin_email}",
            "reviewed_at": utcnow().isoformat(),
        }
        db.session.commit()
        return request
    except Exception:
        db.session.rollback()
        raise


def maximum_gross_withdrawal_cents(available_earnings_cents: int) -> int:
    """Largest gross request that fits inside available earnings."""
    available = max(0, int(available_earnings_cents))
    return available


def request_withdrawal(
    *,
    user: User,
    amount_cents: int,
    account_id: str | None = None,
    include_affiliate: bool = False,
    bucket: str = "scheduled",
    request_token: str | None = None,
    authorization_challenge_id: uuid.UUID | None = None,
    expected_intent_context: str | None = None,
):
    """Reserve either matured spot bonuses or scheduled return and referral earnings.

    Deposit principal is not withdrawable: verified principal is immediately
    allocated to its investment account. The wallet contains credited earnings
    (spot bonuses, daily returns, referral commissions and refunds). The chosen
    gross request must fit inside that balance. The fee is deducted from it. Legacy
    account_id/include_affiliate form fields are accepted but intentionally
    ignored; withdrawal types use separate eligible balances. The destination
    always comes from the member's verified permanent address.
    """
    if bucket not in {"spot", "scheduled"}:
        raise ServiceError("Choose a valid withdrawal type.")
    try:
        _user_wallet(user)
        key = None
        if request_token is not None:
            try:
                token = uuid.UUID(request_token).hex
            except (ValueError, TypeError, AttributeError) as exc:
                raise ServiceError("Invalid withdrawal request token.") from exc
            key = f"withdrawal:{user.id}:{token}"
            existing = ledger.find_by_idempotency_key(tenant_id=user.tenant_id, key=key)
            if existing is not None:
                details = existing.details or {}
                if (existing.user_id != user.id or existing.kind != "withdrawal"
                    or existing.amount_cents != amount_cents or details.get("withdrawal_bucket") != bucket):
                    raise ServiceError("This request token was already used for different withdrawal details.")
                # Preserve loaded fields while releasing this read-only transaction's lock.
                db.session.expunge(existing)
                # A route-level confirmation has already verified and marked its
                # challenge consumed in this transaction. Persist that one-use
                # state even when an idempotent request returns its prior record.
                if authorization_challenge_id is not None:
                    db.session.commit()
                else:
                    db.session.rollback()
                return existing
        address_record = db.session.scalar(
            select(WithdrawalAddress)
            .where(
                WithdrawalAddress.tenant_id == user.tenant_id,
                WithdrawalAddress.user_id == user.id,
                WithdrawalAddress.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if address_record is None:
            raise ServiceError("Register and verify a withdrawal address before requesting a withdrawal.")
        network = validate_network(address_record.network)
        destination_address = validate_destination_address(address_record.address, network)
        if bucket == "scheduled":
            if utc_today().day not in WITHDRAWAL_REQUEST_DAYS:
                raise ServiceError("Withdrawal requests open only on the 10th and 25th (UTC).")
            _validate_amount(amount_cents, kind="withdrawal")
        elif amount_cents <= 0:
            raise ServiceError("Withdrawal amount must be positive.")
        earnings = eligible_earnings_summary(user)
        if earnings["withdrawal_review_required"]:
            raise ServiceError("A previous withdrawal requires manual review before new withdrawals can be requested.")
        available = earnings["spot_available_cents" if bucket == "spot" else "scheduled_available_cents"]
        if amount_cents > available:
            raise ServiceError(
                f"The requested amount exceeds available earnings. "
                f"Maximum withdrawal now: ${available / 100:,.2f}."
            )
        if authorization_challenge_id is not None:
            from .email_otp import _context_digest
            expected_intent = {
                "bucket": bucket, "amount_cents": amount_cents,
                "fee_cents": basis_points(amount_cents, WITHDRAWAL_FEE_BPS),
                "net_cents": amount_cents - basis_points(amount_cents, WITHDRAWAL_FEE_BPS),
                "network": network, "destination": destination_address,
                "request_token": uuid.UUID(request_token).hex if request_token else "",
            }
            current_context = _withdrawal_intent_context(user, expected_intent)
            if expected_intent_context != current_context:
                raise ServiceError("Withdrawal details or eligibility changed. Start a new verification request.")
            challenge = db.session.scalar(select(EmailOTPChallenge).where(
                EmailOTPChallenge.id == authorization_challenge_id,
                EmailOTPChallenge.user_id == user.id,
                EmailOTPChallenge.tenant_id == user.tenant_id,
                EmailOTPChallenge.purpose == "withdrawal",
                EmailOTPChallenge.context_kind == "withdrawal_request",
                EmailOTPChallenge.consumed_at.is_not(None),
                EmailOTPChallenge.invalidated_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True))
            if challenge is None or not __import__("hmac").compare_digest(
                challenge.context_digest or "", _context_digest("withdrawal_request", current_context) or ""
            ):
                raise ServiceError("Withdrawal verification is no longer valid. Request a new code.")
        return _reserve_withdrawal(
            user=user, amount_cents=amount_cents, network=network,
            destination_address=destination_address, account_id=None, idempotency_key=key,
            allocation={"earnings_debit_cents": amount_cents, "withdrawal_bucket": bucket},
        )
    except Exception:
        db.session.rollback()
        raise


def _reserve_withdrawal(*, user: User, amount_cents: int, network: str,
                        destination_address: str, idempotency_key: str | None = None,
                        account_id=None, allocation=None):
    if amount_cents <= 0:
        raise ServiceError("Withdrawal amount must be positive.")
    fee_cents = basis_points(amount_cents, WITHDRAWAL_FEE_BPS)
    debit_cents = amount_cents
    net_cents = amount_cents - fee_cents
    network = validate_network(network)
    destination_address = validate_destination_address(destination_address, network)
    try:
        wallet = _user_wallet(user)
        request = ledger.reserve_pending_withdrawal(
            wallet=wallet,
            amount_cents=debit_cents,
            description=(
                f"{'Spot bonus' if (allocation or {}).get('withdrawal_bucket') == 'spot' else 'Returns and referral'} "
                f"withdrawal to {mask_wallet_address(destination_address)}"
            ),
            details={
                "network": network,
                "destination_address": destination_address,
                **(allocation or {}),
                "requested_gross_cents": amount_cents,
                "requested_net_cents": net_cents,
                "service_fee_cents": fee_cents,
                "service_fee_bps": WITHDRAWAL_FEE_BPS,
                "review": "pending",
                "provider": "manual",
            },
        )
        request.investment_id = account_id
        request.idempotency_key = idempotency_key
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def _get_pending_withdrawal(user: User, transaction_id: uuid.UUID) -> Transaction:
    request = db.session.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.user_id == user.id,
            Transaction.tenant_id == user.tenant_id,
            Transaction.kind == "withdrawal",
        )
    )
    if request is None:
        raise ServiceError("Withdrawal request not found.", code="not_found")
    if request.status != "pending":
        raise ServiceError("That withdrawal has already been processed.")
    return request


def demo_approve_withdrawal(*, user: User, transaction_id: uuid.UUID) -> Transaction:
    """Simulate an operator/provider completing a payout.

    The reserved amount already left available cash. Approval only clears the
    pending hold and records completion.
    """
    if not demo_mode_enabled():
        raise ServiceError("Withdrawal simulation is disabled.", code="demo_disabled")

    request = _get_pending_withdrawal(user, transaction_id)
    wallet = _user_wallet(user)
    if wallet.pending_withdrawal_cents < request.amount_cents:
        raise ServiceError("The pending withdrawal balance is inconsistent.")
    wallet.pending_withdrawal_cents -= request.amount_cents
    request.status = "completed"
    request.settled_at = utcnow()
    request.details = {**request.details, "review": "approved", "approved_by": "demo-simulation"}
    try:
        credit_withdrawal_fee(request)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def admin_confirm_withdrawal(
    *, transaction_id: uuid.UUID, external_tx_id: str, admin_email: str
) -> Transaction:
    """Record a payout after an admin has sent it outside the application."""
    try:
        external_tx_id = external_tx_id.strip()
        if not external_tx_id:
            raise ServiceError("External transaction ID is required.")
        request = db.session.scalar(
            select(Transaction).where(Transaction.id == transaction_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if request is None or request.kind != "withdrawal":
            raise ServiceError("Withdrawal request not found.", code="not_found")
        if request.status != "pending":
            raise ServiceError("That withdrawal has already been processed.")
        _, net = verified_withdrawal_fee(request)
        wallet = _user_wallet(request.user)
        if wallet.pending_withdrawal_cents < request.amount_cents:
            raise ServiceError("The pending withdrawal balance is inconsistent.")
        wallet.pending_withdrawal_cents -= request.amount_cents
        request.balance_after_cents = wallet.available_balance_cents
        request.status = "completed"
        request.settled_at = utcnow()
        request.external_reference = external_tx_id
        request.details = {
            **request.details,
            "external_transaction_id": external_tx_id,
            "sent_net_cents": net,
            "review": "sent_and_confirmed",
            "reviewed_by": f"admin:{admin_email}",
        }
        credit_withdrawal_fee(request)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def demo_reject_withdrawal(*, user: User, transaction_id: uuid.UUID) -> Transaction:
    """Reject a pending withdrawal and return the reserved funds."""
    if not demo_mode_enabled():
        raise ServiceError("Withdrawal simulation is disabled.", code="demo_disabled")

    request = _get_pending_withdrawal(user, transaction_id)
    wallet = _user_wallet(user)
    if wallet.pending_withdrawal_cents < request.amount_cents:
        raise ServiceError("The pending withdrawal balance is inconsistent.")

    wallet.pending_withdrawal_cents -= request.amount_cents
    request.status = "rejected"
    request.settled_at = utcnow()
    request.details = {**request.details, "review": "rejected", "reviewed_by": "demo-simulation"}
    ledger.credit(
        wallet=wallet,
        amount_cents=request.amount_cents,
        kind="withdrawal_refund",
        description=f"Refund for withdrawal {request.reference}",
        details={"original_transaction": request.reference, "reason": "request rejected"},
        idempotency_key=f"withdrawal-refund:{request.id}",
    )
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def admin_reject_withdrawal(
    *, transaction_id: uuid.UUID, admin_email: str
) -> Transaction:
    """Reject a payout request and release the reserved funds to its owner."""
    try:
        request = db.session.scalar(
            select(Transaction).where(Transaction.id == transaction_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if request is None or request.kind != "withdrawal":
            raise ServiceError("Withdrawal request not found.", code="not_found")
        if request.status != "pending":
            raise ServiceError("That withdrawal has already been processed.")

        wallet = _user_wallet(request.user)
        if wallet.pending_withdrawal_cents < request.amount_cents:
            raise ServiceError("The pending withdrawal balance is inconsistent.")
        wallet.pending_withdrawal_cents -= request.amount_cents
        request.status = "rejected"
        request.settled_at = utcnow()
        request.details = {
            **request.details,
            "review": "rejected",
            "verification_status": "rejected_by_admin",
            "reviewed_by": f"admin:{admin_email}",
            "reviewed_at": utcnow().isoformat(),
        }
        ledger.credit(
            wallet=wallet,
            amount_cents=request.amount_cents,
            kind="withdrawal_refund",
            description=f"Refund for withdrawal {request.reference}",
            details={"original_transaction": request.reference, "reason": "request rejected"},
            idempotency_key=f"withdrawal-refund:{request.id}",
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def credit_due_deposit_growth(
    *, user: User, as_of: date | None = None
) -> dict[str, int]:
    """Compatibility wrapper that posts due daily credits through the investment service."""
    from .investments import credit_due_returns

    result = credit_due_returns(tenant_id=user.tenant_id, user_id=user.id, as_of=as_of)
    return {"credited_days": result.credited_count, "credited_cents": result.credited_cents}



def _utc_timestamp(value: datetime) -> datetime:
    """Database timestamps may be naive UTC on SQLite."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def historical_return_links(*, user: User | None) -> tuple[set, set]:
    """Partition linked transaction IDs into verified and review sets.

    Scope by ledger owner first. Do not filter out conflicting accruals before
    checking the entire group. Only global finance passes user=None.
    """
    from itertools import groupby
    from .investment_returns import _validate_credit_evidence
    from ..models import InvestmentReturnAccrual as Accrual, InvestmentReturnSettlement

    query = (
        select(Accrual, Transaction, Investment,
               User.tenant_id, InvestmentReturnSettlement.id)
        .select_from(Accrual)
        .join(Transaction, Transaction.id == Accrual.historical_transaction_id)
        .outerjoin(Investment, Investment.id == Accrual.investment_id)
        .outerjoin(User, User.id == Transaction.user_id)
        .outerjoin(InvestmentReturnSettlement, InvestmentReturnSettlement.transaction_id == Transaction.id)
        .order_by(Transaction.id, Accrual.period_index)
    )
    if user is not None:
        query = query.where(Transaction.user_id == user.id, Transaction.tenant_id == user.tenant_id)
    valid, review = set(), set()
    for tx_id, group in groupby(db.session.execute(query), key=lambda row: row[1].id):
        rows = list(group)
        tx = rows[0][1]
        details = tx.details if tx.details is not None else {}
        periods = [row[0] for row in rows]
        matches = (
            tx.kind == "return" and tx.direction == "credit" and tx.status == "completed"
            and tx.settled_at is not None and tx.amount_cents > 0
            and isinstance(details, dict)
            and details.get("credit_type") in (None, "daily_deposit_growth")
            and not details.get("settlement_id")
            and (len(rows) == 1 or details.get("credit_type") is None)
            and all(
                investment is not None and period.investment_id == tx.investment_id
                and investment.user_id == tx.user_id
                and period.tenant_id == investment.tenant_id == tx.tenant_id == actual_tenant
                and settlement is None and period.settlement_id is None
                and _utc_timestamp(period.period_ended_at) <= _utc_timestamp(tx.settled_at)
                for period, _, investment, actual_tenant, settlement in rows
            )
            and all(a.period_index + 1 == b.period_index
                    and a.period_ended_at == b.period_started_at
                    for a, b in zip(periods, periods[1:]))
            and sum(period.amount_cents for period in periods) == tx.amount_cents
        )
        # Multiple periods require the original monthly evidence. Also
        # recheck period metadata when present on a single linked credit.
        if matches and (len(rows) > 1 or any(key in details for key in (
            "month_number", "scheduled_on", "period_started_at", "eligible_at", "earning_date",
        ))):
            by_index = {period.period_index: period for period in periods}
            try:
                _validate_credit_evidence(tx, list(by_index), by_index, rows[0][2])
            except (ServiceError, TypeError, ValueError, OverflowError):
                matches = False
        (valid if matches else review).add(tx_id)
    return valid, review


def eligible_earnings_summary(user: User) -> dict[str, int]:
    """Separate eligible earnings without assigning stages to historical withdrawals."""
    transactions = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id, Transaction.user_id == user.id,
        ).order_by(Transaction.created_at, Transaction.id)
    ).all()
    deposit_times = {}
    for tx in transactions:
        details = tx.details if isinstance(tx.details, dict) else {}
        verified = details.get("verification_status") == "operator_reviewed"
        # Synthetic demo approvals are accepted only when demo mode is enabled.
        if demo_mode_enabled():
            verified = (verified or details.get("verification_status") == "local_demo_simulated"
                        or details.get("confirmed_by") == "demo-simulation")
        if (tx.kind == "deposit" and tx.direction == "credit" and tx.status == "completed"
                and verified and tx.settled_at is not None):
            deposit_times[str(tx.id)] = tx.settled_at
    now = _utc_timestamp(utcnow())
    historical_returns, disputed = historical_return_links(user=user)
    spot_total = vested_spot = daily_returns = referral = 0
    spot_used = scheduled_used = completed_withdrawals = pending_withdrawals = 0
    review_required = False
    for tx in transactions:
        if tx.id in disputed and tx.kind in ("return", "referral"):
            continue  # Never fall back to a label on a conflicting historical link.
        details = tx.details or {}
        if tx.kind == "return" and tx.direction == "credit" and tx.status == "completed":
            if details.get("credit_type") == "deposit_bonus":
                spot_total += tx.amount_cents
                credited_at = deposit_times.get(str(details.get("deposit_id")))
                if credited_at and _utc_timestamp(credited_at) + timedelta(hours=24) <= now:
                    vested_spot += tx.amount_cents
            elif details.get("credit_type") == "daily_deposit_growth" or tx.id in historical_returns:
                daily_returns += tx.amount_cents
        elif tx.kind == "referral" and tx.direction == "credit" and tx.status == "completed":
            try:
                level = int(details.get("level", 0) or 0)
            except (TypeError, ValueError):
                level = 0
            if 1 <= level <= 5:
                referral += tx.amount_cents
        elif tx.kind == "withdrawal" and tx.direction == "debit" and tx.status in {"completed", "pending"}:
            if tx.status == "completed":
                completed_withdrawals += tx.amount_cents
            else:
                pending_withdrawals += tx.amount_cents
            bucket = details.get("withdrawal_bucket")
            if bucket == "spot":
                from_spot = tx.amount_cents
            elif bucket == "scheduled":
                from_spot = 0
            else:
                # Unknown stages cannot safely be assigned to either balance.
                review_required = True
                continue
            spot_used += from_spot
            scheduled_used += tx.amount_cents - from_spot

    wallet = db.session.scalar(
        select(Wallet).where(Wallet.user_id == user.id, Wallet.tenant_id == user.tenant_id)
    )
    balance = max(0, int(wallet.available_balance_cents)) if wallet else 0
    spot_available = min(balance, max(0, vested_spot - spot_used))
    scheduled_available = min(
        max(0, balance - spot_available), max(0, daily_returns + referral - scheduled_used)
    )
    if review_required:
        spot_available = scheduled_available = 0
    scheduled_requestable = (scheduled_available if utc_today().day in WITHDRAWAL_REQUEST_DAYS
        and scheduled_available >= current_app.config["WITHDRAWAL_MIN_CENTS"] else 0)
    return {
        "spot_bonus_cents": spot_total,
        "spot_available_cents": spot_available,
        "spot_locked_cents": max(0, spot_total - max(vested_spot, spot_used)),
        "daily_return_earned_cents": daily_returns,
        "referral_commission_cents": referral,
        "scheduled_available_cents": scheduled_available,
        "scheduled_requestable_cents": scheduled_requestable,
        "requestable_cents": spot_available + scheduled_requestable,
        "completed_withdrawal_debit_cents": completed_withdrawals,
        "pending_withdrawal_cents": pending_withdrawals,
        "withdrawal_review_required": review_required,
        "net_earnings_cents": max(0, spot_total + daily_returns + referral - completed_withdrawals),
        "available_earnings_cents": spot_available + scheduled_available,
    }


def completed_reporting_transactions(user: User) -> list[Transaction]:
    """Load only the member ledger categories used for financial reporting."""
    return list(db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.status == "completed",
            Transaction.kind.in_(("deposit", "withdrawal", "return", "referral")),
        )
    ))


def wallet_totals(user: User) -> dict[str, int]:
    totals, _ = wallet_totals_and_transactions(user)
    return totals


def wallet_totals_and_transactions(user: User) -> tuple[dict[str, int], list[Transaction]]:
    """Share completed rows with earnings reporting within one read."""
    wallet = db.session.scalar(
        select(Wallet).where(Wallet.user_id == user.id, Wallet.tenant_id == user.tenant_id)
    )
    if wallet is None:  # pragma: no cover - invariant guard
        raise ServiceError("Wallet not found.", code="wallet_missing")

    transactions = completed_reporting_transactions(user)
    lifetime_deposits = sum(
        t.amount_cents for t in transactions if t.kind == "deposit" and t.direction == "credit"
    )
    lifetime_withdrawals = sum(
        t.amount_cents
        for t in transactions
        if t.kind == "withdrawal" and t.direction == "debit"
    )
    return {
        "available_cents": wallet.available_balance_cents,
        "pending_cents": wallet.pending_withdrawal_cents,
        "lifetime_deposits_cents": lifetime_deposits,
        "lifetime_withdrawals_cents": lifetime_withdrawals,
    }, transactions
