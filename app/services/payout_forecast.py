"""Read-only forecast of daily return credits over a short rolling window."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Iterable

from sqlalchemy import select

from ..extensions import db
from ..models import Investment, User
from ..utils import utc_today
from .investments import investment_schedule


def build_daily_return_forecast(
    investments: Iterable[Investment],
    *,
    days: int = 30,
    start_date: date | None = None,
) -> list[dict]:
    """Aggregate eligible/unposted daily credits by date for the next ``days``."""
    first_day = start_date or utc_today()
    last_day = first_day + timedelta(days=max(0, days - 1))
    totals: dict[date, int] = defaultdict(int)
    for investment in investments:
        if investment.status != "active":
            continue
        for item in investment_schedule(investment):
            if first_day <= item.due_on <= last_day:
                totals[item.due_on] += item.amount_cents
    return [
        {
            "date": due_date,
            "amount_cents": amount,
            "payments": [(due_date, amount)],
        }
        for due_date, amount in sorted(totals.items())
    ]


def build_payout_forecast(*, user: User, days: int = 30) -> list[dict]:
    """Return the user's next 30 calendar days of daily return credit estimates."""
    investments = db.session.scalars(
        select(Investment).where(
            Investment.tenant_id == user.tenant_id,
            Investment.user_id == user.id,
            Investment.status == "active",
        )
    ).all()
    return build_daily_return_forecast(investments, days=days)
