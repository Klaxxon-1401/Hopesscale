"""Public pages and the unauthenticated health probe."""

from __future__ import annotations

from flask import Blueprint, abort, jsonify, redirect, render_template, url_for
from sqlalchemy import select, text

from ..models import ReferralLevelSet, User
from ..utils import is_valid_referral_code, normalize_referral_code

from ..extensions import db, limiter

public_bp = Blueprint("public", __name__)


@public_bp.get("/")
def landing():
    return render_template(
        "public/landing.html",
        active_page="home",
    )


@public_bp.get("/<referral_id>")
def referral_link(referral_id: str):
    """Resolve a public referral ID and pass it into signup."""
    code = normalize_referral_code(referral_id)
    if not is_valid_referral_code(code):
        abort(404)

    referrer = db.session.scalar(select(ReferralLevelSet.id).join(
        User, User.id == ReferralLevelSet.owner_id
    ).where(ReferralLevelSet.code == code, ReferralLevelSet.status == "approved",
            User.status == "active"))
    if referrer is None:
        abort(404)

    return redirect(url_for("auth.signup", ref=code), code=302)


@public_bp.get("/healthz")
@limiter.exempt
def healthz():
    """Liveness/readiness probe; deliberately excludes sensitive detail."""
    try:
        db.session.execute(text("SELECT 1"))
    except Exception:  # pragma: no cover - only hit when the DB is down
        db.session.rollback()
        return jsonify({"status": "unavailable"}), 503
    return jsonify({"status": "ok", "service": "hopesscale"})
