"""Member-facing profile change requests."""

from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, url_for
from sqlalchemy import select

from ..extensions import db
from ..forms import ProfileChangeRequestForm
from ..models import ProfileChangeRequest
from ..security import login_required
from ..services.errors import ServiceError
from ..services.profile_changes import submit_profile_change_request

profile_bp = Blueprint("profile", __name__)


@profile_bp.route("/profile", methods=["GET", "POST"])
@login_required
def index():
    if g.user.role == "admin":
        return redirect(url_for("admin.users"))
    form = ProfileChangeRequestForm(obj=g.user)
    if form.validate_on_submit():
        try:
            item = submit_profile_change_request(
                user=g.user,
                full_name=form.full_name.data,
                email=form.email.data,
                mobile_number=form.mobile_number.data,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            flash("Your profile change request was submitted for administrator review.", "success")
            return redirect(url_for("profile.index", submitted=str(item.id)))
    requests = list(
        db.session.scalars(
            select(ProfileChangeRequest)
            .where(
                ProfileChangeRequest.tenant_id == g.user.tenant_id,
                ProfileChangeRequest.user_id == g.user.id,
            )
            .order_by(ProfileChangeRequest.created_at.desc())
            .limit(20)
        ).all()
    )
    pending = next((item for item in requests if item.status == "pending"), None)
    if pending:
        form.full_name.data = pending.requested_full_name
        form.email.data = pending.requested_email
        form.mobile_number.data = pending.requested_mobile_number
    return render_template(
        "profile/index.html", form=form, requests=requests, pending=pending, active_page="profile"
    )
