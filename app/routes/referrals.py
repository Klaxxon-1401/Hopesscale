"""Member referral sets and commission breakdown."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
import uuid
from sqlalchemy import select

from ..extensions import db
from ..models import ReferralLevelSet, ReferralMembership, User
from ..security import login_required
from ..services.errors import ServiceError
from ..services.referrals import get_referral_overview
from ..services import referral_sets

referrals_bp = Blueprint("referrals", __name__, url_prefix="/referrals")


@referrals_bp.get("")
@login_required
def index():
    overview = get_referral_overview(g.user)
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
    set_summaries = {item.id: referral_sets.set_summary(g.user, item) for item in sets}
    tree = referral_sets.set_tree(g.user, selected_set) if selected_set else None
    return render_template("referrals/index.html", overview=overview,
        set_summaries=set_summaries,
        direct_inviter=parent, invite_link=invite_link, referral_sets=sets,
        selected_referral_set=selected_set, referral_tree=tree, active_page="referrals")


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
