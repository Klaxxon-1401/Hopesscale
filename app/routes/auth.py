"""Signup, sign-in and sign-out routes."""

from __future__ import annotations

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import select

from ..extensions import db, limiter
from ..forms import ForgotPasswordForm, LoginForm, ResetPasswordForm, SignupForm
from ..models import ReferralLevelSet, User
from ..security import end_session, load_logged_in_user, start_session
from ..services.auth import _validate_password, authenticate_user, record_login, register_user
from ..services.errors import ServiceError
from ..services.password_reset import (
    get_user_from_password_reset_token,
    make_password_reset_token,
    send_password_reset_email,
)
from ..utils import is_valid_referral_code, normalize_email, normalize_referral_code, safe_redirect_target

auth_bp = Blueprint("auth", __name__)


def _home_for_user(user: User) -> str:
    """Return the correct landing page for the signed-in role."""
    if user.role == "admin":
        return url_for("admin.dashboard")
    return url_for("dashboard.index")


def _referrer_preview(code: str) -> User | None:
    normalized = normalize_referral_code(code)
    if not is_valid_referral_code(normalized):
        return None
    return db.session.scalar(
        select(User).join(ReferralLevelSet, ReferralLevelSet.owner_id == User.id).where(
            ReferralLevelSet.code == normalized, ReferralLevelSet.status == "approved",
            User.status == "active",
        )
    )


@auth_bp.route("/signup", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def signup():
    if g.user is not None:
        return redirect(_home_for_user(g.user))

    form = SignupForm()
    invite_param = request.args.get("ref", "")
    if request.method == "GET" and invite_param:
        form.referral_code.data = normalize_referral_code(invite_param)

    if form.validate_on_submit():
        try:
            result = register_user(
                full_name=form.full_name.data,
                email=form.email.data,
                password=form.password.data,
                workspace_name=f"{form.full_name.data[:52]} account",
                referral_code=form.referral_code.data,
                tier_code=form.tier_code.data,
                user_agent=request.user_agent.string,
            )
        except ServiceError as exc:
            flash(exc.message, "error")
        else:
            start_session(result.user)
            record_login(result.user)
            session["first_dashboard_visit"] = True
            flash("Your account is ready.", "success")
            return redirect(url_for("dashboard.index"))

    preview = _referrer_preview(form.referral_code.data or invite_param)
    return (
        render_template(
            "auth/signup.html",
            form=form,
            referrer_preview=preview,
            invite_code=normalize_referral_code(form.referral_code.data or invite_param),
            active_page="signup",
        ),
        200,
    )


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute; 40 per hour", methods=["POST"])
def login():
    if g.user is not None:
        return redirect(_home_for_user(g.user))

    form = LoginForm()
    next_target = safe_redirect_target(
        request.values.get("next") or request.args.get("next")
    )

    if form.validate_on_submit():
        user = authenticate_user(form.email.data, form.password.data)
        if user is None:
            # Generic response: do not disclose whether an account exists.
            flash("Email or password is incorrect.", "error")
        else:
            start_session(user)
            first_login = user.last_login_at is None
            record_login(user)
            if first_login:
                session["first_dashboard_visit"] = True
            greeting = "Welcome" if first_login else "Welcome back"
            flash(f"{greeting}, {user.first_name}.", "success")
            home = _home_for_user(user)
            # Do not send administrators back into a customer page after
            # authentication. Preserve `next` only for admin destinations.
            if next_target and (user.role != "admin" or next_target.startswith("/admin")):
                home = next_target
            return redirect(home)

    return render_template(
        "auth/login.html",
        form=form,
        next_target=next_target or "",
        active_page="login",
    )


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    """Request a time-limited password reset without disclosing account status."""
    if g.user is not None:
        return redirect(_home_for_user(g.user))

    form = ForgotPasswordForm()
    dev_reset_url = None
    if form.validate_on_submit():
        normalized_email = normalize_email(form.email.data)
        user = db.session.scalar(select(User).where(User.email == normalized_email))
        if user is not None and user.status == "active" and user.tenant.status == "active":
            token = make_password_reset_token(user)
            reset_url = url_for("auth.reset_password", token=token, _external=True)
            send_password_reset_email(user.email, reset_url)
            if current_app.config.get("ENV_NAME") == "development":
                # Local-only convenience: no SMTP service is needed to test the flow.
                dev_reset_url = reset_url
        flash(
            "If an active Hopesscale account matches that email, reset instructions will be available shortly.",
            "success",
        )

    return render_template(
        "auth/forgot_password.html",
        form=form,
        dev_reset_url=dev_reset_url,
        active_page="login",
    )


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token: str):
    """Accept a valid, time-limited reset token and replace the user's password."""
    if g.user is not None:
        return redirect(_home_for_user(g.user))

    user = get_user_from_password_reset_token(token)
    if user is None:
        return render_template(
            "auth/reset_password.html",
            form=None,
            invalid_token=True,
            active_page="login",
        ), 400

    form = ResetPasswordForm()
    if form.validate_on_submit():
        try:
            _validate_password(form.password.data)
        except ServiceError as exc:
            form.password.errors.append(exc.message)
        else:
            user.set_password(form.password.data)
            db.session.commit()
            flash("Your password has been updated. Please sign in.", "success")
            return redirect(url_for("auth.login"))

    return render_template(
        "auth/reset_password.html",
        form=form,
        invalid_token=False,
        active_page="login",
    )


@auth_bp.post("/logout")
def logout():
    end_session()
    flash("You have been signed out.", "success")
    return redirect(url_for("public.landing"))
