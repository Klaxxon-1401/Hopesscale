"""Read-only, de-duplicated ledger totals for member financial displays."""

from __future__ import annotations

from datetime import timedelta

from flask import current_app
from sqlalchemy import select

from ..constants import WITHDRAWAL_FEE_BPS, WITHDRAWAL_REQUEST_DAYS
from ..extensions import db
from ..models import Transaction, User
from ..utils import basis_points
from . import wallet
from .errors import ServiceError
from .payments import demo_mode_enabled, validate_destination_address, validate_network
from .referral_display import classify_referrals
from .withdrawal_addresses import active_withdrawal_address


def spot_bonus_summary(transactions: list[Transaction], *, disputed=frozenset()) -> dict:
    """Classify gross credits at one UTC instant, independently of wallet usage."""
    now = wallet._utc_timestamp(wallet.utcnow())
    demo = demo_mode_enabled()
    deposits = {}
    bonuses = {}
    for tx in transactions:
        if tx.status != "completed" or tx.direction != "credit":
            continue
        details = tx.details if isinstance(tx.details, dict) else {}
        if tx.kind == "return" and details.get("credit_type") == "deposit_bonus":
            bonuses[tx.id] = tx
        elif tx.kind == "deposit" and tx.settled_at is not None:
            verified = details.get("verification_status") == "operator_reviewed"
            if demo:
                verified = (verified or details.get("verification_status") == "local_demo_simulated"
                            or details.get("confirmed_by") == "demo-simulation")
            if verified:
                deposits[str(tx.id)] = tx

    # Admin Finance spans workspaces. An ID match alone cannot establish ownership.
    owners = {tx.user_id for tx in bonuses.values()}
    tenants = dict(db.session.execute(
        select(User.id, User.tenant_id).where(User.id.in_(owners))
    ).all()) if owners else {}
    statuses = {}
    amounts = {"vested": 0, "waiting": 0, "review": 0}
    for tx in bonuses.values():
        deposit = deposits.get(str(tx.details.get("deposit_id", "")))
        status = "review"
        if (tx.id not in disputed and deposit is not None and tx.settled_at is not None
                and deposit.user_id == tx.user_id
                and deposit.tenant_id == tx.tenant_id == tenants.get(tx.user_id)
                and tx.details.get("deposit_reference", deposit.reference) == deposit.reference):
            approved = wallet._utc_timestamp(deposit.settled_at)
            if approved <= now:
                status = "vested" if now - approved >= timedelta(hours=24) else "waiting"
        statuses[tx.id] = status
        amounts[status] += tx.amount_cents
    return {
        "verified_deposit_ids": set(deposits),
        "verified_deposit_cents": sum(deposit.amount_cents for deposit in deposits.values()),
        "statuses": statuses,
        "verified_cents": amounts["vested"] + amounts["waiting"],
        "vested_cents": amounts["vested"],
        "waiting_cents": amounts["waiting"],
        "review_cents": amounts["review"],
    }


def withdrawal_display(user: User) -> dict:
    """Add destination checks and payout estimates to the service's net balances."""
    earnings = wallet.eligible_earnings_summary(user)
    address = active_withdrawal_address(user)
    destination_ready = False
    if address is not None:
        try:
            validate_destination_address(address.address, validate_network(address.network))
        except ServiceError:
            pass  # An invalid stored destination also blocks withdrawal preview.
        else:
            destination_ready = True

    # Cash limits, prior gross withdrawals, reservations and review holds are
    # already reflected in these amounts. Scheduled earnings share one bucket.
    spot = earnings["spot_available_cents"] if destination_ready else 0
    scheduled = earnings["scheduled_requestable_cents"] if destination_ready else 0
    gross = spot + scheduled
    fee = basis_points(spot, WITHDRAWAL_FEE_BPS) + basis_points(scheduled, WITHDRAWAL_FEE_BPS)
    return {
        **earnings,
        "address": address,
        "destination_ready": destination_ready,
        "window_open": wallet.utc_today().day in WITHDRAWAL_REQUEST_DAYS,
        "minimum_cents": current_app.config["WITHDRAWAL_MIN_CENTS"],
        "spot_requestable_cents": spot,
        "scheduled_requestable_cents": scheduled,
        "requestable_cents": gross,
        "fee_cents": fee,
        "net_cents": gross - fee,
    }


def net_earnings_cents(credited: dict, portfolio: dict, totals: dict) -> int:
    """Settled returns are already credited and the gross debit includes the fee."""
    return (credited["total_credited_earnings_cents"]
            + portfolio["unsettled_return_cents"]
            - totals["lifetime_withdrawals_cents"])


def member_financial_summary(user: User) -> tuple[dict, dict]:
    totals, transactions = wallet.wallet_totals_and_transactions(user)
    return totals, _credited_earnings_summary(user, transactions)


def credited_earnings_summary(user: User) -> dict:
    return _credited_earnings_summary(user, wallet.completed_reporting_transactions(user))


def is_settled_return_credit(tx: Transaction, historical_return_ids: set, disputed=frozenset()) -> bool:
    if tx.id in disputed or tx.status != "completed" or tx.kind != "return" or tx.direction != "credit":
        return False
    category = (tx.details or {}).get("credit_type")
    return category != "deposit_bonus" and (
        category == "daily_deposit_growth" or tx.id in historical_return_ids
    )


def _credited_earnings_summary(user: User, transactions: list[Transaction]) -> dict:
    """Group each completed ledger credit once without changing eligibility.

    Ambiguous historical credits remain visible as an unclassified amount and
    are not assigned to a new earnings category.
    """
    historical_return_ids, disputed = wallet.historical_return_links(user=user)
    bonuses = spot_bonus_summary(transactions, disputed=disputed)
    levels = {level: 0 for level in range(1, 6)}
    spot = bonuses["verified_cents"]
    settled_returns = ambiguous = 0
    for transaction in transactions:
        if transaction.kind == "return" and transaction.direction == "credit":
            if transaction.id in bonuses["statuses"]:
                continue  # Includes disputed bonuses, reported separately.
            if is_settled_return_credit(transaction, historical_return_ids, disputed):
                settled_returns += transaction.amount_cents
            else:
                ambiguous += transaction.amount_cents

    referrals = classify_referrals(transactions, user=user, disputed=disputed)
    unclassified = recovered = unassigned = 0
    by_set = {}
    for row in referrals.values():
        amount = row["amount_cents"]
        if row["ambiguous"]:
            unclassified += amount
            continue
        level = row["level"]
        levels[level] += amount
        if row["recovered"]:
            recovered += amount
        if row["set_id"] is None:
            unassigned += amount
        else:
            group = by_set.setdefault(row["set_id"], {})
            group[level] = group.get(level, 0) + amount

    referral = sum(levels.values())
    return {
        "spot_bonus_cents": spot,
        "verified_deposit_cents": bonuses["verified_deposit_cents"],
        "settled_return_cents": settled_returns,
        "level_income_cents": referral,
        "referrals": referrals,
        "referral_sets": by_set,
        "unassigned_referral_cents": unassigned,
        "unclassified_referral_cents": unclassified,
        "recovered_referral_cents": recovered,
        "level_income_by_level": levels,
        "total_credited_earnings_cents": spot + settled_returns + referral,
        "ambiguous_earning_cents": ambiguous,
        "spot": bonuses,
        "historical_return_ids": historical_return_ids,
        "disputed_link_ids": disputed,
    }


def referral_commission_history(user: User, transactions: list[Transaction]) -> list[dict]:
    _, disputed = wallet.historical_return_links(user=user)
    return list(classify_referrals(transactions, user=user, disputed=disputed).values())
