"""Persisted, one-use email verification challenges."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class EmailOTPChallenge(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "email_otp_challenges"
    __table_args__ = (
        CheckConstraint("purpose IN ('registration', 'login', 'withdrawal')", name="email_otp_purpose"),
        CheckConstraint("context_kind IN ('registration', 'login', 'withdrawal_address', 'withdrawal_request', 'legacy')", name="email_otp_context_kind"),
        CheckConstraint("attempt_count >= 0 AND attempt_count <= max_attempts", name="email_otp_attempts"),
        Index("ix_email_otp_user_purpose_created", "tenant_id", "user_id", "purpose", "created_at"),
        Index(
            "uq_email_otp_one_active_purpose",
            "tenant_id", "user_id", "purpose", "context_kind",
            unique=True,
            sqlite_where=text("consumed_at IS NULL AND invalidated_at IS NULL"),
            postgresql_where=text("consumed_at IS NULL AND invalidated_at IS NULL"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    # Separates withdrawal-address verification from withdrawal authorization.
    context_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="login")
    context_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
