"""Pagination for member-scoped financial history queries."""

from flask import request
from sqlalchemy import func, select

from ..extensions import db


def paginate_history(statement, parameter):
    """Bound the offset by the authorized result count before querying rows."""
    per_page = 20
    total = db.session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    last = max(1, (total + per_page - 1) // per_page)
    raw = request.args.get(parameter, "").lstrip("0")
    page = 1
    if len(raw) <= len(str(last)) and raw.isascii() and raw.isdecimal():
        candidate = int(raw)
        if candidate <= last:
            page = candidate

    pagination = db.paginate(statement, page=page, per_page=per_page, count=False, error_out=False)
    pagination.total = total
    return pagination
