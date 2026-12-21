"""Read-only 25-month forecast of tier installments and daily growth."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from ..constants import DAILY_GROWTH_CENTS_PER_DEPOSIT, PAYOUT_RUN_DAYS
from ..extensions import db
from ..models import Investment, Transaction, User
from ..utils import add_months, utc_today
from .investments import investment_schedule


def count_daily_credit_deposits(user: User) -> int:
    """Count this user’s completed deposits that earn daily credits."""
    deposits = db.session.scalars(
        select(Transaction).where(
            Transaction.tenant_id == user.tenant_id,
            Transaction.user_id == user.id,
            Transaction.kind == "deposit",
            Transaction.status == "completed",
        )
    ).all()
    return sum(
        1 for deposit in deposits if deposit.details.get("daily_growth_enabled")
    )


def build_payout_forecast(*, user: User, months: int = 25) -> list[dict]:
    """Forecast scheduled tier installments plus daily deposit credits.

    It includes current investments only and makes no assumption about future
    deposits or positions.
    """
    today = utc_today()
    deposit_count = count_daily_credit_deposits(user)
    daily_credit_cents = deposit_count * DAILY_GROWTH_CENTS_PER_DEPOSIT

    investments = db.session.scalars(
        select(Investment).where(
            Investment.tenant_id == user.tenant_id,
            Investment.user_id == user.id,
            Investment.status == "active",
        )
    ).all()
    returns_by_date: dict[date, int] = {}
    for investment in investments:
        for item in investment_schedule(investment):
            if item.due_on >= today:
                returns_by_date[item.due_on] = (
                    returns_by_date.get(item.due_on, 0) + item.amount_cents
                )

    first_month = date(today.year, today.month, 1)
    last_projected_day = today
    projection: list[dict] = []
    for offset in range(months):
        period = add_months(first_month, offset)
        payment_dates = {period.replace(day=day) for day in PAYOUT_RUN_DAYS}
        payment_dates.update(day for day in returns_by_date if day.replace(day=1) == period)
        payout_values: list[tuple[date, int]] = []
        for payment_date in sorted(payment_dates):
            if payment_date < today:
                continue
            days = (payment_date - last_projected_day).days
            payout_values.append(
                (
                    payment_date,
                    daily_credit_cents * days + returns_by_date.get(payment_date, 0),
                )
            )
            last_projected_day = payment_date

        projection.append(
            {
                "month": period,
                "payments": payout_values,
                "month_total_cents": sum(amount for _, amount in payout_values),
                "deposit_count": deposit_count,
                "daily_credit_cents": daily_credit_cents,
            }
        )
    return projection
