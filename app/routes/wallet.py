"""Wallet deposit and withdrawal flows."""

from __future__ import annotations

from flask import Blueprint, current_app, flash, g, redirect, render_template, url_for
from sqlalchemy import select

from ..constants import WITHDRAWAL_REQUEST_DAYS
from ..extensions import db, limiter
from ..utils import add_months, utc_today
from ..forms import DepositForm, WithdrawalForm, SpotWithdrawalForm
from ..models import Transaction, User
from ..security import login_required
from ..services.errors import ServiceError
from ..services.payments import available_deposit_addresses
from ..services.wallet import (
    request_deposit,
    request_withdrawal,
    wallet_totals,
    maximum_gross_withdrawal_cents,
    eligible_earnings_summary,
)

wallet_bp = Blueprint("wallet", __name__, url_prefix="/wallet")


def _wallet_context(
    *,
    deposit_form: DepositForm | None = None,
    withdrawal_form: WithdrawalForm | None = None,
    spot_form: SpotWithdrawalForm | None = None,
) -> dict:
    pending_deposits = _query_transactions(g.user, kind="deposit")
    pending_withdrawals = _query_transactions(g.user, kind="withdrawal")
    recent = _query_transactions(g.user, kind=None, pending=False)
    totals = wallet_totals(g.user)
    eligible_earnings = eligible_earnings_summary(g.user)
    today = utc_today()
    next_month = add_months(today.replace(day=1), 1)
    next_window = next(
        (today.replace(day=day) for day in WITHDRAWAL_REQUEST_DAYS if day > today.day),
        next_month.replace(day=WITHDRAWAL_REQUEST_DAYS[0]),
    )
    maximum_gross = maximum_gross_withdrawal_cents(totals["available_cents"])
    addresses = available_deposit_addresses()
    if deposit_form is None:
        deposit_form = DepositForm(network="")
    return {
        "totals": totals,
        "available_earnings_cents": eligible_earnings["requestable_cents"],
        "eligible_earnings": eligible_earnings,
        "maximum_gross_withdrawal_cents": eligible_earnings["scheduled_available_cents"],
        "has_withdrawable_earnings": eligible_earnings["scheduled_available_cents"] >= current_app.config["WITHDRAWAL_MIN_CENTS"],
        "withdrawal_open": today.day in WITHDRAWAL_REQUEST_DAYS,
        "next_withdrawal_window": next_window,
        "deposit_form": deposit_form,
        "withdrawal_form": withdrawal_form or WithdrawalForm(),
        "spot_form": spot_form or SpotWithdrawalForm(prefix="spot-"),
        "deposit_addresses": addresses,
        "pending_deposits": pending_deposits,
        "pending_withdrawals": pending_withdrawals,
        "recent_transactions": recent,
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
            request_withdrawal(
                user=g.user, amount_cents=form.amount.cents,
                network=form.network.data, destination_address=form.destination_address.data,
                bucket=bucket, request_token=form.request_token.data,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            flash("Withdrawal requested. The 2% fee is deducted from your request.", "success")
            return redirect(url_for("wallet.index"))
    context = _wallet_context(spot_form=form) if bucket == "spot" else _wallet_context(withdrawal_form=form)
    return render_template("wallet/index.html", **context), 400
