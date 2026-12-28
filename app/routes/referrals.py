"""Member referral sets and commission breakdown."""
from flask import Blueprint, flash, g, redirect, render_template, url_for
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
    levels = {row["level"]: [m for m in overview.members if m.level == row["level"]]
              for row in overview.by_level}
    sets = db.session.scalars(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == g.user.id, ReferralLevelSet.tenant_id == g.user.tenant_id
    ).order_by(ReferralLevelSet.is_initial.desc(), ReferralLevelSet.created_at)).all()
    parent = db.session.scalar(select(User).join(
        ReferralLevelSet, ReferralLevelSet.owner_id == User.id
    ).join(ReferralMembership, ReferralMembership.level_set_id == ReferralLevelSet.id).where(
        ReferralMembership.user_id == g.user.id,
        ReferralMembership.tenant_id == g.user.tenant_id, ReferralMembership.active.is_(True)))
    invite_link = url_for("public.referral_link", referral_id=g.user.referral_code, _external=True)
    set_summaries = {item.id: referral_sets.set_summary(g.user, item) for item in sets}
    return render_template("referrals/index.html", overview=overview, level_members=levels,
        set_summaries=set_summaries,
        direct_inviter=parent, invite_link=invite_link, referral_sets=sets, active_page="referrals")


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