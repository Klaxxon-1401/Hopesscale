"""Wallet, deposit and withdrawal request orchestration."""

from __future__ import annotations

import uuid
from datetime import date

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import Investment, Transaction, User, Wallet, utcnow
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
    if not demo_mode_enabled():
        raise ServiceError("Deposit simulation is disabled.", code="demo_disabled")

    request = db.session.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.user_id == user.id,
            Transaction.tenant_id == user.tenant_id,
            Transaction.kind == "deposit",
        )
    )
    if request is None:
        raise ServiceError("Deposit request not found.", code="not_found")
    if request.status != "pending":
        raise ServiceError("That deposit has already been processed.")
    _validate_amount(request.amount_cents, kind="deposit")

    wallet = _user_wallet(user)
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
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def admin_confirm_deposit(
    *, transaction_id: uuid.UUID, admin_email: str, external_tx_id: str,
    verified_amount_cents: int | None = None,
) -> Transaction:
    """Approve a deposit after an operator reviews the external transfer.

    ``verified_amount_cents`` is the actual USDT amount the operator observed
    in the chain explorer, expressed in USD cents. It drives the deposit
    credit, account principal, spot bonus, and referral commission calculation.
    """
    request = db.session.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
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

    wallet = _user_wallet(request.user)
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
    try:
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise ServiceError("That blockchain transaction has already been credited to another request.") from exc
    except Exception:
        db.session.rollback()
        raise
    return request


def admin_reject_deposit(*, transaction_id: uuid.UUID, admin_email: str) -> Transaction:
    """Reject a deposit request after checking the external transfer."""
    request = db.session.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
    )
    if request is None or request.kind != "deposit":
        raise ServiceError("Deposit request not found.", code="not_found")
    if request.status != "pending":
        raise ServiceError("That deposit has already been processed.")
    request.status = "rejected"
    request.settled_at = utcnow()
    request.details = {
        **request.details,
        "review": "rejected",
        "verification_status": "rejected_by_admin",
        "reviewed_by": f"admin:{admin_email}",
        "reviewed_at": utcnow().isoformat(),
    }
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def maximum_net_withdrawal_cents(available_earnings_cents: int) -> int:
    """Largest net payout whose 1% fee also fits inside available earnings."""
    available = max(0, int(available_earnings_cents))
    net = (available * 10_000) // (10_000 + WITHDRAWAL_FEE_BPS)
    while net > 0 and net + basis_points(net, WITHDRAWAL_FEE_BPS) > available:
        net -= 1
    while net + 1 + basis_points(net + 1, WITHDRAWAL_FEE_BPS) <= available:
        net += 1
    return net


def request_withdrawal(
    *,
    user: User,
    amount_cents: int,
    network: str,
    destination_address: str,
    account_id: str | None = None,
    include_affiliate: bool = False,
):
    """Reserve any available earned wallet balance on the 10th or 25th.

    Deposit principal is not withdrawable: verified principal is immediately
    allocated to its investment account. The wallet contains credited earnings
    (spot bonuses, daily returns, referral commissions and refunds). The chosen
    net amount plus the 1% service fee must fit inside that balance. Legacy
    account_id/include_affiliate form fields are accepted but intentionally
    ignored; withdrawals now use one combined earnings balance.
    """
    if utc_today().day not in WITHDRAWAL_REQUEST_DAYS:
        raise ServiceError("Withdrawal requests open only on the 10th and 25th (UTC).")
    _validate_amount(amount_cents, kind="withdrawal")
    wallet = _user_wallet(user)
    eligible_balance = eligible_earnings_summary(user)["available_earnings_cents"]
    fee_cents = basis_points(amount_cents, WITHDRAWAL_FEE_BPS)
    total_debit_cents = amount_cents + fee_cents
    if total_debit_cents > eligible_balance:
        maximum = maximum_net_withdrawal_cents(eligible_balance)
        raise ServiceError(
            f"The requested amount plus the 1% fee exceeds available earnings. "
            f"Maximum net withdrawal now: ${maximum / 100:,.2f}."
        )
    return _reserve_withdrawal(
        user=user,
        amount_cents=amount_cents,
        network=network,
        destination_address=destination_address,
        account_id=None,
        allocation={"earnings_debit_cents": total_debit_cents},
    )

def _reserve_withdrawal(*, user: User, amount_cents: int, network: str,
                        destination_address: str, idempotency_key: str | None = None,
                        account_id=None, allocation=None):
    _validate_amount(amount_cents, kind="withdrawal")
    fee_cents = basis_points(amount_cents, WITHDRAWAL_FEE_BPS)
    debit_cents = amount_cents + fee_cents
    network = validate_network(network)
    destination_address = validate_destination_address(destination_address, network)
    wallet = _user_wallet(user)
    request = ledger.reserve_pending_withdrawal(
        wallet=wallet,
        amount_cents=debit_cents,
        description=f"Withdrawal to {mask_wallet_address(destination_address)}",
        details={
            "network": network,
            "destination_address": destination_address,
            **(allocation or {}),
            "requested_net_cents": amount_cents,
            "service_fee_cents": fee_cents,
            "service_fee_bps": WITHDRAWAL_FEE_BPS,
            "review": "pending",
            "provider": "manual",
        },
    )
    request.investment_id = account_id
    request.idempotency_key = idempotency_key
    try:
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
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def admin_confirm_withdrawal(
    *, transaction_id: uuid.UUID, external_tx_id: str, admin_email: str
) -> Transaction:
    """Record a payout after an admin has sent it outside the application."""
    external_tx_id = external_tx_id.strip()
    if not external_tx_id:
        raise ServiceError("External transaction ID is required.")

    request = db.session.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
    )
    if request is None or request.kind != "withdrawal":
        raise ServiceError("Withdrawal request not found.", code="not_found")
    if request.status != "pending":
        raise ServiceError("That withdrawal has already been processed.")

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
        "sent_net_cents": request.details.get("requested_net_cents", request.amount_cents),
        "review": "sent_and_confirmed",
        "reviewed_by": f"admin:{admin_email}",
    }
    try:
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
    request = db.session.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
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
    try:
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



def eligible_earnings_summary(user: User) -> dict[str, int]:
    """Calculate posted earnings using Dashboard's eligible credit categories.

    Principal and legacy monthly position distributions are excluded. Pending
    withdrawals reduce spendable funds, but not net earnings until completed.
    """
    transactions = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
        )
    ).all()
    spot_bonus = daily_returns = referral = completed_withdrawals = pending_withdrawals = 0
    for tx in transactions:
        details = tx.details or {}
        if tx.kind == "return" and tx.status == "completed":
            credit_type = details.get("credit_type")
            if credit_type == "deposit_bonus":
                spot_bonus += int(tx.amount_cents)
            elif credit_type == "daily_deposit_growth":
                daily_returns += int(tx.amount_cents)
        elif tx.kind == "referral" and tx.status == "completed":
            try:
                level = int(details.get("level", 0) or 0)
            except (TypeError, ValueError):
                level = 0
            if 1 <= level <= 5:
                referral += int(tx.amount_cents)
        elif tx.kind == "withdrawal" and tx.direction == "debit":
            if tx.status == "completed":
                completed_withdrawals += int(tx.amount_cents)
            elif tx.status == "pending":
                pending_withdrawals += int(tx.amount_cents)

    net_earnings = max(0, spot_bonus + daily_returns + referral - completed_withdrawals)
    wallet = db.session.scalar(
        select(Wallet).where(Wallet.user_id == user.id, Wallet.tenant_id == user.tenant_id)
    )
    ledger_available = max(0, int(wallet.available_balance_cents)) if wallet else 0
    spendable = min(ledger_available, max(0, net_earnings - pending_withdrawals))
    return {
        "spot_bonus_cents": spot_bonus,
        "daily_return_earned_cents": daily_returns,
        "referral_commission_cents": referral,
        "completed_withdrawal_debit_cents": completed_withdrawals,
        "pending_withdrawal_cents": pending_withdrawals,
        "net_earnings_cents": net_earnings,
        "available_earnings_cents": spendable,
    }


def wallet_totals(user: User) -> dict[str, int]:
    """Return wallet headline figures from one consistent query set."""
    wallet = db.session.scalar(
        select(Wallet).where(Wallet.user_id == user.id, Wallet.tenant_id == user.tenant_id)
    )
    if wallet is None:  # pragma: no cover - invariant guard
        raise ServiceError("Wallet not found.", code="wallet_missing")

    transactions = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.status == "completed",
        )
    ).all()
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
    }
