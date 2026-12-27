"""Authenticated overview dashboard."""

from __future__ import annotations

from sqlalchemy import func, select

from flask import Blueprint, g, render_template, session

from ..extensions import db
from ..models import Transaction
from ..security import login_required
from ..services.investments import portfolio_summary, payout_accrual_summary
from ..constants import REFERRAL_LEVELS
from ..services.wallet import wallet_totals, eligible_earnings_summary, reconciled_return_ids
from ..utils import build_area_chart, utc_today

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.get("/dashboard")
@login_required
def index():
    user = g.user
    summary = portfolio_summary(user)
    totals = wallet_totals(user)
    accrual = payout_accrual_summary(summary["investments"])
    daily_rate_cents = int(accrual["daily_rate_cents"] or 0)
    deposit_amount_cents = db.session.scalar(
        select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "deposit",
            Transaction.status == "completed",
        )
    ) or 0
    verified_deposit_count = db.session.scalar(
        select(func.count(Transaction.id)).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "deposit",
            Transaction.status == "completed",
        )
    ) or 0
    completed_withdrawals = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "withdrawal",
            Transaction.status == "completed",
        )
    ).all()
    withdrawal_credit_cents = 0
    completed_withdrawal_debit_cents = 0
    completed_withdrawal_fee_cents = 0
    for transaction in completed_withdrawals:
        details = transaction.details or {}
        gross_debit = int(transaction.amount_cents)
        net_sent = int(
            details.get("sent_net_cents", details.get("requested_net_cents", gross_debit))
        )
        fee = int(details.get("service_fee_cents", max(0, gross_debit - net_sent)))
        withdrawal_credit_cents += net_sent
        completed_withdrawal_debit_cents += gross_debit
        completed_withdrawal_fee_cents += fee

    completed_returns = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "return",
            Transaction.status == "completed",
        )
    ).all()
    spot_bonus_cents = sum(
        tx.amount_cents for tx in completed_returns
        if (tx.details or {}).get("credit_type") == "deposit_bonus"
    )
    historical_returns = reconciled_return_ids(user.tenant_id)
    daily_return_earned_cents = sum(
        tx.amount_cents for tx in completed_returns
        if (tx.details or {}).get("credit_type") == "daily_deposit_growth" or tx.id in historical_returns
    )
    today_utc = utc_today()
    daily_return_credited_today_cents = sum(
        tx.amount_cents for tx in completed_returns
        if ((tx.details or {}).get("credit_type") == "daily_deposit_growth" or tx.id in historical_returns)
        and tx.settled_at is not None
        and tx.settled_at.date() == today_utc
    )
    referral_transactions = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "referral",
            Transaction.status == "completed",
        )
    ).all()
    referral_by_level = {level["level"]: 0 for level in REFERRAL_LEVELS}
    for transaction in referral_transactions:
        level = int((transaction.details or {}).get("level", 0) or 0)
        if level in referral_by_level:
            referral_by_level[level] += transaction.amount_cents
    referral_commission_cents = sum(referral_by_level.values())
    referral_commission_rows = [
        {
            "level": level["level"],
            "rate_percent": level["rate_percent"],
            "amount_cents": referral_by_level[level["level"]],
        }
        for level in REFERRAL_LEVELS
    ]
    # Total earnings include only credits actually posted to the wallet. The
    # daily return is credited once per completed 24-hour period; there is no
    # additional unpaid accrual added to this figure.
    dashboard_total_cents = (
        int(spot_bonus_cents)
        + int(daily_return_earned_cents)
        + int(referral_commission_cents)
        - int(completed_withdrawal_debit_cents)
    )

    dashboard_total_cents = max(0, dashboard_total_cents)

    pending_requests = db.session.scalar(
        select(func.count(Transaction.id)).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.status == "pending",
            Transaction.kind.in_(("deposit", "withdrawal")),
        )
    )

    projection = summary["projection"]
    chart = build_area_chart([int(item["amount_cents"]) for item in projection])
    chart_labels = [item["month"] for item in projection]

    return render_template(
        "dashboard/index.html",
        first_dashboard_visit=session.pop("first_dashboard_visit", False),
        deposit_amount_cents=int(deposit_amount_cents),
        daily_rate_cents=daily_rate_cents,
        daily_accrual_cents=accrual["accrued_cents"],
        daily_accrual_target_cents=accrual["target_cents"],
        spot_bonus_cents=spot_bonus_cents,
        scheduled_return_earned_cents=daily_return_earned_cents,
        daily_return_earned_cents=daily_return_earned_cents,
        daily_return_credited_today_cents=daily_return_credited_today_cents,
        referral_commission_cents=referral_commission_cents,
        referral_commission_rows=referral_commission_rows,
        dashboard_total_cents=dashboard_total_cents,
        verified_deposit_count=verified_deposit_count,
        withdrawal_credit_cents=withdrawal_credit_cents,
        completed_withdrawal_debit_cents=completed_withdrawal_debit_cents,
        completed_withdrawal_fee_cents=completed_withdrawal_fee_cents,
        summary=summary,
        totals=totals,
        eligible_earnings=eligible_earnings_summary(user),
        pending_requests=pending_requests or 0,
        chart=chart,
        chart_labels=chart_labels,
        active_page="dashboard",
    )
