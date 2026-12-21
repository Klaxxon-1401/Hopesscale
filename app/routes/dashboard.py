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
from ..services.referrals import get_referral_overview
from ..services.wallet import wallet_totals
from ..utils import build_area_chart

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.get("/dashboard")
@login_required
def index():
    user = g.user
    summary = portfolio_summary(user)
    referral = get_referral_overview(user)
    totals = wallet_totals(user)
    daily_credit_cents = count_daily_credit_deposits(user) * DAILY_GROWTH_CENTS_PER_DEPOSIT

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

    total_portfolio_value = summary["active_principal_cents"] + totals["available_cents"]

    return render_template(
        "dashboard/index.html",
        first_dashboard_visit=session.pop("first_dashboard_visit", False),
        daily_credit_cents=daily_credit_cents,
        summary=summary,
        referral=referral,
        totals=totals,
        pending_requests=pending_requests or 0,
        chart=chart,
        chart_labels=chart_labels,
        next_month_income=next_month_income,
        total_portfolio_value=total_portfolio_value,
        active_page="dashboard",
    )
