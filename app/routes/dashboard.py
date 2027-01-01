"""Authenticated overview dashboard."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select

from flask import Blueprint, g, render_template, session

from ..extensions import db
from ..models import Investment, InvestmentReturnAccrual, Transaction
from ..security import login_required
from ..services import investments
from ..constants import REFERRAL_LEVELS
from ..services.financial_display import member_financial_summary, net_earnings_cents, withdrawal_display
from ..utils import build_area_chart

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.get("/dashboard")
@login_required
def index():
    user = g.user
    summary = investments.portfolio_summary(user)
    totals, credited_earnings = member_financial_summary(user)
    eligible_earnings = withdrawal_display(user)
    spot_bonus_cents = credited_earnings["spot_bonus_cents"]
    daily_return_earned_cents = credited_earnings["settled_return_cents"]

    # Only recorded periods contribute. The activity list is capped, the date total is not.
    recorded = (
        select(InvestmentReturnAccrual, Investment.account_code)
        .join(
            Investment,
            (Investment.id == InvestmentReturnAccrual.investment_id)
            & (Investment.tenant_id == InvestmentReturnAccrual.tenant_id),
        )
        .where(
            Investment.user_id == user.id,
            Investment.tenant_id == user.tenant_id,
            InvestmentReturnAccrual.tenant_id == user.tenant_id,
            InvestmentReturnAccrual.period_ended_at <= investments.utcnow(),
        )
    )
    recent_daily_accruals = db.session.execute(
        recorded.order_by(InvestmentReturnAccrual.period_ended_at.desc(),
                          InvestmentReturnAccrual.id.desc()).limit(10)
    ).all()
    latest_date = None
    combined_cents = 0
    if recent_daily_accruals:
        latest_date = investments._as_utc(recent_daily_accruals[0][0].period_ended_at).date()
        start = datetime.combine(latest_date, time.min, tzinfo=timezone.utc)
        combined_cents = int(db.session.scalar(
            recorded.with_only_columns(func.sum(InvestmentReturnAccrual.amount_cents))
            .where(InvestmentReturnAccrual.period_ended_at >= start,
                   InvestmentReturnAccrual.period_ended_at < start + timedelta(days=1))
        ) or 0)

    referral_by_level = credited_earnings["level_income_by_level"]
    referral_commission_cents = credited_earnings["level_income_cents"]
    referral_commission_rows = [
        {
            "level": level["level"],
            "rate_percent": level["rate_percent"],
            "amount_cents": referral_by_level[level["level"]],
        }
        for level in REFERRAL_LEVELS
    ]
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
        investment_principal_cents=summary["active_principal_cents"],
        investment_count=summary["active_count"],
        latest_daily_accrual_cents=combined_cents,
        latest_daily_accrual_date=latest_date,
        unsettled_daily_return_cents=summary["unsettled_return_cents"],
        recent_daily_accruals=recent_daily_accruals,
        spot_bonus_cents=spot_bonus_cents,
        credited_earnings=credited_earnings,
        settled_return_cents=daily_return_earned_cents,
        referral_commission_cents=referral_commission_cents,
        referral_commission_rows=referral_commission_rows,
        total_net_earnings_cents=net_earnings_cents(credited_earnings, summary, totals),
        summary=summary,
        totals=totals,
        eligible_earnings=eligible_earnings,
        pending_requests=pending_requests or 0,
        chart=chart,
        chart_labels=chart_labels,
        active_page="dashboard",
    )
