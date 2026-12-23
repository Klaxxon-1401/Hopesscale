"""Wallet, deposit and withdrawal request orchestration."""

from __future__ import annotations

import uuid
from datetime import date

from flask import current_app
from sqlalchemy import select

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
)
from .referrals import pay_commissions_for_deposit
from .investments import create_account_from_verified_deposit, payout_accrual_for_investment


def _validate_amount(amount_cents: int, *, kind: str) -> None:
    if kind == "deposit":
        if amount_cents != ACCOUNT_DEPOSIT_CENTS:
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
    tx_hash = validate_tx_hash(tx_hash)

    transaction_id = (transaction_id or tx_hash or "").strip()
    if not transaction_id or len(transaction_id) > 128:
        raise ServiceError("Enter a transaction ID of up to 128 characters.")
    tx_hash = tx_hash or transaction_id
    if tx_hash:
        duplicate = db.session.scalar(
            select(Transaction).where(
                Transaction.tenant_id == user.tenant_id,
                Transaction.external_reference == tx_hash,
                Transaction.kind == "deposit",
            )
        )
        if duplicate:
            raise ServiceError("That transaction hash has already been submitted.")

    return _record_deposit_request(
        user=user, amount_cents=amount_cents, network=network, source_address=source_address,
        platform_address=deposit_address_for(network), tx_hash=tx_hash,
        transaction_id=transaction_id,
    )


def _record_deposit_request(
    *, user: User, amount_cents: int, network: str, source_address: str,
    platform_address: str | None, tx_hash: str | None = None,
    transaction_id: str | None = None,
) -> Transaction:
    details = {
        "network": network,
        "source_address": source_address,
        "platform_address": platform_address,
        "asset": "USDT" if platform_address else None,
        "provider": "manual" if platform_address else "manual-demo",
        "user_transaction_id": transaction_id,
    }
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
        details=details,
    )
    db.session.add(request)
    try:
        db.session.commit()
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


def admin_confirm_deposit(*, transaction_id: uuid.UUID, admin_email: str, external_tx_id: str) -> Transaction:
    """Record an operator-verified deposit and credit its owner's wallet.

    Operations verifies the external transfer before calling this method. The
    pending request itself becomes the completed ledger credit, so retries
    cannot credit the same request twice.
    """
    request = db.session.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
    )
    if request is None or request.kind != "deposit":
        raise ServiceError("Deposit request not found.", code="not_found")
    if request.status != "pending":
        raise ServiceError("That deposit has already been processed.")
    _validate_amount(request.amount_cents, kind="deposit")
    external_tx_id = external_tx_id.strip()
    if not external_tx_id or len(external_tx_id) > 128:
        raise ServiceError("Enter the verified deposit transaction ID (up to 128 characters).")
    submitted = request.details.get("user_transaction_id") or request.external_reference
    if submitted and submitted != external_tx_id:
        raise ServiceError("The verified transaction ID must match the submitted deposit ID.")
    request.external_reference = external_tx_id

    wallet = _user_wallet(request.user)
    wallet.available_balance_cents += request.amount_cents
    request.balance_after_cents = wallet.available_balance_cents
    request.status = "completed"
    request.settled_at = utcnow()
    request.details = {
        **request.details,
        "review": "received_and_credited",
        "reviewed_by": f"admin:{admin_email}",
    }
    bonus_bps = _spot_bonus_bps(request.user)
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
    create_account_from_verified_deposit(user=request.user, deposit=request, wallet=wallet)
    pay_commissions_for_deposit(request.user, request)
    try:
        db.session.commit()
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
        "reviewed_by": f"admin:{admin_email}",
    }
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return request


def withdrawal_sources(user: User):
    """Separate scheduled account payouts from spot/referral credits.

    Daily progress is calculated from the next scheduled installment and is
    display-only. The actual payout is credited once on the 10th or 25th.
    """
    accounts = db.session.scalars(select(Investment).where(
        Investment.user_id == user.id, Investment.tenant_id == user.tenant_id,
        Investment.source_deposit_id.is_not(None),
    ).order_by(Investment.created_at)).all()
    sources = {}
    for account in accounts:
        progress = payout_accrual_for_investment(account)
        sources[str(account.id)] = {
            "id": str(account.id),
            "daily": int(progress["accrued_cents"] or 0),
            "required": int(progress["target_cents"] or 0),
            "daily_rate": int(progress["daily_rate_cents"] or 0),
            "due_on": progress["due_on"],
            "payout_limit": (account.monthly_return_cents + 1) // 2,
            "available": 0,
        }

    # Spot bonuses, referral commissions and legacy daily credits form the
    # separate commission/bonus pool. Only scheduled installments count
    # toward an account's 6,500 INR payout allowance.
    commission_pool = 0
    entries = db.session.scalars(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.tenant_id == user.tenant_id,
        Transaction.kind.in_(("return", "referral", "withdrawal")),
        Transaction.status.in_(("pending", "completed")),
    ))
    for tx in entries:
        details = tx.details or {}
        if tx.kind == "withdrawal":
            commission_pool -= int(details.get("affiliate_debit_cents", 0))
            row = sources.get(str(tx.investment_id))
            if row:
                row["available"] -= int(details.get("account_debit_cents", 0))
        elif tx.status == "completed" and tx.kind == "referral":
            commission_pool += tx.amount_cents
        elif tx.status == "completed" and tx.kind == "return":
            if details.get("credit_type") in ("deposit_bonus", "daily_deposit_growth"):
                commission_pool += tx.amount_cents
            else:
                row = sources.get(str(tx.investment_id))
                if row:
                    row["available"] += tx.amount_cents
    return sources, max(0, commission_pool)


def request_withdrawal(*, user: User, amount_cents: int, network: str,
                       destination_address: str, account_id: str, include_affiliate: bool = False):
    if utc_today().day not in WITHDRAWAL_REQUEST_DAYS:
        raise ServiceError("Withdrawal requests open on the 10th and 25th (UTC).")
    _user_wallet(user)
    sources, affiliate = withdrawal_sources(user)
    row = sources.get(account_id)
    if not row or row["available"] <= 0:
        raise ServiceError("No scheduled payout is available for this account yet.")
    if amount_cents > row["payout_limit"]:
        raise ServiceError("The withdrawal request cannot exceed one scheduled 6,500 INR payout per account.")
    debit = amount_cents + basis_points(amount_cents, WITHDRAWAL_FEE_BPS)
    account_share = min(debit, max(0, row["available"]), row["payout_limit"])
    affiliate_share = debit - account_share
    if affiliate_share > (affiliate if include_affiliate else 0):
        raise ServiceError("The selected earnings cannot cover this amount and its fee.")
    return _reserve_withdrawal(user=user, amount_cents=amount_cents, network=network,
        destination_address=destination_address, account_id=uuid.UUID(account_id),
        allocation={"account_debit_cents": account_share, "affiliate_debit_cents": affiliate_share})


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
        "reviewed_by": f"admin:{admin_email}",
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
    """Deprecated: monthly return is accrued for display and paid by schedule.

    The 13,000 INR monthly return is already split into two scheduled
    installments. Creating an additional daily ledger credit would count the
    same return twice, so this compatibility function deliberately posts no
    transaction.
    """
    return {"credited_days": 0, "credited_cents": 0}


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
