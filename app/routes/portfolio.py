"""Portfolio overview, allocation form and account notifications."""

from __future__ import annotations

import uuid
from datetime import timedelta

from flask import Blueprint, abort, flash, g, make_response, redirect, render_template, url_for
from sqlalchemy import case, func, select

from ..constants import TIERS
from .history import paginate_history
from ..extensions import db, limiter
from ..forms import InvestmentForm
from ..models import Investment, InvestmentReturnAccrual
from ..security import login_required
from ..services.errors import ServiceError
from ..services.wallet import historical_return_links
from ..services.financial_display import member_financial_summary, net_earnings_cents, withdrawal_display
from ..services.investments import (
    _account_start_at,
    create_investment,
    investment_schedule,
    portfolio_summary,
)
from ..utils import utc_today, utcnow

portfolio_bp = Blueprint("portfolio", __name__, url_prefix="/portfolio")


def _portfolio_context(form: InvestmentForm) -> dict:
    summary = portfolio_summary(g.user)
    totals, credited_earnings = member_financial_summary(g.user)
    eligible_earnings = withdrawal_display(g.user)
    complete_schedules = {
        investment.id: investment_schedule(investment, include_paid=True)
        for investment in summary["investments"]
    }
    # Unpaid periods can already be recorded. Keep them in the history only.
    active_ids = [investment.id for investment in summary["active"]]
    recorded = set(db.session.execute(
        select(InvestmentReturnAccrual.investment_id, InvestmentReturnAccrual.period_index)
        .where(InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
               InvestmentReturnAccrual.investment_id.in_(active_ids))
    ).all()) if active_ids else set()
    now = utcnow()
    schedules = {}
    for investment in summary["active"]:
        start = _account_start_at(investment)
        upcoming = []
        for item in complete_schedules[investment.id]:
            if item.paid or (investment.id, item.installment_number) in recorded:
                continue
            if start + timedelta(days=item.installment_number) <= now:
                continue
            upcoming.append(item)
            if len(upcoming) == 4:
                break
        schedules[investment.id] = upcoming
    schedule_counts = {
        investment_id: len(items)
        for investment_id, items in complete_schedules.items()
    }
    paid_counts = {investment_id: sum(item.paid for item in items)
                   for investment_id, items in complete_schedules.items()}
    schedule_totals = {
        investment_id: sum(item.amount_cents for item in items)
        for investment_id, items in complete_schedules.items()
    }
    investment_ids = [investment.id for investment in summary["investments"]]
    accrual_metrics = {}
    latest_accruals = {}
    if investment_ids:
        stats = db.session.execute(
            select(
                InvestmentReturnAccrual.investment_id,
                func.coalesce(func.sum(InvestmentReturnAccrual.amount_cents), 0),
                func.coalesce(func.sum(case((
                    InvestmentReturnAccrual.settlement_id.is_not(None)
                    | InvestmentReturnAccrual.historical_transaction_id.in_(credited_earnings["historical_return_ids"]),
                    InvestmentReturnAccrual.amount_cents,
                ), else_=0)), 0),
                func.coalesce(func.sum(case((
                    InvestmentReturnAccrual.settlement_id.is_(None)
                    & InvestmentReturnAccrual.historical_transaction_id.is_(None),
                    InvestmentReturnAccrual.amount_cents,
                ), else_=0)), 0),
            )
            .where(
                InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
                InvestmentReturnAccrual.investment_id.in_(investment_ids),
            )
            .group_by(InvestmentReturnAccrual.investment_id)
        ).all()
        accrual_metrics = {
            investment_id: {
                "total_cents": int(total_cents),
                "settled_cents": int(settled_cents),
                "unsettled_cents": int(unsettled_cents),
            }
            for investment_id, total_cents, settled_cents, unsettled_cents in stats
        }
        latest_accrual_rank = func.row_number().over(
            partition_by=InvestmentReturnAccrual.investment_id,
            order_by=(InvestmentReturnAccrual.period_ended_at.desc(), InvestmentReturnAccrual.id.desc()),
        ).label("latest_rank")
        latest_accruals_query = (
            select(
                InvestmentReturnAccrual.investment_id,
                InvestmentReturnAccrual.amount_cents,
                InvestmentReturnAccrual.period_ended_at,
                latest_accrual_rank,
            )
            .where(
                InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
                InvestmentReturnAccrual.investment_id.in_(investment_ids),
            )
        ).subquery()
        latest_rows = db.session.execute(
            select(
                latest_accruals_query.c.investment_id,
                latest_accruals_query.c.amount_cents,
                latest_accruals_query.c.period_ended_at,
            ).where(latest_accruals_query.c.latest_rank == 1)
        ).all()
        latest_accruals = {
            investment_id: {"amount_cents": int(amount_cents), "period_ended_at": ended_at}
            for investment_id, amount_cents, ended_at in latest_rows
        }

    for investment in summary["investments"]:
        accrual_metrics.setdefault(investment.id, {
            "total_cents": 0, "settled_cents": 0, "unsettled_cents": 0,
        })
        investment_remaining_days = (
            max(0, (investment.matures_on - utc_today()).days)
            if investment.status == "active" else 0
        )
        accrual_metrics[investment.id]["remaining_days"] = investment_remaining_days
    return {
        "summary": summary,
        "schedules": schedules,
        "schedule_counts": schedule_counts,
        "paid_counts": paid_counts,
        "schedule_totals": schedule_totals,
        "accrual_metrics": accrual_metrics,
        "latest_accruals": latest_accruals,
        "form": form,
        "totals": totals,
        "referral_earnings_cents": credited_earnings["level_income_cents"],
        "eligible_earnings": eligible_earnings,
        "credited_earnings": credited_earnings,
        "total_net_earnings_cents": net_earnings_cents(credited_earnings, summary, totals),
        "active_page": "portfolio",
    }


@portfolio_bp.get("")
@login_required
def index():
    form = InvestmentForm()
    return render_template(
        "portfolio/index.html",
        **_portfolio_context(form),
    )


@portfolio_bp.get("/accounts/<uuid:investment_id>/accruals")
@login_required
def accrual_history(investment_id: uuid.UUID):
    investment = db.session.scalar(
        select(Investment).where(
            Investment.id == investment_id,
            Investment.user_id == g.user.id,
            Investment.tenant_id == g.user.tenant_id,
        )
    )
    if investment is None:
        abort(404)

    statement = (
        select(InvestmentReturnAccrual)
        .where(
            InvestmentReturnAccrual.investment_id == investment.id,
            InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
        )
        .order_by(InvestmentReturnAccrual.period_ended_at.desc(), InvestmentReturnAccrual.id.desc())
    )
    pagination = paginate_history(statement, "page")
    running_totals = {}
    if pagination.items:
        running_total_query = (
            select(
                InvestmentReturnAccrual.id.label("accrual_id"),
                func.sum(InvestmentReturnAccrual.amount_cents).over(
                    partition_by=InvestmentReturnAccrual.investment_id,
                    order_by=(InvestmentReturnAccrual.period_ended_at, InvestmentReturnAccrual.id),
                    rows=(None, 0),
                ).label("running_total_cents"),
            )
            .where(
                InvestmentReturnAccrual.investment_id == investment.id,
                InvestmentReturnAccrual.tenant_id == g.user.tenant_id,
            )
            .subquery()
        )
        running_totals = {
            accrual_id: int(total_cents)
            for accrual_id, total_cents in db.session.execute(
                select(running_total_query.c.accrual_id, running_total_query.c.running_total_cents)
                .where(running_total_query.c.accrual_id.in_([item.id for item in pagination.items]))
            )
        }
    return render_template(
        "portfolio/accrual_history.html",
        investment=investment,
        pagination=pagination,
        running_totals=running_totals,
        historical_return_ids=historical_return_links(user=g.user)[0],
        active_page="portfolio",
    )


@portfolio_bp.post("/invest")
@login_required
@limiter.limit("10 per minute", methods=["POST"])
def invest():
    if g.user.tier_code in TIERS:
        flash("A new account opens automatically each time your deposit is verified.", "info")
        return redirect(url_for("wallet.index"))
    form = InvestmentForm()
    if not form.validate_on_submit():
        first_error = next(
            (message for errors in form.errors.values() for message in errors),
            "Check the investment details and try again.",
        )
        flash(first_error, "error")
        return redirect(url_for("portfolio.index"))

    try:
        investment = create_investment(
            user=g.user,
            # The account's tier fixes its return terms for new positions.
            plan_code=g.user.tier_code,
            amount_cents=form.amount.cents,
        )
    except ServiceError as exc:
        flash(exc.message, "error")
        return redirect(url_for("portfolio.index"))

    flash(
        f"Position opened for ${investment.principal_cents / 100:,.2f}.",
        "success",
    )
    return redirect(url_for("portfolio.index"))


@portfolio_bp.post("/accounts/<uuid:investment_id>/notice-read")
@login_required
def dismiss_account_notice(investment_id: uuid.UUID):
    account = db.session.scalar(
        select(Investment).where(
            Investment.id == investment_id,
            Investment.user_id == g.user.id,
            Investment.tenant_id == g.user.tenant_id,
            Investment.source_deposit_id.is_not(None),
        )
    )
    if account is not None:
        account.notice_seen = True
        db.session.commit()
    return redirect(url_for("portfolio.index"))


@portfolio_bp.get("/account-notice")
@login_required
def pending_account_notice():
    if g.user.role == "admin" or g.account_notice is None:
        return "", 204
    response = make_response(
        render_template("components/account_notice.html", account_notice=g.account_notice)
    )
    response.headers["Cache-Control"] = "no-store"
    return response
