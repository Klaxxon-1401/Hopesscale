"""Read-only referral reporting. Only ledger credits contribute money."""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select

from ..extensions import db
from ..models import (
    DepositReferralCommission, Investment, ReferralAward, ReferralCommission,
    ReferralLevelSet, Transaction, User,
)
from ..utils import basis_points
from .payments import demo_mode_enabled


def _indexed(model, ids):
    if not ids:
        return {}
    return {row.id: row for row in db.session.scalars(select(model).where(model.id.in_(ids)))}


def _integer(value):
    if type(value) is int:
        return value
    if (isinstance(value, str) and value.isascii() and value.isdecimal()
            and len(value) <= 5 and not value.startswith("0")):
        return int(value)
    raise ValueError


def _one(values):
    if len(values) != 1:
        raise ValueError
    return next(iter(values))


def _attribute(tx, rows, user_tenants, deposits, investments, sets):
    """Require agreement across all linked records, including conflicting owners."""
    details = tx.details or {}
    if not isinstance(details, dict) or user_tenants[tx.user_id] != tx.tenant_id:
        raise ValueError
    for key, expected in (("beneficiary_id", tx.user_id), ("beneficiary_tenant_id", tx.tenant_id)):
        if key in details and UUID(str(details[key])) != expected:
            raise ValueError
    levels = {_integer(row.level) for row in rows}
    rates = {_integer(row.rate_bps) for row in rows}
    if "level" in details:
        levels.add(_integer(details["level"]))
    if "rate_bps" in details:
        rates.add(_integer(details["rate_bps"]))
    level = _one(levels)
    if not 1 <= level <= 5:
        raise ValueError
    if not rows:
        # A ledger-only level is explicit evidence for that level alone. Never
        # follow an arbitrary source ID in JSON to disclose another user's data.
        if rates or tx.investment_id or any(key in details for key in (
            "source_user_id", "source_deposit_id", "level_set_id", "deposit_amount_cents",
            "investment_id", "source_investment_id", "investment_amount_cents",
            "source_tenant_id", "level_set_tenant_id",
        )):
            raise ValueError
        return {"level": level}

    rate = _one(rates)
    if not 1 <= rate <= 10_000:
        raise ValueError
    deposit_ids, investment_ids, set_ids = set(), set(), set()
    sources, bases = set(), set()
    for row in rows:
        if row.beneficiary_id != tx.user_id or row.amount_cents != tx.amount_cents:
            raise ValueError
        # Older rows without beneficiary workspace evidence are local only.
        if (getattr(row, "beneficiary_tenant_id", None) or row.tenant_id) != tx.tenant_id:
            raise ValueError
        if isinstance(row, ReferralCommission):
            inv = investments[row.investment_id]
            if (inv.user_id, inv.tenant_id) != (row.source_user_id, row.tenant_id):
                raise ValueError
            investment_ids.add(inv.id)
            sources.add((inv.user_id, inv.tenant_id))
            bases.add(inv.principal_cents)
            if inv.source_deposit_id:
                deposit_ids.add(inv.source_deposit_id)
        else:
            deposit_ids.add(row.deposit_id)
            deposit = deposits[row.deposit_id]
            if deposit.tenant_id != row.tenant_id:
                raise ValueError
            if isinstance(row, ReferralAward):
                entry = sets[row.level_set_id]
                if (entry.owner_id != tx.user_id or entry.tenant_id != tx.tenant_id
                        or (row.level_set_tenant_id or row.tenant_id) != entry.tenant_id):
                    raise ValueError
                set_ids.add(entry.id)
            elif row.source_user_id != deposit.user_id:
                raise ValueError
    if deposit_ids:
        deposit = deposits[_one(deposit_ids)]
        info = deposit.details or {}
        if (deposit.kind != "deposit" or deposit.direction != "credit"
                or deposit.status != "completed" or deposit.settled_at is None
                or not isinstance(info, dict)):
            raise ValueError
        verified = info.get("verification_status") == "operator_reviewed"
        if demo_mode_enabled():
            verified |= (info.get("verification_status") == "local_demo_simulated"
                         or info.get("confirmed_by") == "demo-simulation")
        verified_amount = info.get("verified_amount_cents", deposit.amount_cents)
        if not verified or type(verified_amount) is not int or verified_amount != deposit.amount_cents:
            raise ValueError
        sources.add((deposit.user_id, deposit.tenant_id))
        bases.add(deposit.amount_cents)
        if deposit.investment_id:
            inv = investments[deposit.investment_id]
            if (inv.user_id, inv.tenant_id, inv.source_deposit_id) != (
                    deposit.user_id, deposit.tenant_id, deposit.id):
                raise ValueError
            investment_ids.add(inv.id)
            bases.add(inv.principal_cents)
    source_id, tenant_id = _one(sources)
    if source_id == tx.user_id or user_tenants[source_id] != tenant_id:
        raise ValueError
    if len(investment_ids) > 1 or (tx.investment_id and tx.investment_id not in investment_ids):
        raise ValueError
    if len(set_ids) > 1:
        raise ValueError
    if investment_ids and deposit_ids:
        investment = investments[_one(investment_ids)]
        if investment.source_deposit_id not in deposit_ids:
            raise ValueError
    if ("deposit_amount_cents" in details and not deposit_ids
            or "investment_amount_cents" in details and not investment_ids):
        raise ValueError
    for key, valid in (
        ("source_user_id", {source_id}), ("source_deposit_id", deposit_ids),
        ("source_tenant_id", {tenant_id}), ("level_set_tenant_id", {sets[s].tenant_id for s in set_ids}),
        ("level_set_id", set_ids), ("investment_id", investment_ids),
        ("source_investment_id", investment_ids),
    ):
        if key in details and UUID(str(details[key])) not in valid:
            raise ValueError
    for key in ("deposit_amount_cents", "investment_amount_cents"):
        if key in details:
            if type(details[key]) is not int:
                raise ValueError
            bases.add(details[key])
    basis = _one(bases)
    if basis <= 0 or basis_points(basis, rate) != tx.amount_cents:
        raise ValueError
    legacy = any(isinstance(row, ReferralCommission) for row in rows)
    return {
        "level": level, "rate_bps": rate, "source_amount_cents": basis,
        "source_label": "Legacy investment basis" if legacy else "Deposit amount",
        "set_id": next(iter(set_ids), None), "recovered": "level" not in details,
    }


def classify_referrals(transactions, *, user=None, disputed=frozenset()):
    """Batch load evidence by credit ID. Return one display row per transaction."""
    credits = {tx.id: tx for tx in transactions
               if tx.kind == "referral" and tx.direction == "credit" and tx.status == "completed"
               and (user is None or (tx.user_id, tx.tenant_id) == (user.id, user.tenant_id))}
    if not credits:
        return {}
    linked = defaultdict(list)
    for model in (ReferralCommission, DepositReferralCommission, ReferralAward):
        for row in db.session.scalars(select(model).where(model.transaction_id.in_(list(credits)))):
            linked[row.transaction_id].append(row)
    rows = [row for group in linked.values() for row in group]
    investments = _indexed(Investment, {r.investment_id for r in rows if isinstance(r, ReferralCommission)})
    deposit_ids = {r.deposit_id for r in rows if not isinstance(r, ReferralCommission)}
    deposit_ids.update(i.source_deposit_id for i in investments.values() if i.source_deposit_id)
    deposits = _indexed(Transaction, deposit_ids)
    investments.update(_indexed(Investment, {d.investment_id for d in deposits.values() if d.investment_id}))
    sets = _indexed(ReferralLevelSet, {r.level_set_id for r in rows if isinstance(r, ReferralAward)})
    user_ids = ({t.user_id for t in credits.values()} | {d.user_id for d in deposits.values()}
                | {i.user_id for i in investments.values()})
    user_tenants = dict(db.session.execute(
        select(User.id, User.tenant_id).where(User.id.in_(user_ids))
    ).all())
    result = {}
    for tx in credits.values():
        try:
            if tx.id in disputed:
                raise ValueError
            evidence = _attribute(tx, linked[tx.id], user_tenants, deposits, investments, sets)
        except (KeyError, ValueError):
            evidence = {}
        result[tx.id] = {
            "transaction": tx, "amount_cents": tx.amount_cents, "ambiguous": not evidence,
            "level": None, "rate_bps": None, "source_amount_cents": None,
            "source_label": None, "set_id": None, "recovered": False, **evidence,
        }
    return result
