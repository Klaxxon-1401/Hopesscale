"""Email OTP issuance, delivery, resend and one-use verification."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from uuid import UUID, uuid4

from flask import current_app
from sqlalchemy import select

from ..extensions import db
from ..models import EmailOTPChallenge, User

OTP_TTL = timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN = timedelta(seconds=60)


class OTPError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _context_digest(context_kind: str, context: str | None) -> str | None:
    if context is None:
        return None
    key = current_app.config["SECRET_KEY"].encode()
    payload = f"hopesscale-email-otp-context-v1:{context_kind}:{context}".encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _digest(challenge_id: UUID, purpose: str, code: str, context_kind: str, context: str | None = None) -> str:
    context_part = f":{context_kind}:{context}" if context is not None else f":{context_kind}"
    payload = f"hopesscale-email-otp-v2:{challenge_id}:{purpose}:{code}{context_part}".encode()
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _send_code(recipient: str, code: str, purpose: str, context_kind: str | None = None) -> bool:
    if current_app.config.get("ENV_NAME") == "testing":
        current_app.extensions.setdefault("email_otp_test_outbox", {})[recipient] = code
        return True
    host = current_app.config.get("MAIL_SERVER", "")
    sender = current_app.config.get("MAIL_DEFAULT_SENDER") or current_app.config.get("MAIL_USERNAME")
    if not host or not sender:
        current_app.logger.error("Email OTP delivery is unavailable: SMTP is not configured.")
        return False
    message = EmailMessage()
    if purpose == "registration":
        subject = "Verify your Hopesscale email"
    elif purpose == "withdrawal" and context_kind == "withdrawal_address":
        subject = "Verify your Hopesscale withdrawal address"
    elif purpose == "withdrawal":
        subject = "Verify your Hopesscale withdrawal request"
    else:
        subject = "Your Hopesscale sign-in code"
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"Your Hopesscale verification code is {code}. It expires in 10 minutes. "
        "If you did not request this code, you can ignore this message."
    )
    try:
        port = int(current_app.config.get("MAIL_PORT", 465))
        username = current_app.config.get("MAIL_USERNAME", "")
        password = current_app.config.get("MAIL_PASSWORD", "")
        if current_app.config.get("MAIL_USE_SSL", True):
            with smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context()) as server:
                if username:
                    server.login(username, password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if current_app.config.get("MAIL_USE_TLS", False):
                    server.starttls(context=ssl.create_default_context())
                if username:
                    server.login(username, password)
                server.send_message(message)
    except Exception:
        current_app.logger.error("Email OTP delivery failed.")
        return False
    return True


def issue_challenge(
    user: User,
    purpose: str,
    *,
    resend_challenge_id: UUID | None = None,
    context: str | None = None,
    context_kind: str | None = None,
) -> EmailOTPChallenge:
    if purpose not in {"registration", "login", "withdrawal"}:
        raise OTPError("This verification request is not valid.")
    context_kind = context_kind or purpose
    allowed_kinds = {"registration", "login", "withdrawal_address", "withdrawal_request"}
    if context_kind not in allowed_kinds or (purpose != "withdrawal" and context_kind != purpose):
        raise OTPError("This verification request is not valid.")
    now = _now()
    try:
        db.session.execute(
            select(User).where(User.id == user.id, User.tenant_id == user.tenant_id).with_for_update()
        ).scalar_one()
        active = db.session.scalar(
            select(EmailOTPChallenge).where(
                EmailOTPChallenge.user_id == user.id,
                EmailOTPChallenge.tenant_id == user.tenant_id,
                EmailOTPChallenge.purpose == purpose,
                EmailOTPChallenge.context_kind == context_kind,
                EmailOTPChallenge.consumed_at.is_(None),
                EmailOTPChallenge.invalidated_at.is_(None),
            ).order_by(EmailOTPChallenge.created_at.desc()).with_for_update()
        )
        if resend_challenge_id is not None:
            if active is None or active.id != resend_challenge_id:
                raise OTPError("This verification request has expired. Start again.")
            if now - _aware(active.issued_at) < OTP_RESEND_COOLDOWN:
                raise OTPError("Please wait 60 seconds before requesting another code.")
        if active is not None:
            active.invalidated_at = now
        challenge_id = uuid4()
        code = f"{secrets.randbelow(1_000_000):06d}"
        challenge = EmailOTPChallenge(
            id=challenge_id,
            tenant_id=user.tenant_id,
            user_id=user.id,
            purpose=purpose,
            context_kind=context_kind,
            context_digest=_context_digest(context_kind, context),
            code_digest=_digest(challenge_id, purpose, code, context_kind, context),
            issued_at=now,
            expires_at=now + OTP_TTL,
            attempt_count=0,
            max_attempts=OTP_MAX_ATTEMPTS,
        )
        db.session.add(challenge)
        db.session.commit()
    except OTPError:
        db.session.rollback()
        raise
    except Exception:
        db.session.rollback()
        raise
    if not _send_code(user.email, code, purpose, context_kind):
        raise OTPError("We could not send a verification email. Please try again shortly.")
    return challenge


def verify_challenge(
    challenge_id: UUID, purpose: str, supplied_code: str, *, context: str | None = None,
    context_kind: str | None = None, commit: bool = True,
) -> User:
    now = _now()
    context_kind = context_kind or purpose
    try:
        challenge = db.session.scalar(
            select(EmailOTPChallenge).where(
                EmailOTPChallenge.id == challenge_id,
                EmailOTPChallenge.purpose == purpose,
            ).with_for_update()
        )
        if challenge is None or challenge.consumed_at is not None or challenge.invalidated_at is not None:
            raise OTPError("This verification code is no longer valid. Request a new code.")
        if challenge.context_kind != context_kind or not hmac.compare_digest(
            challenge.context_digest or "", _context_digest(context_kind, context) or ""
        ):
            raise OTPError("This verification code belongs to a different request.")
        if _aware(challenge.expires_at) <= now:
            challenge.invalidated_at = now
            db.session.commit()
            raise OTPError("That verification code has expired. Request a new code.")
        if challenge.attempt_count >= OTP_MAX_ATTEMPTS:
            challenge.invalidated_at = now
            db.session.commit()
            raise OTPError("The maximum number of attempts was reached. Request a new code.")
        valid_shape = len(supplied_code) == 6 and supplied_code.isascii() and supplied_code.isdigit()
        correct = valid_shape and hmac.compare_digest(
            challenge.code_digest, _digest(challenge.id, purpose, supplied_code, context_kind, context)
        )
        if not correct:
            challenge.attempt_count += 1
            exhausted = challenge.attempt_count >= OTP_MAX_ATTEMPTS
            if exhausted:
                challenge.invalidated_at = now
            db.session.commit()
            if exhausted:
                raise OTPError("The maximum number of attempts was reached. Request a new code.")
            raise OTPError("That verification code is incorrect.")
        user = db.session.scalar(
            select(User).where(User.id == challenge.user_id, User.tenant_id == challenge.tenant_id)
        )
        if user is None or user.status != "active" or user.tenant.status != "active":
            challenge.invalidated_at = now
            db.session.commit()
            raise OTPError("This account cannot be verified. Please contact support.")
        challenge.consumed_at = now
        if user.email_verified_at is None:
            user.email_verified_at = now
        if commit:
            db.session.commit()
        return user
    except OTPError:
        db.session.rollback()
        raise
    except Exception:
        db.session.rollback()
        raise
