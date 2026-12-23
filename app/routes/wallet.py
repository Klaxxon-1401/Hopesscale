"""Wallet deposit and withdrawal flows."""

from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, url_for
from sqlalchemy import select

from ..constants import WITHDRAWAL_REQUEST_DAYS
from ..extensions import db, limiter
from ..utils import add_months, utc_today
from ..forms import DepositForm, WithdrawalForm
from ..models import Transaction, User
from ..security import login_required
from ..services.errors import ServiceError
from ..services.payments import available_deposit_addresses
from ..services.wallet import (
    request_deposit,
    request_withdrawal,
    wallet_totals,
    withdrawal_sources,
)

wallet_bp = Blueprint("wallet", __name__, url_prefix="/wallet")


def _wallet_context(
    *,
    deposit_form: DepositForm | None = None,
    withdrawal_form: WithdrawalForm | None = None,
) -> dict:
    pending_deposits = _query_transactions(g.user, kind="deposit")
    pending_withdrawals = _query_transactions(g.user, kind="withdrawal")
    recent = _query_transactions(g.user, kind=None, pending=False)
    totals = wallet_totals(g.user)
    accounts, affiliate = withdrawal_sources(g.user)
    today = utc_today()
    next_month = add_months(today.replace(day=1), 1)
    next_window = next(
        (today.replace(day=day) for day in WITHDRAWAL_REQUEST_DAYS if day > today.day),
        next_month.replace(day=WITHDRAWAL_REQUEST_DAYS[0]),
    )
    for account in accounts.values():
        account["withdrawable"] = (
            max(0, min(account["available"], account["payout_limit"], totals["available_cents"]))
            if today.day in WITHDRAWAL_REQUEST_DAYS and account["available"] > 0 else 0
        )
    addresses = available_deposit_addresses()
    if deposit_form is None:
        deposit_form = DepositForm(network="")
    return {
        "totals": totals,
        "withdrawal_accounts": accounts.values(),
        "has_eligible_account": any(a["withdrawable"] > 0 for a in accounts.values()),
        "affiliate_available": max(0, min(affiliate, totals["available_cents"])),
        "withdrawal_open": today.day in WITHDRAWAL_REQUEST_DAYS,
        "next_withdrawal_window": next_window,
        "deposit_form": deposit_form,
        "withdrawal_form": withdrawal_form or WithdrawalForm(),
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
    form = WithdrawalForm()
    if form.validate_on_submit():
        try:
            request_withdrawal(
                user=g.user,
                amount_cents=form.amount.cents,
                network=form.network.data,
                destination_address=form.destination_address.data,
                account_id=form.account_id.data,
                include_affiliate=form.include_affiliate.data,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            flash(
                f"Withdrawal requested. The wallet hold includes the 1% fee. The amount requested is ${form.amount.cents / 100:,.2f}.",
                "success",
            )
            return redirect(url_for("wallet.index"))
    return render_template(
        "wallet/index.html",
        **_wallet_context(withdrawal_form=form),
    ), 400
