"""Admin panel for reviewing and approving wallet operations."""

from __future__ import annotations

import uuid
from collections import defaultdict

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from ..constants import DAILY_GROWTH_CENTS_PER_DEPOSIT, PAYOUT_RUN_DAYS, TIERS
from ..extensions import db
from ..forms import AdminUserForm
from ..models import (
    DepositReferralCommission,
    Investment,
    Referral,
    ReferralCommission,
    Transaction,
    User,
    Wallet,
)
from ..security import admin_required
from ..services.errors import ServiceError
from ..services.investments import investment_schedule
from ..services.payout_forecast import build_payout_forecast
from ..services.referrals import get_referral_overview
from ..utils import (
    add_months,
    basis_points,
    normalize_email,
    normalize_referral_code,
    utc_today,
)
from ..services.wallet import (
    admin_confirm_deposit,
    admin_confirm_withdrawal,
    admin_reject_deposit,
    admin_reject_withdrawal,
    credit_due_deposit_growth,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def _get_pending_deposits():
    """Get all pending deposit transactions."""
    query = select(Transaction).where(
        Transaction.kind == "deposit",
        Transaction.status == "pending",
    )
    return list(
        db.session.scalars(
            query.order_by(Transaction.created_at.desc()).limit(200)
        ).all()
    )


def _get_pending_withdrawals():
    """Get all pending withdrawal transactions."""
    query = select(Transaction).where(
        Transaction.kind == "withdrawal",
        Transaction.status == "pending",
    )
    return list(
        db.session.scalars(
            query.order_by(Transaction.created_at.desc()).limit(200)
        ).all()
    )


@admin_bp.get("")
@admin_required
def dashboard():
    """Admin dashboard showing pending operations across all tenants."""
    pending_deposits = _get_pending_deposits()
    pending_withdrawals = _get_pending_withdrawals()

    # Summary stats
    total_pending_deposits = sum(t.amount_cents for t in pending_deposits)
    total_pending_withdrawals = sum(t.amount_cents for t in pending_withdrawals)

    return render_template(
        "admin/dashboard.html",
        pending_deposits=pending_deposits,
        pending_withdrawals=pending_withdrawals,
        total_pending_deposits=total_pending_deposits,
        total_pending_withdrawals=total_pending_withdrawals,
        active_page="admin",
    )


@admin_bp.get("/finance")
@admin_required
def finance():
    """Site-wide account totals and scheduled payout obligations."""
    today = utc_today()
    accounts = list(db.session.scalars(select(Investment)).all())
    funded_accounts = [account for account in accounts if account.status != "cancelled"]
    active_accounts = [account for account in accounts if account.status == "active"]
    deployed_cents = sum(account.principal_cents for account in funded_accounts)

    completed_deposits = list(
        db.session.scalars(
            select(Transaction).where(
                Transaction.kind == "deposit", Transaction.status == "completed"
            )
        ).all()
    )
    daily_deposit_count = sum(
        1
        for deposit in completed_deposits
        if (deposit.details or {}).get("daily_growth_enabled")
    )
    daily_growth_cents = daily_deposit_count * DAILY_GROWTH_CENTS_PER_DEPOSIT

    wallets = list(db.session.scalars(select(Wallet)).all())
    wallet_available_cents = sum(wallet.available_balance_cents for wallet in wallets)
    wallet_reserved_cents = sum(wallet.pending_withdrawal_cents for wallet in wallets)
    pending_withdrawals = list(
        db.session.scalars(
            select(Transaction).where(
                Transaction.kind == "withdrawal", Transaction.status == "pending"
            )
        ).all()
    )
    withdrawal_net_cents = sum(
        int((tx.details or {}).get("requested_net_cents", tx.amount_cents))
        for tx in pending_withdrawals
    )
    pending_deposit_cents = int(
        db.session.scalar(
            select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
                Transaction.kind == "deposit", Transaction.status == "pending"
            )
        ) or 0
    )
    member_count = int(
        db.session.scalar(
            select(func.count(User.id)).where(User.role != "admin")
        ) or 0
    )

    installments_by_date: dict = defaultdict(int)
    for account in active_accounts:
        for item in investment_schedule(account):
            if item.due_on >= today:
                installments_by_date[item.due_on] += item.amount_cents

    payout_runs = []
    month_start = today.replace(day=1)
    for offset in range(25):
        month = add_months(month_start, offset)
        for payout_day in PAYOUT_RUN_DAYS:
            payout_date = month.replace(day=payout_day)
            if payout_date >= today:
                payout_runs.append(
                    {
                        "date": payout_date,
                        "amount_cents": installments_by_date.get(payout_date, 0),
                    }
                )

    return render_template(
        "admin/finance.html",
        active_page="admin_finance",
        deployed_cents=deployed_cents,
        funded_account_count=len(funded_accounts),
        active_account_count=len(active_accounts),
        member_count=member_count,
        completed_deposit_count=len(completed_deposits),
        daily_deposit_count=daily_deposit_count,
        daily_growth_cents=daily_growth_cents,
        daily_rate_cents=DAILY_GROWTH_CENTS_PER_DEPOSIT,
        wallet_available_cents=wallet_available_cents,
        wallet_reserved_cents=wallet_reserved_cents,
        pending_deposit_cents=pending_deposit_cents,
        pending_withdrawal_count=len(pending_withdrawals),
        withdrawal_net_cents=withdrawal_net_cents,
        payout_runs=payout_runs,
        upcoming_account_payout_cents=sum(installments_by_date.values()),
    )


@admin_bp.post("/deposits/<uuid:transaction_id>/approve")
@admin_required
def approve_deposit(transaction_id: uuid.UUID):
    """Confirm external receipt and credit the user's wallet."""
    try:
        transaction = admin_confirm_deposit(
            transaction_id=transaction_id, admin_email=g.user.email,
            external_tx_id=request.form.get("external_transaction_id", ""),
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        bonus_bps = TIERS[transaction.user.tier_code].spot_bonus_bps
        bonus_cents = basis_points(transaction.amount_cents, bonus_bps)
        flash(
            f"Deposit {transaction.reference} approved. Account {db.session.get(Investment, transaction.investment_id).account_code} opened for {transaction.user.full_name}; a ${bonus_cents / 100:,.2f} spot bonus was added to their wallet.",
            "success",
        )
    return redirect(url_for("admin.dashboard"))


@admin_bp.post("/deposits/<uuid:transaction_id>/reject")
@admin_required
def reject_deposit(transaction_id: uuid.UUID):
    try:
        transaction = admin_reject_deposit(
            transaction_id=transaction_id, admin_email=g.user.email
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        flash(f"Deposit {transaction.reference} rejected.", "success")

    return redirect(url_for("admin.dashboard"))


@admin_bp.post("/withdrawals/<uuid:transaction_id>/approve")
@admin_required
def approve_withdrawal(transaction_id: uuid.UUID):
    """Approve a pending withdrawal. Requires external transaction ID."""
    external_tx_id = request.form.get("external_transaction_id", "").strip()

    if not external_tx_id:
        flash("External transaction ID is required to approve a withdrawal.", "error")
        return redirect(url_for("admin.dashboard"))

    try:
        transaction = admin_confirm_withdrawal(
            transaction_id=transaction_id,
            external_tx_id=external_tx_id,
            admin_email=g.user.email,
        )
    except ServiceError as exc:
        flash(exc.message, "error")
        return redirect(url_for("admin.dashboard"))
    net_cents = transaction.details.get("requested_net_cents", transaction.amount_cents)
    fee_cents = transaction.details.get("service_fee_cents", 0)
    flash(
        f"Withdrawal {transaction.reference} marked sent: ${net_cents / 100:,.2f} to {transaction.user.full_name}; ${fee_cents / 100:,.2f} service fee. External TX: {external_tx_id}",
        "success",
    )

    return redirect(url_for("admin.dashboard"))


@admin_bp.post("/withdrawals/<uuid:transaction_id>/reject")
@admin_required
def reject_withdrawal(transaction_id: uuid.UUID):
    """Reject a pending withdrawal and return funds to available balance."""
    try:
        transaction = admin_reject_withdrawal(
            transaction_id=transaction_id, admin_email=g.user.email
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        flash(
            f"Withdrawal {transaction.reference} (${transaction.amount_cents / 100:,.2f}) rejected for {transaction.user.full_name}. Funds returned to available balance.",
            "success",
        )

    return redirect(url_for("admin.dashboard"))


@admin_bp.get("/users")
@admin_required
def users():
    """List all users across tenants with wallet summary."""
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 25

    query = (
        select(User, Wallet.available_balance_cents, Wallet.pending_withdrawal_cents)
        .outerjoin(Wallet, (Wallet.user_id == User.id) & (Wallet.tenant_id == User.tenant_id))
        .order_by(User.created_at.desc())
    )

    total = db.session.scalar(select(func.count()).select_from(query.subquery()))
    users_with_wallets = list(
        db.session.execute(query.limit(per_page).offset((page - 1) * per_page)).all()
    )
    user_ids = [row[0].id for row in users_with_wallets]
    withdrawal_counts = {
        user_id: {"paid": 0, "pending": 0}
        for user_id in user_ids
    }
    pending_deposit_counts = {user_id: 0 for user_id in user_ids}
    account_counts = {user_id: 0 for user_id in user_ids}
    if user_ids:
        count_rows = db.session.execute(
            select(Transaction.user_id, Transaction.status, func.count(Transaction.id))
            .where(
                Transaction.user_id.in_(user_ids),
                Transaction.kind == "withdrawal",
                Transaction.status.in_(("completed", "pending")),
            )
            .group_by(Transaction.user_id, Transaction.status)
        ).all()
        for user_id, status, count in count_rows:
            withdrawal_counts[user_id]["paid" if status == "completed" else "pending"] = int(count)
        for user_id, count in db.session.execute(
            select(Transaction.user_id, func.count(Transaction.id))
            .where(
                Transaction.user_id.in_(user_ids),
                Transaction.kind == "deposit",
                Transaction.status == "pending",
            )
            .group_by(Transaction.user_id)
        ).all():
            pending_deposit_counts[user_id] = int(count)
        for user_id, count in db.session.execute(
            select(Investment.user_id, func.count(Investment.id))
            .where(
                Investment.user_id.in_(user_ids),
                Investment.source_deposit_id.is_not(None),
            )
            .group_by(Investment.user_id)
        ).all():
            account_counts[user_id] = int(count)

    return render_template(
        "admin/users.html",
        users=users_with_wallets,
        withdrawal_counts=withdrawal_counts,
        pending_deposit_counts=pending_deposit_counts,
        account_counts=account_counts,
        page=page,
        per_page=per_page,
        total=total,
        total_pages=(total + per_page - 1) // per_page,
        active_page="admin_users",
    )


@admin_bp.post("/users/<uuid:user_id>/delete")
@admin_required
def delete_user(user_id: uuid.UUID):
    """Permanently remove a user's profile and its directly owned records."""
    user = db.session.get(User, user_id)
    if user is None:
        flash("User not found.", "error")
        return redirect(url_for("admin.users"))

    if user.role == "admin" and user.status == "active":
        active_admins = db.session.scalar(
            select(func.count(User.id)).where(
                User.role == "admin", User.status == "active"
            )
        ) or 0
        if active_admins <= 1:
            flash("The last active administrator cannot be deleted.", "error")
            return redirect(url_for("admin.users"))

    user_id = user.id
    user_name = user.full_name
    transaction_ids = select(Transaction.id).where(Transaction.user_id == user_id)
    investment_ids = select(Investment.id).where(Investment.user_id == user_id)
    try:
        db.session.execute(
            delete(ReferralCommission).where(
                or_(
                    ReferralCommission.beneficiary_id == user_id,
                    ReferralCommission.source_user_id == user_id,
                    ReferralCommission.investment_id.in_(investment_ids),
                    ReferralCommission.transaction_id.in_(transaction_ids),
                )
            )
        )
        db.session.execute(
            delete(DepositReferralCommission).where(
                or_(
                    DepositReferralCommission.beneficiary_id == user_id,
                    DepositReferralCommission.source_user_id == user_id,
                    DepositReferralCommission.deposit_id.in_(transaction_ids),
                    DepositReferralCommission.transaction_id.in_(transaction_ids),
                )
            )
        )
        db.session.execute(
            delete(Referral).where(
                or_(Referral.referrer_id == user_id, Referral.referred_user_id == user_id)
            )
        )
        db.session.execute(delete(Investment).where(Investment.user_id == user_id))
        db.session.execute(delete(Transaction).where(Transaction.user_id == user_id))
        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("admin_user_delete_failed user_id=%s", user_id)
        flash("The user could not be deleted because related records could not be removed.", "error")
        return redirect(url_for("admin.users"))

    flash(f"Deleted {user_name} and their account records.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<uuid:user_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_user(user_id: uuid.UUID):
    """Edit identity/access fields while preserving the transaction ledger."""
    user = db.session.get(User, user_id)
    if user is None:
        flash("User not found.", "error")
        return redirect(url_for("admin.users"))

    form = AdminUserForm(obj=user)
    if form.validate_on_submit():
        email = normalize_email(form.email.data)
        referral_code = normalize_referral_code(form.referral_code.data)
        email_taken = db.session.scalar(
            select(User.id).where(User.email == email, User.id != user.id)
        )
        code_taken = db.session.scalar(
            select(User.id).where(User.referral_code == referral_code, User.id != user.id)
        )

        if email_taken:
            form.email.errors.append("That email address is already in use.")
        if code_taken:
            form.referral_code.errors.append("That referral code is already in use.")

        active_admins = db.session.scalar(
            select(func.count(User.id)).where(User.role == "admin", User.status == "active")
        ) or 0
        removes_active_admin = (
            user.role == "admin"
            and user.status == "active"
            and (form.role.data != "admin" or form.status.data != "active")
        )
        if removes_active_admin and active_admins <= 1:
            form.role.errors.append("Keep at least one active administrator on the platform.")

        if not form.email.errors and not form.referral_code.errors and not form.role.errors:
            user.full_name = form.full_name.data
            user.email = email
            user.role = form.role.data
            user.tier_code = form.tier_code.data
            user.status = form.status.data
            user.referral_code = referral_code
            if form.new_password.data:
                user.set_password(form.new_password.data)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash("The account could not be saved because one of its unique fields is already in use.", "error")
            else:
                flash(f"Updated account details for {user.full_name}.", "success")
                return redirect(url_for("admin.users"))

    credit_due_deposit_growth(user=user)
    referral = get_referral_overview(user)
    payout_forecast = build_payout_forecast(user=user)
    tier_accounts = list(db.session.scalars(
        select(Investment).where(
            Investment.user_id == user.id,
            Investment.tenant_id == user.tenant_id,
            Investment.source_deposit_id.is_not(None),
        ).order_by(Investment.created_at.desc())
    ).all())
    completed_withdrawals = list(db.session.scalars(
        select(Transaction).where(
            Transaction.user_id == user.id,
            Transaction.tenant_id == user.tenant_id,
            Transaction.kind == "withdrawal",
            Transaction.status == "completed",
        )
        .order_by(Transaction.settled_at.desc(), Transaction.created_at.desc())
    ).all())
    pending_withdrawal_requests = list(db.session.scalars(
        select(Transaction).where(
            Transaction.user_id == user.id,
            Transaction.tenant_id == user.tenant_id,
            Transaction.kind == "withdrawal",
            Transaction.status == "pending",
        )
        .order_by(Transaction.created_at.asc())
    ).all())
    upcoming_payments = []
    for row in payout_forecast:
        for payment_date, amount in row["payments"]:
            upcoming_payments.append(
                {
                    "date": payment_date,
                    "run": payment_date.strftime("%b %d"),
                    "total_cents": amount,
                    "daily_credit_cents": row["daily_credit_cents"],
                    "deposit_count": row["deposit_count"],
                }
            )

    return render_template(
        "admin/user_edit.html",
        form=form,
        user=user,
        referral=referral,
        tier_accounts=tier_accounts,
        completed_withdrawals=completed_withdrawals,
        pending_withdrawal_requests=pending_withdrawal_requests,
        upcoming_payments=upcoming_payments,
        forecast_total_cents=sum(payment["total_cents"] for payment in upcoming_payments),
        upcoming_payout_runs=len(upcoming_payments),
        active_page="admin_users",
    )
