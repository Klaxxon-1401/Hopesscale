"""Read-only 25-month forecast of scheduled tier installments."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from ..constants import PAYOUT_RUN_DAYS
from ..extensions import db
from ..models import Investment, User
from ..utils import add_months, utc_today
from .investments import investment_schedule


def build_payout_forecast(*, user: User, months: int = 25) -> list[dict]:
    """Forecast the scheduled installments only, without double-counting daily progress.

    Daily accrual is a display-only breakdown of the same installment amounts.
    """
    today = utc_today()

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
    projection: list[dict] = []
    for offset in range(months):
        period = add_months(first_month, offset)
        payment_dates = {period.replace(day=day) for day in PAYOUT_RUN_DAYS}
        payment_dates.update(day for day in returns_by_date if day.replace(day=1) == period)
        payout_values: list[tuple[date, int]] = []
        for payment_date in sorted(payment_dates):
            if payment_date < today:
                continue
            payout_values.append(
                (
                    payment_date,
                    returns_by_date.get(payment_date, 0),
                )
            )

        projection.append(
            {
                "month": period,
                "payments": payout_values,
                "month_total_cents": sum(amount for _, amount in payout_values),
            }
        )
    return projection
