"""Authenticated overview dashboard."""

from __future__ import annotations

from sqlalchemy import func, select

from flask import Blueprint, g, render_template, session

from ..constants import DAILY_GROWTH_CENTS_PER_DEPOSIT
from ..extensions import db
from ..models import Transaction
from ..security import login_required
from ..services.investments import portfolio_summary
from ..services.payout_forecast import count_daily_credit_deposits
from ..services.wallet import wallet_totals
from ..utils import build_area_chart

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.get("/dashboard")
@login_required
def index():
    user = g.user
    summary = portfolio_summary(user)
    totals = wallet_totals(user)
    daily_credit_deposit_count = count_daily_credit_deposits(user)
    daily_credit_cents = daily_credit_deposit_count * DAILY_GROWTH_CENTS_PER_DEPOSIT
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
    withdrawal_credit_cents = sum(
        int(
            transaction.details.get(
                "sent_net_cents",
                transaction.details.get("requested_net_cents", transaction.amount_cents),
            )
        )
        for transaction in completed_withdrawals
    )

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
    next_month_income = projection[0]["amount_cents"] if projection else 0

    return render_template(
        "dashboard/index.html",
        first_dashboard_visit=session.pop("first_dashboard_visit", False),
        deposit_amount_cents=int(deposit_amount_cents),
        daily_credit_cents=daily_credit_cents,
        daily_credit_deposit_count=daily_credit_deposit_count,
        verified_deposit_count=verified_deposit_count,
        withdrawal_credit_cents=withdrawal_credit_cents,
        completed_withdrawal_count=len(completed_withdrawals),
        summary=summary,
        totals=totals,
        pending_requests=pending_requests or 0,
        chart=chart,
        chart_labels=chart_labels,
        next_month_income=next_month_income,
        active_page="dashboard",
    )
