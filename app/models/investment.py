"""Investment position model."""

from __future__ import annotations

import secrets
import uuid
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..constants import TIERS
from .base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ACCOUNT_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_account_code() -> str:
    """Return a short, non-ambiguous account identifier for people to read."""
    return "AC-" + "".join(secrets.choice(ACCOUNT_CODE_ALPHABET) for _ in range(8))


if TYPE_CHECKING:  # pragma: no cover
    from .transaction import Transaction
    from .user import User


class Investment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A principal amount allocated to one illustrative monthly-return plan.

    The plan's rate is copied onto the position at purchase time. This is an
    intentional snapshot: later changes to a plan's marketing rate must never
    rewrite the terms of an existing investment.
    """

    __tablename__ = "investments"
    __table_args__ = (
        CheckConstraint("principal_cents > 0", name="investment_principal_positive"),
        CheckConstraint(
            "monthly_rate_bps >= 0 AND monthly_rate_bps <= 10000",
            name="investment_rate_range",
        ),
        CheckConstraint("term_months > 0", name="investment_term_positive"),
        CheckConstraint(
            "months_credited >= 0 AND months_credited <= term_months",
            name="investment_credited_range",
        ),
        CheckConstraint(
            "status IN ('active', 'matured', 'cancelled')", name="investment_status"
        ),
        Index("ix_investments_tenant_user", "tenant_id", "user_id"),
        Index("ix_investments_tenant_next_credit", "tenant_id", "next_credit_on"),
        Index("uq_investments_account_code", "account_code", unique=True),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_deposit_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    account_code: Mapped[str] = mapped_column(
        String(16), nullable=False, default=generate_account_code
    )
    notice_seen: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    plan_code: Mapped[str] = mapped_column(String(32), nullable=False)
    plan_name: Mapped[str] = mapped_column(String(48), nullable=False)
    principal_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    monthly_rate_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_return_base_cents: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Existing positions require an explicit historical reconciliation before
    # entering the new settlement processor.
    return_policy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    return_reconciliation_state: Mapped[str] = mapped_column(
        String(16), default="review", server_default="review", nullable=False,
    )
    return_reconciliation_reference: Mapped[str | None] = mapped_column(String(160), nullable=True)
    accrued_periods: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False,
    )
    term_months: Mapped[int] = mapped_column(Integer, nullable=False)
    months_credited: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # The existing database column name is retained for compatibility, but
    # current deposit-funded accounts use this cursor for completed daily
    # 24-hour return credits rather than twice-monthly installments.
    daily_credits_credited: Mapped[int] = mapped_column(
        "installments_credited", Integer, default=0, server_default="0", nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    start_on: Mapped[date] = mapped_column(Date, nullable=False)
    matures_on: Mapped[date] = mapped_column(Date, nullable=False)
    # For deposit-funded tier accounts this is the UTC date of the next daily
    # 24-hour credit; legacy positions retain their monthly next-credit date.
    next_credit_on: Mapped[date] = mapped_column(Date, nullable=False)

    user: Mapped["User"] = relationship()
    source_deposit: Mapped["Transaction | None"] = relationship(
        foreign_keys=[source_deposit_id]
    )

    @property
    def installments_credited(self) -> int:
        """Backward-compatible alias for the legacy column/attribute name."""
        return self.daily_credits_credited

    @installments_credited.setter
    def installments_credited(self, value: int) -> None:
        self.daily_credits_credited = value

    @property
    def display_plan_name(self) -> str:
        tier = TIERS.get(self.plan_code)
        return tier.name if tier else self.plan_name

    @property
    def payout_days(self) -> tuple[int, int]:
        tier = TIERS.get(self.plan_code)
        return tier.payout_days if tier else (10, 20)

    @property
    def monthly_return_cents(self) -> int | None:
        # Rounded half-up to the nearest cent. Using integer cents avoids
        # floating point drift across many small monthly postings.
        if self.monthly_return_base_cents is not None:
            base_principal_cents = 100_000
            return (
                self.principal_cents * self.monthly_return_base_cents
                + base_principal_cents // 2
            ) // base_principal_cents
        # Missing approved base terms require review. Never infer a new base
        # from the historical rate for automatic payment.
        return None

    @property
    def monthly_rate_percent(self) -> str:
        return f"{self.monthly_rate_bps / 100:.2f}%"

    @property
    def remaining_months(self) -> int:
        return max(0, self.term_months - self.months_credited)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Investment {self.plan_code} {self.principal_cents} user={self.user_id}>"
