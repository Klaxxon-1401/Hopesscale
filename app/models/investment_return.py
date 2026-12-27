"""Durable investment accruals and settlement batches."""

import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class InvestmentReturnSettlement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investment_return_settlements"
    __table_args__ = (
        UniqueConstraint("transaction_id", name="uq_return_settlement_transaction"),
        CheckConstraint("amount_cents > 0", name="positive_amount"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True)
    investment_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("investments.id", ondelete="RESTRICT"), nullable=False, index=True)
    settlement_date: Mapped[date] = mapped_column(Date, nullable=False)
    cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    transaction_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False)


class InvestmentReturnAccrual(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investment_return_accruals"
    __table_args__ = (
        UniqueConstraint("investment_id", "period_index", name="uq_return_accrual_period"),
        CheckConstraint("period_index > 0", name="positive_period"),
        CheckConstraint("amount_cents >= 0", name="nonnegative_amount"),
        CheckConstraint("period_ended_at > period_started_at", name="ordered_period"),
        CheckConstraint("settlement_id IS NULL OR historical_transaction_id IS NULL", name="single_payment"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True)
    investment_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("investments.id", ondelete="RESTRICT"), nullable=False, index=True)
    period_index: Mapped[int] = mapped_column(Integer, nullable=False)
    period_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    calculation_version: Mapped[str] = mapped_column(String(32), nullable=False)
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("investment_return_settlements.id", ondelete="RESTRICT"), nullable=True, index=True)
    historical_transaction_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True)
