"""Member profile changes awaiting administrator review."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ProfileChangeRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An immutable request record whose status captures the admin decision."""

    __tablename__ = "profile_change_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "tenant_id"], ["users.id", "users.tenant_id"],
            name="fk_profile_change_user_tenant", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewed_by_id"], ["users.id"],
            name="fk_profile_change_reviewer", ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="profile_change_status",
        ),
        CheckConstraint(
            "(status = 'pending' AND reviewed_at IS NULL AND reviewed_by_id IS NULL) "
            "OR (status IN ('approved', 'rejected') AND reviewed_at IS NOT NULL "
            "AND reviewed_by_id IS NOT NULL)",
            name="profile_change_decision_state",
        ),
        Index("ix_profile_change_tenant_status_created", "tenant_id", "status", "created_at"),
        Index(
            "uq_profile_change_one_pending_per_member", "tenant_id", "user_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")

    original_full_name: Mapped[str] = mapped_column(String(80), nullable=False)
    original_email: Mapped[str] = mapped_column(String(255), nullable=False)
    original_mobile_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    requested_full_name: Mapped[str] = mapped_column(String(80), nullable=False)
    requested_email: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_mobile_number: Mapped[str] = mapped_column(String(16), nullable=False)

    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
