"""Administrative service-fee wallet and its append-only credit ledger."""

from __future__ import annotations

import uuid

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AdminFeeWallet(TimestampMixin, Base):
    __tablename__ = "admin_fee_wallets"
    __table_args__ = (
        CheckConstraint("balance_cents >= 0", name="admin_fee_wallet_nonnegative"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True
    )
    balance_cents: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)


class AdminFeeCredit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "admin_fee_credits"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="admin_fee_credit_positive"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("admin_fee_wallets.tenant_id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )
    withdrawal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False, unique=True,
    )
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
