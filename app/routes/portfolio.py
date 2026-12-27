"""Portfolio overview, allocation form and account notifications."""

from __future__ import annotations

import uuid

from flask import Blueprint, flash, g, make_response, redirect, render_template, url_for
from sqlalchemy import select

from ..constants import TIERS
from ..extensions import db, limiter
from ..forms import InvestmentForm
from ..models import Investment
from ..security import login_required
from ..services.errors import ServiceError
from ..services.investments import (
    create_investment,
    investment_schedule,
    portfolio_summary,
)
from ..services.referrals import total_referral_earnings
from ..services.wallet import wallet_totals, eligible_earnings_summary

portfolio_bp = Blueprint("portfolio", __name__, url_prefix="/portfolio")


def _portfolio_context(form: InvestmentForm) -> dict:
    summary = portfolio_summary(g.user)
    eligible_earnings = eligible_earnings_summary(g.user)
    schedules = {
        investment.id: investment_schedule(investment, include_paid=False)[:4]
        for investment in summary["active"]
    }
    complete_schedules = {
        investment.id: investment_schedule(investment, include_paid=True)
        for investment in summary["investments"]
    }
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
    return {
        "summary": summary,
        "schedules": schedules,
        "schedule_counts": schedule_counts,
        "paid_counts": paid_counts,
        "schedule_totals": schedule_totals,
        "form": form,
        "totals": wallet_totals(g.user),
        "referral_earnings_cents": total_referral_earnings(g.user),
        "eligible_earnings": eligible_earnings,
        "cumulative_earnings_cents": (
            eligible_earnings["spot_bonus_cents"]
            + eligible_earnings["daily_return_earned_cents"]
            + eligible_earnings["referral_commission_cents"]
        ),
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
