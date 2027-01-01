"""Deterministic development seed data.

All people and balances are fictional. Seed data exists to demonstrate the
tenant scoping, referral graph and ledger state transitions end-to-end.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, time, timedelta, timezone

from flask import current_app
from sqlalchemy import delete, func, or_, select

from .extensions import db
from .models import (
    DepositReferralCommission,
    Investment,
    Referral,
    ReferralCommission,
    ReferralCommission,
    Tenant,
    Transaction,
    User,
    Wallet,
)
from .services.auth import register_user
from .services import referral_sets
from .services.errors import ServiceError
from .services.investments import credit_due_returns, investment_schedule
from .services.wallet import (
    admin_confirm_withdrawal,
    demo_confirm_deposit,
    _record_deposit_request,
    _reserve_withdrawal as reserve_sample_withdrawal,
)
from .utils import add_months, utc_today

DEMO_PEOPLE = (
    ("Hopesscale Administrator", "admin@hopesscale.com", None, "admin"),
    ("Alex Morgan", "alex@hopesscale.test", None, ""),
    ("Maya Chen", "maya@hopesscale.test", "alex@hopesscale.test", "meridian"),
    ("Jonas Reed", "jonas@hopesscale.test", "maya@hopesscale.test", "foundation"),
    ("Priya Shah", "priya@hopesscale.test", "jonas@hopesscale.test", "meridian"),
    ("Leo Park", "leo@hopesscale.test", "priya@hopesscale.test", "summit"),
    ("Noor Haddad", "noor@hopesscale.test", "leo@hopesscale.test", "foundation"),
    ("Elena Rossi", "elena@hopesscale.test", "noor@hopesscale.test", "meridian"),
)

# These are the complete set of legacy fixture identities that the explicit
# reset command may remove. The administrator identity is deliberately omitted.
LEGACY_DEMO_MEMBER_EMAILS = (
    "alex@hopesscale.test", "maya@hopesscale.test", "jonas@hopesscale.test", "priya@hopesscale.test",
    "leo@hopesscale.test", "noor@hopesscale.test", "elena@hopesscale.test", "sam@hopesscale.test",
    "tessa@hopesscale.test", "malik@hopesscale.test", "hana@hopesscale.test", "ravi@hopesscale.test",
    "sofia@hopesscale.test", "ethan@hopesscale.test",
)

# display email, plan, amount in whole dollars, start months ago, deposit dollars
# Demo join dates, in months before today. Ordered so every referrer joined
# before the person they invited, and every member joined before their first
# backdated position opened.
DEMO_JOINED_MONTHS_AGO = {
    "admin@hopesscale.com": 12,
    "alex@hopesscale.test": 12,
    "maya@hopesscale.test": 10,
    "jonas@hopesscale.test": 9,
    "priya@hopesscale.test": 8,
    "leo@hopesscale.test": 7,
    "noor@hopesscale.test": 6,
    "elena@hopesscale.test": 5,
}

DEMO_ACCOUNT_AGES = {
    "alex@hopesscale.test": 4,
    "maya@hopesscale.test": 5,
    "jonas@hopesscale.test": 2,
    "priya@hopesscale.test": 3,
    "leo@hopesscale.test": 2,
    "noor@hopesscale.test": 1,
    "elena@hopesscale.test": 0,
}


def _fund_demo_account(user: User, index: int) -> Transaction:
    deposit = _record_deposit_request(
        user=user,
        amount_cents=100_000,
        network="bsc",
        platform_address=None,
        source_address=_demo_eth_address(index),
    )
    return demo_confirm_deposit(user=user, transaction_id=deposit.id)


def _demo_eth_address(index: int) -> str:
    return "0x" + f"{index + 1:040x}"


def seed_demo() -> bool:
    """Create the demo workspace if it does not exist.

    Returns ``True`` when rows were created, ``False`` when it was already
    seeded. Never call this from production startup.
    """
    if not current_app.config.get("DEMO_MODE"):
        raise RuntimeError("Refusing to seed demo data outside DEMO_MODE.")

    existing = db.session.scalar(select(Tenant).where(Tenant.slug == "hopesscale"))
    if existing is not None:
        return False

    password = current_app.config["DEMO_MEMBER_PASSWORD"]
    users: dict[str, User] = {}

    for index, (name, email, referred_by_email, seed_role) in enumerate(DEMO_PEOPLE):
        referrer = users.get(referred_by_email) if referred_by_email else None
        user_password = secrets.token_urlsafe(32) if seed_role == "admin" else password
        result = register_user(
            full_name=name,
            email=email,
            password=user_password,
            workspace_name="Hopesscale",
            referral_code=referrer.referral_code if referrer else "",
            user_agent="hopesscale-demo-seed",
        )
        users[email] = result.user

        # Set admin role for the admin user
        if seed_role == "admin":
            result.user.role = "admin"

        if email in DEMO_ACCOUNT_AGES:
            deposit = _fund_demo_account(result.user, index)
            _backdate_transaction(deposit, months_ago=DEMO_ACCOUNT_AGES[email])

    alex = users["alex@hopesscale.test"]
    # Backdate registrations and referral edges first. A referrer must exist
    # before the invited member, and both must predate the member's positions.
    for email, months_ago in DEMO_JOINED_MONTHS_AGO.items():
        user = users[email]
        joined_at = datetime.combine(
            add_months(utc_today(), -months_ago), time(8, 0), tzinfo=timezone.utc
        )
        user.created_at = joined_at
        user.updated_at = joined_at
        if user.wallet is not None:
            user.wallet.created_at = joined_at
            user.wallet.updated_at = joined_at
        edge = db.session.scalar(
            select(Referral).where(Referral.referred_user_id == user.id)
        )
        if edge is not None:
            edge.created_at = joined_at
            edge.updated_at = joined_at
    db.session.commit()

    # Backdate investment start dates so the schedule has a credible history,
    # then let the normal catch-up job post all due monthly returns.
    for email, months_ago in DEMO_ACCOUNT_AGES.items():
        user = users[email]
        investments = list(
            db.session.scalars(
                select(Investment)
                .where(Investment.user_id == user.id)
                .order_by(Investment.created_at.asc())
            ).all()
        )
        for investment in investments:
            start = add_months(utc_today(), -months_ago)
            investment.start_on = start
            schedule = investment_schedule(investment)
            investment.matures_on = schedule[-1].due_on
            investment.next_credit_on = schedule[0].due_on
            investment.created_at = datetime.combine(
                start, time(9, 30), tzinfo=timezone.utc
            )
            opened_at = datetime.combine(start, time(9, 30), tzinfo=timezone.utc)
            # Align the opening debit and its referral payouts with the
            # backdated position so the demo statement reads chronologically.
            opening_debit = db.session.scalar(
                select(Transaction).where(
                    Transaction.investment_id == investment.id,
                    Transaction.kind == "investment",
                )
            )
            if opening_debit is not None:
                opening_debit.created_at = opened_at
                opening_debit.settled_at = opened_at
            for commission in db.session.scalars(
                select(ReferralCommission).where(
                    ReferralCommission.investment_id == investment.id
                )
            ).all():
                commission.created_at = opened_at
                payout = db.session.get(Transaction, commission.transaction_id)
                if payout is not None:
                    payout.created_at = opened_at
                    payout.settled_at = opened_at
        db.session.commit()

    credit_due_returns()
    _backdate_return_postings()

    # Seed two requests so the wallet approval workflow is visible immediately.
    pending_deposit = _record_deposit_request(
        user=alex,
        amount_cents=100_000,
        network="bsc",
        platform_address=None,
        source_address=_demo_eth_address(120),
    )
    pending_deposit.created_at = datetime.now(timezone.utc) - timedelta(hours=3)
    db.session.commit()

    reserve_sample_withdrawal(
        user=alex,
        amount_cents=100_00,
        network="bsc",
        destination_address=_demo_eth_address(121),
    )

    return True


def _unique_referral_code() -> str:
    return referral_sets.available_code()


DEMO_SAMPLE_COUNT = 3
DEMO_SAMPLE_KEYS = {
    kind: [f"demo-sample:v2:{kind}:{slot}" for slot in range(1, DEMO_SAMPLE_COUNT + 1)]
    for kind in ("deposit", "withdrawal")
}

# A small completed withdrawal history across demo accounts. These are real
# ledger entries created through the same request and admin confirmation flow
# used by the app, with clearly marked demo external references.
DEMO_PAID_WITHDRAWAL_SAMPLES = (
    ("alex@hopesscale.test", (5_000, 2_500)),
    ("maya@hopesscale.test", (5_000, 2_500)),
    ("jonas@hopesscale.test", (5_000, 2_500)),
    ("priya@hopesscale.test", (5_000, 2_500)),
    ("leo@hopesscale.test", (5_000, 2_500)),
)


def _demo_operations_user(tenant: Tenant) -> User | None:
    user = db.session.scalar(select(User).where(User.email == "alex@hopesscale.test"))
    if user is not None:
        return user
    return db.session.scalar(
        select(User)
        .where(User.tenant_id == tenant.id, User.status == "active")
        .order_by(User.created_at.asc())
    )


def _create_demo_deposit(user: User, *, idempotency_key: str) -> Transaction:
    transaction = _record_deposit_request(
        user=user,
        amount_cents=100_000,
        network="bsc",
        platform_address=None,
        source_address=_demo_eth_address(120),
        transaction_id=f"LOCAL-TEST-BSC-DEMO-{idempotency_key.split(':')[-1].upper()}",
    )
    transaction.idempotency_key = idempotency_key
    transaction.details = {**transaction.details, "demo_sample": True}
    db.session.commit()
    return transaction


def _create_demo_withdrawal(user: User, *, idempotency_key: str) -> Transaction:
    transaction = reserve_sample_withdrawal(
        user=user,
        amount_cents=100_00,
        network="bsc",
        destination_address=_demo_eth_address(121),
    )
    transaction.idempotency_key = idempotency_key
    transaction.details = {**transaction.details, "demo_sample": True}
    db.session.commit()
    return transaction


def _ensure_demo_paid_withdrawals() -> list[str]:
    """Ensure demo members have a few auditable, completed payout rows."""
    today = utc_today()
    payout_dates = []
    for month_offset in range(3):
        month = add_months(today.replace(day=1), -month_offset)
        for day in (10, 25):
            payout_date = month.replace(day=day)
            if payout_date < today:
                payout_dates.append(payout_date)
    payout_dates.sort(reverse=True)
    payout_dates = payout_dates[:2]
    if len(payout_dates) < 2:
        return []

    ensured: list[str] = []
    for email, amounts in DEMO_PAID_WITHDRAWAL_SAMPLES:
        user = db.session.scalar(select(User).where(User.email == email))
        if user is None:
            continue
        local_part = email.split("@", 1)[0]
        for slot, (amount_cents, payout_date) in enumerate(
            zip(amounts, payout_dates), start=1
        ):
            marker = f"demo-paid-payout:v1:{local_part}:{slot}"
            transaction = db.session.scalar(
                select(Transaction).where(
                    Transaction.tenant_id == user.tenant_id,
                    Transaction.idempotency_key == marker,
                )
            )
            created_sample = transaction is None
            if transaction is None:
                try:
                    transaction = reserve_sample_withdrawal(
                        user=user,
                        amount_cents=amount_cents,
                        network="bsc",
                        destination_address=_demo_eth_address(200 + slot),
                        idempotency_key=marker,
                    )
                except ServiceError:
                    db.session.rollback()
                    continue

            was_pending = transaction.status == "pending"
            if was_pending:
                try:
                    transaction = admin_confirm_withdrawal(
                        transaction_id=transaction.id,
                        external_tx_id=f"DEMO-PAYOUT-{local_part.upper()}-{slot}",
                        admin_email="demo-operations@hopesscale.test",
                    )
                except ServiceError:
                    db.session.rollback()
                    continue
            if transaction.status == "completed":
                if created_sample or was_pending:
                    settled_at = datetime.combine(
                        payout_date, time(hour=12), tzinfo=timezone.utc
                    )
                    transaction.created_at = settled_at
                    transaction.settled_at = settled_at
                    transaction.details = {
                        **transaction.details,
                        "demo_sample": True,
                    }
                    db.session.commit()
                ensured.append(transaction.reference)
    return ensured


def ensure_demo_operations() -> dict[str, list[str]]:
    """Keep up to three clearly marked samples in each Operations queue.

    ``seed_demo`` only writes the sample pending deposit/withdrawal on a fresh
    database, so a hosted database seeded by an older build shows an empty
    Operations page. The samples carry stable idempotency keys and are added
    only when the pending queue has fewer than three requests. Processed
    samples are never recreated, and existing customer requests count toward
    the visible queue size.
    """
    if not current_app.config.get("DEMO_MODE"):
        raise RuntimeError("Refusing to seed demo operations outside DEMO_MODE.")

    tenant = db.session.scalar(select(Tenant).where(Tenant.slug == "hopesscale"))
    if tenant is None:
        return {"created": []}

    user = _demo_operations_user(tenant)
    if user is None:
        return {"created": []}
    operations_tenant_id = user.tenant_id

    created: list[str] = []

    for kind, create in (
        ("deposit", _create_demo_deposit),
        ("withdrawal", _create_demo_withdrawal),
    ):
        for marker in DEMO_SAMPLE_KEYS[kind]:
            exists = db.session.scalar(
                select(Transaction.id).where(
                    Transaction.tenant_id == operations_tenant_id,
                    Transaction.idempotency_key == marker,
                )
            )
            if exists is not None:
                continue

            pending_count = db.session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.tenant_id == operations_tenant_id,
                    Transaction.kind == kind,
                    Transaction.status == "pending",
                )
            ) or 0
            if pending_count >= DEMO_SAMPLE_COUNT:
                break

            try:
                transaction = create(user, idempotency_key=marker)
            except ServiceError:
                # e.g. the wallet cannot cover another reserved withdrawal
                db.session.rollback()
                break
            created.append(transaction.reference)

    created.extend(_ensure_demo_paid_withdrawals())
    return {"created": created}


def create_demo_operations() -> dict[str, list[str]]:
    """Add a fresh pair of reviewable samples (manual ``seed-operations``)."""
    if not current_app.config.get("DEMO_MODE"):
        raise RuntimeError("Refusing to seed demo operations outside DEMO_MODE.")

    tenant = db.session.scalar(select(Tenant).where(Tenant.slug == "hopesscale"))
    if tenant is None:
        return {"created": []}
    user = _demo_operations_user(tenant)
    if user is None:
        return {"created": []}

    suffix = uuid.uuid4().hex[:8]
    created: list[str] = []
    for kind, create in (
        ("deposit", _create_demo_deposit),
        ("withdrawal", _create_demo_withdrawal),
    ):
        try:
            transaction = create(
                user, idempotency_key=f"demo-sample:manual:{kind}:{suffix}"
            )
        except ServiceError:
            db.session.rollback()
            continue
        created.append(transaction.reference)
    return {"created": created}



def ensure_demo_accounts(*, preserve_admin: bool = False) -> dict[str, list[str]]:
    """Create or repair demo sign-in accounts on an existing database.

    ``seed_demo`` is a one-shot bootstrap: once the Hopesscale tenant
    exists it returns early, so accounts added to ``DEMO_PEOPLE`` by later
    releases never reach a database seeded by an older build (this is how the
    hosted admin account went missing). This routine is idempotent and safe to
    run on every boot. It fills missing accounts and referral links; existing
    account balances and activity are left alone. Newly added sample affiliates
    receive one demo position so commission levels can be inspected.

    Returns the emails that were created and those that needed repair.
    """
    if not current_app.config.get("DEMO_MODE"):
        raise RuntimeError("Refusing to prepare demo accounts outside DEMO_MODE.")

    tenant = db.session.scalar(select(Tenant).where(Tenant.slug == "hopesscale"))
    if tenant is None:
        # Fresh database: the full seed already creates every demo account.
        seed_demo()
        return {"created": [email for _n, email, _r, _s in DEMO_PEOPLE], "repaired": []}

    password = current_app.config["DEMO_MEMBER_PASSWORD"]
    created: list[str] = []
    repaired: list[str] = []
    users: dict[str, User] = {}

    newly_created: list[str] = []
    for name, email, referred_by_email, seed_role in DEMO_PEOPLE:
        if preserve_admin and email == "admin@hopesscale.com":
            continue
        user = db.session.scalar(select(User).where(User.email == email))

        if user is None:
            role = (
                "admin"
                if seed_role == "admin"
                else "investor" if referred_by_email else "owner"
            )
            user = User(
                tenant_id=tenant.id,
                email=email,
                full_name=name,
                role=role,
                referral_code=_unique_referral_code(),
            )
            user.set_password(
                secrets.token_urlsafe(32) if seed_role == "admin" else password
            )
            db.session.add(user)
            db.session.flush()
            referral_sets.initial_set(user)
            newly_created.append(email)
            db.session.add(
                Wallet(
                    tenant_id=tenant.id,
                    user_id=user.id,
                    available_balance_cents=0,
                    pending_withdrawal_cents=0,
                )
            )
            created.append(email)
        else:
            changed = False
            if seed_role == "admin" and user.role != "admin":
                user.role = "admin"
                changed = True
            if user.status != "active":
                user.status = "active"
                changed = True
            if user.tenant is not None and user.tenant.status != "active":
                user.tenant.status = "active"
                changed = True
            # Member demo credentials may be repaired deterministically. The
            # administrator password is private and must never be reset by a
            # demo-seeding or application-startup routine.
            if seed_role != "admin" and not user.check_password(password):
                user.set_password(password)
                changed = True
            if changed:
                repaired.append(email)

            has_wallet = db.session.scalar(
                select(Wallet.id).where(Wallet.user_id == user.id)
            )
            if not has_wallet:
                db.session.add(
                    Wallet(
                        tenant_id=tenant.id,
                        user_id=user.id,
                        available_balance_cents=0,
                        pending_withdrawal_cents=0,
                    )
                )
                if email not in repaired:
                    repaired.append(email)

        users[email] = user

        referrer = users.get(referred_by_email) if referred_by_email else None
        if referrer is not None:
            edge = db.session.scalar(
                select(Referral).where(Referral.referred_user_id == user.id)
            )
            if edge is None:
                if email in newly_created:
                    from .models import ReferralLevelSet, ReferralMembership
                    initial = db.session.scalar(select(ReferralLevelSet).where(
                        ReferralLevelSet.owner_id == referrer.id, ReferralLevelSet.is_initial.is_(True)))
                    if initial is None:
                        raise ServiceError("Demo referrer's initial set requires review.")
                    db.session.add(ReferralMembership(tenant_id=tenant.id, user_id=user.id,
                        member_tenant_id=user.tenant_id, level_set_id=initial.id,
                        code_used=referrer.referral_code, active=True))
                db.session.add(
                    Referral(
                        tenant_id=tenant.id,
                        referrer_id=referrer.id,
                        referred_user_id=user.id,
                        code_used=referrer.referral_code,
                    )
                )

    db.session.commit()

    # Give newly added demo affiliates a sample position so their ancestors'
    # level rates can be checked in the normal referral and ledger screens.
    for index, email in enumerate(newly_created, start=200):
        user = users[email]
        if email in DEMO_ACCOUNT_AGES:
            _fund_demo_account(user, index)

    return {"created": created, "repaired": repaired}


def reset_demo_members() -> dict[str, list[str]]:
    """Replace seeded customer fixtures and their activity, preserving admin.

    Only the known demo fixture email addresses are eligible for deletion.
    This is an explicit maintenance operation, never part of application boot.
    """
    if not current_app.config.get("DEMO_MODE"):
        raise RuntimeError("Refusing to reset demo data outside DEMO_MODE.")
    if current_app.config.get("ENV_NAME") == "production":
        raise RuntimeError("Refusing to reset demo data in production.")

    tenant = db.session.scalar(select(Tenant).where(Tenant.slug == "hopesscale"))
    if tenant is None:
        seed_demo()
        return {"removed": [], **ensure_demo_accounts(preserve_admin=True)}

    members = list(
        db.session.scalars(
            select(User).where(
                User.email.in_(LEGACY_DEMO_MEMBER_EMAILS),
                User.email != "admin@hopesscale.com",
                User.role != "admin",
            )
        ).all()
    )
    member_ids = [member.id for member in members]
    if member_ids:
        transaction_ids = select(Transaction.id).where(
            Transaction.user_id.in_(member_ids),
        )
        investment_ids = select(Investment.id).where(
            Investment.user_id.in_(member_ids),
        )
        db.session.execute(
            delete(ReferralCommission).where(
                or_(
                    ReferralCommission.beneficiary_id.in_(member_ids),
                    ReferralCommission.source_user_id.in_(member_ids),
                    ReferralCommission.investment_id.in_(investment_ids),
                    ReferralCommission.transaction_id.in_(transaction_ids),
                )
            )
        )
        db.session.execute(
            delete(DepositReferralCommission).where(
                or_(
                    DepositReferralCommission.beneficiary_id.in_(member_ids),
                    DepositReferralCommission.source_user_id.in_(member_ids),
                    DepositReferralCommission.deposit_id.in_(transaction_ids),
                    DepositReferralCommission.transaction_id.in_(transaction_ids),
                )
            )
        )
        db.session.execute(
            delete(Investment).where(
                Investment.user_id.in_(member_ids),
            )
        )
        db.session.execute(
            delete(Transaction).where(
                Transaction.user_id.in_(member_ids),
            )
        )
        db.session.execute(
            delete(Referral).where(
                or_(
                    Referral.referrer_id.in_(member_ids),
                    Referral.referred_user_id.in_(member_ids),
                ),
            )
        )
        for member in members:
            db.session.delete(member)
        db.session.commit()

    # Rebuild the seven-account chain and its example deposits/positions. This
    # leaves the existing admin row, wallet, password, and transactions alone.
    result = ensure_demo_accounts(preserve_admin=True)
    return {"removed": [member.email for member in members], **result}


def _backdate_transaction(transaction: Transaction, *, months_ago: int) -> None:
    timestamp = datetime.now(timezone.utc) - timedelta(days=months_ago * 30)
    transaction.created_at = timestamp
    transaction.settled_at = timestamp
    db.session.add(transaction)
    db.session.commit()


def _backdate_return_postings() -> None:
    """For demo realism, timestamp return credits on their scheduled date."""
    returns = db.session.scalars(
        select(Transaction).where(Transaction.kind == "return")
    ).all()
    for transaction in returns:
        details = transaction.details or {}
        eligible_at = details.get("eligible_at")
        earning_date = details.get("earning_date")
        scheduled = details.get("scheduled_on")
        if eligible_at:
            timestamp = datetime.fromisoformat(eligible_at.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            else:
                timestamp = timestamp.astimezone(timezone.utc)
        elif earning_date or scheduled:
            scheduled_date = datetime.strptime(earning_date or scheduled, "%Y-%m-%d").date()
            timestamp = datetime.combine(scheduled_date, time(10, 0), tzinfo=timezone.utc)
        else:
            continue
        transaction.created_at = timestamp
        transaction.settled_at = timestamp
        if transaction.investment_id:
            investment = db.session.get(Investment, transaction.investment_id)
            if investment and investment.created_at:
                investment.updated_at = timestamp
    db.session.commit()
