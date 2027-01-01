"""Wallet deposit and withdrawal flows."""

from __future__ import annotations

import uuid

from flask import Blueprint, flash, g, redirect, render_template, session, url_for
from sqlalchemy import func, select

from ..constants import WITHDRAWAL_FEE_BPS, WITHDRAWAL_REQUEST_DAYS
from ..extensions import db, limiter
from ..utils import add_months, utc_today
from ..forms import (
    DepositForm, WithdrawalForm, SpotWithdrawalForm,
    WithdrawalAddressForm, WithdrawalAddressOTPForm,
)
from ..models import Investment, InvestmentReturnAccrual, Transaction, User, WithdrawalAddressChangeRequest
from ..security import login_required
from ..services.errors import ServiceError
from ..services.financial_display import is_settled_return_credit, member_financial_summary, withdrawal_display
from ..services.payments import available_deposit_addresses
from ..services.wallet import (
    request_deposit,
    request_withdrawal,
    preview_withdrawal_intent,
)
from ..services.email_otp import OTPError, issue_challenge, verify_challenge
from ..services.withdrawal_addresses import (
    begin_address_verification,
    complete_address_verification,
)

wallet_bp = Blueprint("wallet", __name__, url_prefix="/wallet")


def _wallet_context(
    *,
    deposit_form: DepositForm | None = None,
    withdrawal_form: WithdrawalForm | None = None,
    spot_form: SpotWithdrawalForm | None = None,
    withdrawal_address_form: WithdrawalAddressForm | None = None,
) -> dict:
    pending_deposits = _query_transactions(g.user, kind="deposit")
    pending_withdrawals = _query_transactions(g.user, kind="withdrawal")
    recent = _query_transactions(g.user, kind=None, pending=False)
    totals, credited_earnings = member_financial_summary(g.user)
    active_principal_cents = db.session.scalar(
        select(func.coalesce(func.sum(Investment.principal_cents), 0)).where(
            Investment.tenant_id == g.user.tenant_id,
            Investment.user_id == g.user.id,
            Investment.status == "active",
        )
    )
    eligible_earnings = withdrawal_display(g.user)
    bonus_statuses = credited_earnings["spot"]["statuses"]
    historical_return_ids = credited_earnings["historical_return_ids"]
    transaction_labels = {}
    for transaction in recent:
        if transaction.id in credited_earnings["disputed_link_ids"]:
            transaction_labels[transaction.id] = "Historical link · Manual review"
            continue
        details = transaction.details or {}
        if transaction.status != "completed":
            continue
        if transaction.direction != "credit":
            if transaction.kind in ("return", "referral"):
                transaction_labels[transaction.id] = "Earnings debit · Review"
            continue
        if transaction.kind == "return":
            if details.get("credit_type") == "deposit_bonus":
                transaction_labels[transaction.id] = {
                    "vested": "Spot Bonus Credit · Vested",
                    "waiting": "Spot Bonus Credit · Within 24 hours",
                    "review": "Historical spot bonus · Review required",
                }[bonus_statuses.get(transaction.id, "review")]
            elif is_settled_return_credit(transaction, historical_return_ids):
                transaction_labels[transaction.id] = "Settled Investment Return"
            else:
                transaction_labels[transaction.id] = "Unclassified Historical Return · Review"
        elif transaction.kind == "referral":
            level = credited_earnings["referrals"].get(transaction.id, {}).get("level")
            transaction_labels[transaction.id] = (
                f"Level Income · Level {level}" if level
                else "Unclassified Historical Referral · Review"
            )

    unsettled_return_cents = db.session.scalar(
        select(func.coalesce(func.sum(InvestmentReturnAccrual.amount_cents), 0))
        .select_from(InvestmentReturnAccrual)
        .join(
            Investment,
            (Investment.id == InvestmentReturnAccrual.investment_id)
            & (Investment.tenant_id == InvestmentReturnAccrual.tenant_id),
        )
        .where(
            Investment.user_id == g.user.id,
            Investment.tenant_id == g.user.tenant_id,
            InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
            InvestmentReturnAccrual.settlement_id.is_(None),
            InvestmentReturnAccrual.historical_transaction_id.is_(None),
        )
    ) or 0
    today = utc_today()
    next_month = add_months(today.replace(day=1), 1)
    next_window = next(
        (today.replace(day=day) for day in WITHDRAWAL_REQUEST_DAYS if day > today.day),
        next_month.replace(day=WITHDRAWAL_REQUEST_DAYS[0]),
    )
    addresses = available_deposit_addresses()
    withdrawal_open = eligible_earnings["window_open"]
    address_change_history = list(
        db.session.scalars(
            select(WithdrawalAddressChangeRequest)
            .where(
                WithdrawalAddressChangeRequest.tenant_id == g.user.tenant_id,
                WithdrawalAddressChangeRequest.user_id == g.user.id,
            )
            .order_by(WithdrawalAddressChangeRequest.created_at.desc())
            .limit(20)
        ).all()
    )
    pending_address_change = next(
        (item for item in address_change_history if item.status == "pending"), None
    )
    if deposit_form is None:
        deposit_form = DepositForm(network="")
    return {
        "totals": totals,
        "active_principal_cents": active_principal_cents,
        "available_earnings_cents": eligible_earnings["requestable_cents"],
        "eligible_earnings": eligible_earnings,
        "credited_earnings": credited_earnings,
        "maximum_gross_withdrawal_cents": eligible_earnings["available_earnings_cents"],
        "maximum_requestable_gross_cents": eligible_earnings["requestable_cents"],
        "maximum_requestable_fee_cents": eligible_earnings["fee_cents"],
        "maximum_requestable_net_cents": eligible_earnings["net_cents"],
        "withdrawal_fee_bps": WITHDRAWAL_FEE_BPS,
        "withdrawal_window_open": withdrawal_open,
        "next_withdrawal_window": today if withdrawal_open else next_window,
        "spot_bonus_earned_cents": credited_earnings["spot_bonus_cents"],
        "level_income_earned_cents": credited_earnings["level_income_cents"],
        "level_income_by_level": credited_earnings["level_income_by_level"],
        "settled_return_credited_cents": credited_earnings["settled_return_cents"],
        "unsettled_return_cents": int(unsettled_return_cents),
        "total_credited_earnings_cents": credited_earnings["total_credited_earnings_cents"],
        "completed_gross_withdrawals_cents": totals["lifetime_withdrawals_cents"],
        "ambiguous_earning_cents": credited_earnings["ambiguous_earning_cents"],
        "transaction_labels": transaction_labels,
        "withdrawal_open": withdrawal_open,
        "deposit_form": deposit_form,
        "withdrawal_form": withdrawal_form or WithdrawalForm(),
        "spot_form": spot_form or SpotWithdrawalForm(prefix="spot-"),
        "deposit_addresses": addresses,
        "pending_deposits": pending_deposits,
        "pending_withdrawals": pending_withdrawals,
        "recent_transactions": recent,
        "withdrawal_address": eligible_earnings["address"],
        "address_change_history": address_change_history,
        "pending_address_change": pending_address_change,
        "withdrawal_address_form": withdrawal_address_form or WithdrawalAddressForm(),
        "active_page": "wallet",
    }


def _query_transactions(
    user: User, *, kind: str | None, pending: bool = True
) -> list[Transaction]:
    query = select(Transaction).where(
        Transaction.tenant_id == user.tenant_id,
        Transaction.user_id == user.id,
    )
    if pending:
        query = query.where(
            Transaction.status == "pending",
            Transaction.kind == kind,
        )
    return list(
        db.session.scalars(
            query.order_by(Transaction.created_at.desc()).limit(7)
        ).all()
    )


@wallet_bp.get("")
@login_required
def index():
    return render_template("wallet/index.html", **_wallet_context())


@wallet_bp.post("/deposit")
@login_required
@limiter.limit("10 per minute", methods=["POST"])
def deposit():
    form = DepositForm()
    if form.validate_on_submit():
        try:
            request_deposit(
                user=g.user,
                amount_cents=form.amount.cents,
                network=form.network.data,
                source_address=form.source_address.data,
                transaction_id=form.transaction_id.data or None,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            flash(
                "Deposit request created. It stays pending until the transfer is verified.",
                "success",
            )
            return redirect(url_for("wallet.index"))
    return render_template(
        "wallet/index.html",
        **_wallet_context(deposit_form=form, withdrawal_form=WithdrawalForm()),
    ), 400


@wallet_bp.post("/withdraw")
@login_required
@limiter.limit("10 per minute", methods=["POST"])
def withdraw():
    return _submit_withdrawal("scheduled")


@wallet_bp.post("/withdraw/spot")
@login_required
@limiter.limit("10 per minute", methods=["POST"])
def withdraw_spot():
    return _submit_withdrawal("spot")


def _submit_withdrawal(bucket: str):
    form = SpotWithdrawalForm(prefix="spot-") if bucket == "spot" else WithdrawalForm()
    if form.validate_on_submit():
        try:
            intent = preview_withdrawal_intent(
                user=g.user, amount_cents=form.amount.cents, bucket=bucket,
                request_token=form.request_token.data,
            )
            challenge = issue_challenge(
                g.user, "withdrawal", context=intent["context"],
                context_kind="withdrawal_request",
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        except OTPError as exc:
            flash(str(exc), "error")
        else:
            session["withdrawal_intent"] = {
                "challenge_id": str(challenge.id), "bucket": intent["bucket"],
                "amount_cents": intent["amount_cents"], "fee_cents": intent["fee_cents"],
                "net_cents": intent["net_cents"], "network": intent["network"],
                "destination": intent["destination"], "request_token": intent["request_token"],
                "context": intent["context"],
            }
            flash("Review the payout details and enter the email code to confirm.", "success")
            return redirect(url_for("wallet.verify_withdrawal"))
    context = _wallet_context(spot_form=form) if bucket == "spot" else _wallet_context(withdrawal_form=form)
    return render_template("wallet/index.html", **context), 400


def _withdrawal_intent_from_session():
    intent = session.get("withdrawal_intent")
    if not isinstance(intent, dict):
        return None
    try:
        challenge_id = uuid.UUID(str(intent.get("challenge_id")))
        bucket = intent["bucket"]
        amount = int(intent["amount_cents"])
        fee = int(intent["fee_cents"])
        net = int(intent["net_cents"])
        token = str(intent["request_token"])
        context = str(intent["context"])
        network = str(intent["network"])
        destination = str(intent["destination"])
        if bucket not in {"spot", "scheduled"} or min(amount, fee, net) < 0 or not all((token, context, network, destination)):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return {**intent, "challenge_id": challenge_id, "amount_cents": amount,
            "fee_cents": fee, "net_cents": net}


@wallet_bp.route("/withdraw/verify", methods=["GET", "POST"])
@login_required
@limiter.limit("10 per hour", methods=["POST"])
def verify_withdrawal():
    intent = _withdrawal_intent_from_session()
    if intent is None:
        session.pop("withdrawal_intent", None)
        flash("Start a withdrawal request again to verify its details.", "warning")
        return redirect(url_for("wallet.index"))
    form = WithdrawalAddressOTPForm()
    if form.validate_on_submit():
        try:
            verified_user = verify_challenge(
                intent["challenge_id"], "withdrawal", form.code.data,
                context=intent["context"], context_kind="withdrawal_request", commit=False,
            )
            if verified_user.id != g.user.id or verified_user.tenant_id != g.user.tenant_id:
                raise OTPError("This verification code belongs to another account.")
            request_withdrawal(
                user=g.user, amount_cents=intent["amount_cents"], bucket=intent["bucket"],
                request_token=intent["request_token"],
                authorization_challenge_id=intent["challenge_id"],
                expected_intent_context=intent["context"],
            )
        except (OTPError, ServiceError) as exc:
            if isinstance(exc, ServiceError):
                session.pop("withdrawal_intent", None)
            flash(exc.message if isinstance(exc, ServiceError) else str(exc), "error")
        else:
            session.pop("withdrawal_intent", None)
            flash("Withdrawal requested. The 2% fee is deducted from your request.", "success")
            return redirect(url_for("wallet.index"))
    return render_template("wallet/verify_withdrawal.html", form=form, intent=intent, active_page="wallet")


@wallet_bp.post("/withdraw/verify/resend")
@login_required
@limiter.limit("5 per hour", methods=["POST"])
def resend_withdrawal_otp():
    intent = _withdrawal_intent_from_session()
    if intent is None:
        session.pop("withdrawal_intent", None)
        flash("Start a withdrawal request again to verify its details.", "warning")
        return redirect(url_for("wallet.index"))
    try:
        challenge = issue_challenge(
            g.user, "withdrawal", resend_challenge_id=intent["challenge_id"],
            context=intent["context"], context_kind="withdrawal_request",
        )
    except OTPError as exc:
        flash(str(exc), "error")
    else:
        intent["challenge_id"] = str(challenge.id)
        session["withdrawal_intent"] = intent
        flash("A new verification code was sent to your verified email address.", "success")
    return redirect(url_for("wallet.verify_withdrawal"))


def _start_address_otp(operation: str):
    form = WithdrawalAddressForm()
    if form.validate_on_submit():
        try:
            challenge, context = begin_address_verification(
                user=g.user,
                operation=operation,
                network=form.network.data,
                address=form.address.data,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            session["withdrawal_address_challenge_id"] = str(challenge.id)
            session["withdrawal_address_operation"] = operation
            session["withdrawal_address_network"] = form.network.data
            session["withdrawal_address_value"] = form.address.data.strip()
            session["withdrawal_address_context"] = context
            flash("A verification code was sent to your verified email address.", "success")
            return redirect(url_for("wallet.verify_withdrawal_address"))
    return render_template(
        "wallet/index.html", **_wallet_context(withdrawal_address_form=form)
    ), 400


@wallet_bp.post("/withdrawal-address/register")
@login_required
@limiter.limit("5 per hour", methods=["POST"])
def register_withdrawal_address():
    return _start_address_otp("register")


@wallet_bp.post("/withdrawal-address/change")
@login_required
@limiter.limit("5 per hour", methods=["POST"])
def request_withdrawal_address_change():
    return _start_address_otp("change")


def _address_verification_context() -> tuple[uuid.UUID, str, str, str, str] | None:
    try:
        challenge_id = uuid.UUID(str(session.get("withdrawal_address_challenge_id")))
    except (TypeError, ValueError):
        return None
    operation = session.get("withdrawal_address_operation")
    network = session.get("withdrawal_address_network")
    address = session.get("withdrawal_address_value")
    context = session.get("withdrawal_address_context")
    if operation not in {"register", "change"} or not all(
        isinstance(value, str) and value for value in (network, address, context)
    ):
        return None
    return challenge_id, operation, network, address, context


@wallet_bp.route("/withdrawal-address/verify", methods=["GET", "POST"])
@login_required
@limiter.limit("10 per hour", methods=["POST"])
def verify_withdrawal_address():
    pending = _address_verification_context()
    if pending is None:
        flash("Start address verification from your wallet page.", "warning")
        return redirect(url_for("wallet.index"))
    challenge_id, operation, network, address, context = pending
    form = WithdrawalAddressOTPForm()
    if form.validate_on_submit():
        try:
            user = verify_challenge(
                challenge_id, "withdrawal", form.code.data, context=context,
                context_kind="withdrawal_address",
            )
            if user.id != g.user.id or user.tenant_id != g.user.tenant_id:
                raise OTPError("This verification code belongs to another account.")
            complete_address_verification(
                user=user,
                operation=operation,
                network=network,
                address=address,
                challenge_id=challenge_id,
            )
        except (OTPError, ServiceError) as exc:
            flash(exc.message if isinstance(exc, ServiceError) else str(exc), "error")
        else:
            for key in tuple(session):
                if key.startswith("withdrawal_address_"):
                    session.pop(key, None)
            if operation == "register":
                flash("Your withdrawal address is verified and active.", "success")
            else:
                flash("Your verified address change is awaiting administrator review.", "success")
            return redirect(url_for("wallet.index"))
    return render_template("wallet/verify_withdrawal_address.html", form=form, active_page="wallet")


@wallet_bp.post("/withdrawal-address/resend")
@login_required
@limiter.limit("5 per hour", methods=["POST"])
def resend_withdrawal_address_otp():
    pending = _address_verification_context()
    if pending is None:
        flash("Start address verification from your wallet page.", "warning")
        return redirect(url_for("wallet.index"))
    challenge_id, _operation, _network, _address, context = pending
    try:
        challenge = issue_challenge(
            g.user, "withdrawal", resend_challenge_id=challenge_id, context=context,
            context_kind="withdrawal_address",
        )
    except OTPError as exc:
        flash(str(exc), "error")
    else:
        session["withdrawal_address_challenge_id"] = str(challenge.id)
        flash("A new verification code was sent to your verified email address.", "success")
    return redirect(url_for("wallet.verify_withdrawal_address"))
