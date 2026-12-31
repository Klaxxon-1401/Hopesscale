"""Verified member withdrawal destinations and administrator-reviewed changes."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class WithdrawalAddress(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The one active, email-OTP-verified destination for a member."""

    __tablename__ = "withdrawal_addresses"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "tenant_id"], ["users.id", "users.tenant_id"],
            name="fk_withdrawal_address_user_tenant", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["verification_challenge_id"], ["email_otp_challenges.id"],
            name="fk_withdrawal_address_otp", ondelete="RESTRICT",
        ),
        UniqueConstraint("user_id", name="uq_withdrawal_address_user"),
        UniqueConstraint("verification_challenge_id", name="uq_withdrawal_address_otp"),
        CheckConstraint("network IN ('bsc', 'tron')", name="withdrawal_address_network"),
        CheckConstraint("status = 'active'", name="withdrawal_address_status"),
        CheckConstraint("length(address) BETWEEN 20 AND 128", name="withdrawal_address_length"),
        Index("ix_withdrawal_address_tenant_status", "tenant_id", "status"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    network: Mapped[str] = mapped_column(String(16), nullable=False)
    address: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verification_challenge_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)


class WithdrawalAddressChangeRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """OTP-verified requested destination and its permanent administrator decision history."""

    __tablename__ = "withdrawal_address_change_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "tenant_id"], ["users.id", "users.tenant_id"],
            name="fk_withdrawal_address_change_user_tenant", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["otp_challenge_id"], ["email_otp_challenges.id"],
            name="fk_withdrawal_address_change_otp", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewed_by_id"], ["users.id"],
            name="fk_withdrawal_address_change_reviewer", ondelete="RESTRICT",
        ),
        UniqueConstraint("otp_challenge_id", name="uq_withdrawal_address_change_otp"),
        CheckConstraint(
            "current_network IN ('bsc', 'tron') AND proposed_network IN ('bsc', 'tron')",
            name="withdrawal_address_change_network",
        ),
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="withdrawal_address_change_status"),
        CheckConstraint("length(current_address) BETWEEN 20 AND 128", name="withdrawal_address_change_current_length"),
        CheckConstraint("length(proposed_address) BETWEEN 20 AND 128", name="withdrawal_address_change_length"),
        CheckConstraint(
            "(status = 'pending' AND reviewed_by_id IS NULL AND reviewed_at IS NULL AND rejection_reason IS NULL) "
            "OR (status = 'approved' AND reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND rejection_reason IS NULL) "
            "OR (status = 'rejected' AND reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL "
            "AND rejection_reason IS NOT NULL AND length(trim(rejection_reason)) > 0)",
            name="withdrawal_address_change_decision_state",
        ),
        Index("ix_withdrawal_address_change_tenant_status_created", "tenant_id", "status", "created_at"),
        Index(
            "uq_withdrawal_address_change_one_pending_per_user", "tenant_id", "user_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    current_network: Mapped[str] = mapped_column(String(16), nullable=False)
    current_address: Mapped[str] = mapped_column(String(128), nullable=False)
    proposed_network: Mapped[str] = mapped_column(String(16), nullable=False)
    proposed_address: Mapped[str] = mapped_column(String(128), nullable=False)
    otp_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    otp_challenge_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
