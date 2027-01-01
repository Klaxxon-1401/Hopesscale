"""Referral sets, global membership, immutable deposit attribution and audit."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index,
    Integer, JSON, String, Uuid, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ReferralLevelSet(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "referral_level_sets"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_ref_set_id_tenant"),
        ForeignKeyConstraint(["owner_id", "tenant_id"], ["users.id", "users.tenant_id"],
                             name="fk_ref_set_owner_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["reviewed_by_id"], ["users.id"],
                             name="fk_ref_set_reviewer", ondelete="RESTRICT"),
        CheckConstraint("status IN ('pending','approved','rejected','suspended')", name="ref_set_status"),
        CheckConstraint("status NOT IN ('approved','suspended') OR (code IS NOT NULL AND approved_at IS NOT NULL)",
                        name="ref_set_approved_code"),
        Index("uq_ref_initial_owner", "owner_id", unique=True,
              sqlite_where=text("is_initial = true"), postgresql_where=text("is_initial = true")),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    is_initial: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    code: Mapped[str | None] = mapped_column(String(16), unique=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ReferralMembership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The set owner is the immediate inviter. A member has one incoming edge."""
    __tablename__ = "referral_memberships"
    __table_args__ = (
        ForeignKeyConstraint(["level_set_id", "tenant_id"],
                             ["referral_level_sets.id", "referral_level_sets.tenant_id"],
                             name="fk_ref_member_set_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["user_id", "member_tenant_id"], ["users.id", "users.tenant_id"],
                             name="fk_ref_member_user_tenant", ondelete="RESTRICT"),
        UniqueConstraint("user_id", name="uq_ref_membership_user"),
        Index("ix_ref_membership_member_tenant", "member_tenant_id"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    member_tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    level_set_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    code_used: Mapped[str] = mapped_column(String(16), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ReferralDepositSnapshot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "referral_deposit_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(["deposit_id", "tenant_id"], ["transactions.id", "transactions.tenant_id"],
                             name="fk_ref_snapshot_deposit_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["reviewed_by_id"], ["users.id"],
                             name="fk_ref_snapshot_reviewer", ondelete="RESTRICT"),
        CheckConstraint("state IN ('ready','review')", name="ref_snapshot_state"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    deposit_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    recipients: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ReferralAward(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "referral_awards"
    __table_args__ = (
        ForeignKeyConstraint(["deposit_id", "tenant_id"], ["transactions.id", "transactions.tenant_id"],
                             name="fk_ref_award_deposit_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["beneficiary_id"], ["users.id"],
                             name="fk_ref_award_beneficiary", ondelete="RESTRICT"),
        ForeignKeyConstraint(["beneficiary_id", "beneficiary_tenant_id"], ["users.id", "users.tenant_id"],
                             name="fk_ref_award_beneficiary_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["transaction_id"], ["transactions.id"],
                             name="fk_ref_award_transaction", ondelete="RESTRICT"),
        ForeignKeyConstraint(["transaction_id", "beneficiary_tenant_id"], ["transactions.id", "transactions.tenant_id"],
                             name="fk_ref_award_transaction_tenant", ondelete="RESTRICT"),
        UniqueConstraint("tenant_id", "deposit_id", "beneficiary_id", name="uq_ref_award_deposit_recipient"),
        CheckConstraint("level BETWEEN 1 AND 5", name="ref_award_level"),
        CheckConstraint("rate_bps BETWEEN 0 AND 10000 AND amount_cents > 0", name="ref_award_amount"),
        ForeignKeyConstraint(["level_set_id"], ["referral_level_sets.id"],
                             name="fk_ref_award_set", ondelete="RESTRICT"),
        ForeignKeyConstraint(["level_set_id", "level_set_tenant_id"],
                             ["referral_level_sets.id", "referral_level_sets.tenant_id"],
                             name="fk_ref_award_set_tenant", ondelete="RESTRICT"),
        Index("ix_ref_award_beneficiary_tenant", "beneficiary_tenant_id"),
        Index("ix_ref_award_set_tenant", "level_set_tenant_id"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    deposit_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    beneficiary_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    beneficiary_tenant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    level_set_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    level_set_tenant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    transaction_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True, nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    rate_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ReferralAudit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "referral_audit"
    __table_args__ = (
        ForeignKeyConstraint(["actor_id", "tenant_id"], ["users.id", "users.tenant_id"],
                             name="fk_ref_audit_actor_tenant", ondelete="RESTRICT"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
