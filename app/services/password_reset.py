"""Time-limited password-reset tokens and optional SMTP delivery."""

from __future__ import annotations

import hashlib
import hmac
import smtplib
import ssl
from email.message import EmailMessage
from uuid import UUID

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..extensions import db
from ..models import User

_RESET_SALT = "hopesscale-password-reset-v1"


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=_RESET_SALT)


def _password_fingerprint(user: User) -> str:
    """Bind tokens to the current password so a successful reset invalidates them."""
    return hashlib.sha256(user.password_hash.encode("utf-8")).hexdigest()


def make_password_reset_token(user: User) -> str:
    return _serializer().dumps(
        {"user_id": str(user.id), "password_fingerprint": _password_fingerprint(user)}
    )


def get_user_from_password_reset_token(token: str) -> User | None:
    try:
        payload = _serializer().loads(
            token, max_age=current_app.config["PASSWORD_RESET_TOKEN_MAX_AGE"]
        )
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None

    if not isinstance(payload, dict) or not payload.get("user_id"):
        return None
    try:
        user_id = UUID(str(payload["user_id"]))
    except (TypeError, ValueError):
        return None
    user = db.session.get(User, user_id)
    if user is None or user.status != "active" or user.tenant.status != "active":
        return None
    supplied = str(payload.get("password_fingerprint", ""))
    if not hmac.compare_digest(supplied, _password_fingerprint(user)):
        return None
    return user


def send_password_reset_email(recipient: str, reset_url: str) -> bool:
    """Send reset instructions when SMTP is configured; return False otherwise.

    In tests, the generated URL is retained in a test-only app extension. Local
    development displays the URL on the forgot-password page instead of
    pretending an email was sent. Production never exposes the link in a page.
    """
    if current_app.config.get("ENV_NAME") == "testing":
        current_app.extensions.setdefault("password_reset_test_links", {})[recipient] = reset_url
        return False

    host = current_app.config.get("MAIL_SERVER", "")
    sender = current_app.config.get("MAIL_DEFAULT_SENDER") or current_app.config.get("MAIL_USERNAME")
    if not host or not sender:
        if current_app.config.get("ENV_NAME") != "development":
            current_app.logger.error("Password reset email is unavailable: SMTP is not configured.")
        return False

    message = EmailMessage()
    message["Subject"] = "Reset your Hopesscale password"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        "We received a request to reset your Hopesscale password.\n\n"
        f"Use this link within 30 minutes: {reset_url}\n\n"
        "If you did not request this change, you can ignore this email."
    )

    try:
        port = int(current_app.config.get("MAIL_PORT", 587))
        username = current_app.config.get("MAIL_USERNAME", "")
        password = current_app.config.get("MAIL_PASSWORD", "")
        if current_app.config.get("MAIL_USE_SSL"):
            with smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context()) as server:
                if username:
                    server.login(username, password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if current_app.config.get("MAIL_USE_TLS", True):
                    server.starttls(context=ssl.create_default_context())
                if username:
                    server.login(username, password)
                server.send_message(message)
    except Exception:
        current_app.logger.exception("Password reset email delivery failed.")
        return False
    return True
