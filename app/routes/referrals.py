"""Member referral sets and commission breakdown."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
import uuid
from sqlalchemy import select

from .history import paginate_history
from ..extensions import db
from ..models import ReferralLevelSet, ReferralMembership, Transaction, User
from ..security import login_required
from ..services.errors import ServiceError
from ..services.referrals import get_referral_overview
from ..services import referral_sets
from ..services.financial_display import credited_earnings_summary, withdrawal_display

referrals_bp = Blueprint("referrals", __name__, url_prefix="/referrals")


@referrals_bp.get("")
@login_required
def index():
    overview = get_referral_overview(g.user)
    credited_earnings = credited_earnings_summary(g.user)
    sets = db.session.scalars(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == g.user.id, ReferralLevelSet.tenant_id == g.user.tenant_id
    ).order_by(ReferralLevelSet.is_initial.desc(), ReferralLevelSet.created_at)).all()
    raw_set_id = request.args.get("set_id")
    if raw_set_id:
        try:
            selected_id = uuid.UUID(raw_set_id)
        except (TypeError, ValueError):
            abort(404)
        selected_set = next((item for item in sets if item.id == selected_id), None)
        if selected_set is None:
            abort(404)
    else:
        selected_set = next((item for item in sets if item.status in {"approved", "suspended"}),
                            sets[0] if sets else None)
    parent = db.session.scalar(select(User).join(
        ReferralLevelSet, ReferralLevelSet.owner_id == User.id
    ).join(ReferralMembership, ReferralMembership.level_set_id == ReferralLevelSet.id).where(
        ReferralMembership.user_id == g.user.id,
        ReferralMembership.member_tenant_id == g.user.tenant_id,
        ReferralMembership.active.is_(True)))
    invite_link = url_for("public.referral_link", referral_id=g.user.referral_code, _external=True)
    set_summaries = {
        item.id: {
            "members": len(referral_sets.downline(g.user, only_set=item.id)),
            "earnings_by_level": credited_earnings["referral_sets"].get(item.id, {}),
        } for item in sets
    }
    tree = referral_sets.set_tree(g.user, selected_set) if selected_set else None
    commission_pagination = paginate_history(
        select(Transaction).where(
            Transaction.tenant_id == g.user.tenant_id,
            Transaction.user_id == g.user.id,
            Transaction.kind == "referral",
            Transaction.direction == "credit",
            Transaction.status == "completed",
        ).order_by(Transaction.created_at.desc(), Transaction.id.desc()),
        "history_page",
    )
    # Use the same classified snapshot for history, totals and recent activity.
    classified = credited_earnings["referrals"]
    commission_history = [classified[tx.id] for tx in commission_pagination.items if tx.id in classified]
    recent_credits = [classified[tx.id] for tx in overview.recent_commissions if tx.id in classified]
    level_rows = [
        {**row, "earnings_cents": credited_earnings["level_income_by_level"][row["level"]]}
        for row in overview.by_level
    ]
    return render_template("referrals/index.html", overview=overview,
        set_summaries=set_summaries,
        direct_inviter=parent, invite_link=invite_link, referral_sets=sets,
        selected_referral_set=selected_set, referral_tree=tree,
        credited_earnings=credited_earnings, level_rows=level_rows,
        eligible_earnings=withdrawal_display(g.user), recent_credits=recent_credits,
        commission_history=commission_history, commission_pagination=commission_pagination,
        active_page="referrals")


@referrals_bp.post("/sets/request")
@login_required
def request_set():
    try:
        referral_sets.request_set(g.user)
        db.session.commit()
    except ServiceError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    except Exception:
        db.session.rollback()
        raise
    else:
        flash("Referral set request submitted for review.", "success")
    return redirect(url_for("referrals.index"))
