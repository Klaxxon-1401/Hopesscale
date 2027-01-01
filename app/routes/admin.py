"""Admin panel for reviewing and approving wallet operations."""

from __future__ import annotations

import uuid

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError

from ..constants import TIERS
from ..extensions import db
from ..forms import (
    AdminUserForm, ProfileChangeDecisionForm, WithdrawalAddressDecisionForm,
)
from ..models import (
    AdminFeeCredit,
    AdminFeeWallet,
    Investment,
    InvestmentReturnAccrual,
    ProfileChangeRequest,
    Transaction,
    Tenant,
    User,
    Wallet,
    WithdrawalAddressChangeRequest,
)
from ..security import admin_required
from ..services.errors import ServiceError
from ..services.wallet import historical_return_links
from ..services.financial_display import is_settled_return_credit, spot_bonus_summary
from ..services.referral_display import classify_referrals
from ..services.investments import payout_accrual_summary
from ..services.payout_forecast import build_daily_return_forecast, build_payout_forecast
from ..services.referrals import get_referral_overview
from ..services import referral_sets
from ..services.profile_changes import decide_profile_change_request
from ..services.withdrawal_addresses import decide_address_change
from ..utils import (
    basis_points,
    normalize_email,
    normalize_referral_code,
    parse_money_to_cents,
    utc_today,
)
from ..services.wallet import (
    admin_confirm_deposit,
    admin_confirm_withdrawal,
    admin_reject_deposit,
    admin_reject_withdrawal,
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


def _get_recent_completed_deposits(limit: int = 50):
    """Get recent approved deposits so they remain visible after leaving the pending queue."""
    query = select(Transaction).where(
        Transaction.kind == "deposit",
        Transaction.status == "completed",
    )
    return list(
        db.session.scalars(
            query.order_by(Transaction.settled_at.desc(), Transaction.created_at.desc()).limit(limit)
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
    completed_deposits = _get_recent_completed_deposits()
    pending_withdrawals = _get_pending_withdrawals()

    # Summary stats
    total_pending_deposits = sum(t.amount_cents for t in pending_deposits)
    total_pending_withdrawals = sum(t.amount_cents for t in pending_withdrawals)
    completed_deposit_total_cents = int(
        db.session.scalar(
            select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
                Transaction.kind == "deposit", Transaction.status == "completed"
            )
        ) or 0
    )
    completed_deposit_count = int(
        db.session.scalar(
            select(func.count(Transaction.id)).where(
                Transaction.kind == "deposit", Transaction.status == "completed"
            )
        ) or 0
    )

    return render_template(
        "admin/dashboard.html",
        pending_deposits=pending_deposits,
        completed_deposits=completed_deposits,
        completed_deposit_total_cents=completed_deposit_total_cents,
        completed_deposit_count=completed_deposit_count,
        pending_withdrawals=pending_withdrawals,
        total_pending_deposits=total_pending_deposits,
        total_pending_withdrawals=total_pending_withdrawals,
        active_page="admin",
    )


@admin_bp.get("/finance")
@admin_required
def finance():
    """Site-wide account totals, daily return credits and withdrawal obligations."""
    today = utc_today()
    accounts = list(db.session.scalars(select(Investment)).all())
    funded_accounts = [account for account in accounts if account.status != "cancelled"]
    active_accounts = [account for account in accounts if account.status == "active"]
    active_principal_cents = sum(account.principal_cents for account in active_accounts)
    completed_transactions = list(db.session.scalars(
        select(Transaction).where(Transaction.status == "completed")
    ).all())
    historical_return_ids, disputed = historical_return_links(user=None)
    bonuses = spot_bonus_summary(completed_transactions, disputed=disputed)
    referrals = classify_referrals(completed_transactions, disputed=disputed)
    level_income_credited_cents = sum(
        row["amount_cents"] for row in referrals.values() if not row["ambiguous"]
    )
    unclassified_referral_cents = sum(
        row["amount_cents"] for row in referrals.values() if row["ambiguous"]
    )
    settled_return_credited_cents = 0
    completed_gross_withdrawals_cents = 0
    for tx in completed_transactions:
        if is_settled_return_credit(tx, historical_return_ids, disputed):
            settled_return_credited_cents += tx.amount_cents
        elif tx.kind == "withdrawal" and tx.direction == "debit":
            completed_gross_withdrawals_cents += tx.amount_cents

    recorded_daily_return_cents = int(db.session.scalar(
        select(func.coalesce(func.sum(InvestmentReturnAccrual.amount_cents), 0))
    ) or 0)
    unsettled_daily_return_cents = int(db.session.scalar(
        select(func.coalesce(func.sum(InvestmentReturnAccrual.amount_cents), 0))
        .select_from(InvestmentReturnAccrual)
        .join(Investment,
              (Investment.id == InvestmentReturnAccrual.investment_id)
              & (Investment.tenant_id == InvestmentReturnAccrual.tenant_id))
        .where(InvestmentReturnAccrual.settlement_id.is_(None),
               InvestmentReturnAccrual.historical_transaction_id.is_(None))
    ) or 0)
    daily_progress_rate_cents = payout_accrual_summary(active_accounts)["daily_rate_cents"]

    wallets = list(db.session.scalars(
        select(Wallet).join(User, User.id == Wallet.user_id).where(User.role != "admin")
    ).all())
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

    payout_runs = build_daily_return_forecast(active_accounts, days=30, start_date=today)
    admin_fee_balance_cents = int(db.session.scalar(
        select(func.coalesce(func.sum(AdminFeeWallet.balance_cents), 0))
    ) or 0)
    admin_fee_credits_cents = int(db.session.scalar(
        select(func.coalesce(func.sum(AdminFeeCredit.amount_cents), 0))
    ) or 0)

    return render_template(
        "admin/finance.html",
        active_page="admin_finance",
        historical_review_count=len(disputed),
        historical_review_cents=sum(tx.amount_cents for tx in completed_transactions
                                    if tx.id in disputed and tx.kind == "return" and tx.direction == "credit"),
        deployed_cents=active_principal_cents,
        active_principal_cents=active_principal_cents,
        funded_account_count=len(funded_accounts),
        active_account_count=len(active_accounts),
        member_count=member_count,
        completed_deposit_count=len(bonuses["verified_deposit_ids"]),
        total_verified_deposits_cents=bonuses["verified_deposit_cents"],
        recorded_daily_return_cents=recorded_daily_return_cents,
        unsettled_daily_return_cents=unsettled_daily_return_cents,
        settled_return_credited_cents=settled_return_credited_cents,
        spot=bonuses,
        level_income_credited_cents=level_income_credited_cents,
        unclassified_referral_cents=unclassified_referral_cents,
        completed_gross_withdrawals_cents=completed_gross_withdrawals_cents,
        daily_progress_rate_cents=daily_progress_rate_cents,
        wallet_available_cents=wallet_available_cents,
        wallet_reserved_cents=wallet_reserved_cents,
        pending_deposit_cents=pending_deposit_cents,
        pending_withdrawal_count=len(pending_withdrawals),
        withdrawal_net_cents=withdrawal_net_cents,
        admin_fee_balance_cents=admin_fee_balance_cents,
        admin_fee_credits_cents=admin_fee_credits_cents,
        payout_runs=payout_runs,
        upcoming_account_payout_cents=sum(row["amount_cents"] for row in payout_runs),
    )


@admin_bp.post("/deposits/<uuid:transaction_id>/approve")
@admin_required
def approve_deposit(transaction_id: uuid.UUID):
    """Approve after an explicit explorer review and record the actual amount received."""
    if request.form.get("review_acknowledged") != "yes":
        flash("Confirm that you reviewed the transfer details before approving this deposit.", "error")
        return redirect(url_for("admin.dashboard"))

    try:
        verified_amount_cents = parse_money_to_cents(request.form.get("verified_amount"))
    except ValueError as exc:
        flash(f"Enter the actual USDT amount received: {exc}", "error")
        return redirect(url_for("admin.dashboard"))

    try:
        transaction = admin_confirm_deposit(
            transaction_id=transaction_id,
            admin_email=g.user.email,
            external_tx_id=request.form.get("external_transaction_id", ""),
            verified_amount_cents=verified_amount_cents,
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        bonus_bps = TIERS[transaction.user.tier_code].spot_bonus_bps
        bonus_cents = basis_points(transaction.amount_cents, bonus_bps)
        investment = db.session.get(Investment, transaction.investment_id)
        account_code = investment.account_code if investment else "new account"
        flash(
            f"Deposit {transaction.reference} approved for the verified amount "
            f"${transaction.amount_cents / 100:,.2f} USDT. Account {account_code} opened "
            f"for {transaction.user.full_name}; ${bonus_cents / 100:,.2f} spot bonus credited.",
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
    verified_deposit_totals = {user_id: 0 for user_id in user_ids}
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
        for user_id, total_cents in db.session.execute(
            select(Transaction.user_id, func.coalesce(func.sum(Transaction.amount_cents), 0))
            .where(
                Transaction.user_id.in_(user_ids),
                Transaction.kind == "deposit",
                Transaction.status == "completed",
            )
            .group_by(Transaction.user_id)
        ).all():
            verified_deposit_totals[user_id] = int(total_cents)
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
        verified_deposit_totals=verified_deposit_totals,
        account_counts=account_counts,
        page=page,
        per_page=per_page,
        total=total,
        total_pages=(total + per_page - 1) // per_page,
        active_page="admin_users",
    )


def _lock_account_management(user_id):
    """Serialize account changes involving administrators."""
    admins = db.session.scalars(
        select(User).where(User.role == "admin").order_by(User.id).with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    user = db.session.scalar(
        select(User).where(User.id == user_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    return user, sum(admin.status == "active" for admin in admins)


@admin_bp.post("/users/<uuid:user_id>/delete")
@admin_bp.post("/users/<uuid:user_id>/deactivate")
@admin_required
def delete_user(user_id: uuid.UUID):
    """Deactivate a member without removing any account or financial records."""
    try:
        user, _ = _lock_account_management(user_id)
        if user is None:
            flash("User not found.", "error")
        elif user.role == "admin":
            flash("Administrator accounts cannot be deactivated here.", "error")
        elif user.status == "suspended":
            flash("This account is already deactivated.", "info")
        else:
            user.status = "suspended"
            db.session.commit()
            flash(f"Deactivated {user.full_name}. Financial records are preserved.", "success")
    finally:
        # Release locks for requests that made no change as well.
        db.session.rollback()
    return redirect(url_for("admin.users"))


@admin_bp.post("/users/<uuid:user_id>/reactivate")
@admin_required
def reactivate_user(user_id: uuid.UUID):
    """Restore an account's active status while retaining its history."""
    try:
        user, _ = _lock_account_management(user_id)
        if user is None:
            flash("User not found.", "error")
        elif user.status == "active":
            flash("This account is already active.", "info")
        else:
            user.status = "active"
            db.session.commit()
            flash(f"Reactivated {user.full_name}.", "success")
    finally:
        db.session.rollback()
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
        user, active_admins = _lock_account_management(user_id)
        if user is None:
            db.session.rollback()
            flash("User not found.", "error")
            return redirect(url_for("admin.users"))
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

        removes_active_admin = (
            user.role == "admin"
            and user.status == "active"
            and (form.role.data != "admin" or form.status.data != "active")
        )
        if removes_active_admin and active_admins <= 1:
            form.role.errors.append("Keep at least one active administrator on the platform.")
        if user.role == "admin" and form.status.data == "suspended":
            form.status.errors.append("Administrator accounts cannot be suspended.")

        if not form.email.errors and not form.referral_code.errors and not form.role.errors and not form.status.errors:
            user.full_name = form.full_name.data
            user.email = email
            user.role = form.role.data
            user.tier_code = form.tier_code.data
            user.status = form.status.data
            try:
                if user.referral_code != referral_code:
                    referral_sets.change_initial_code(user, referral_code, g.user)
            except ServiceError as exc:
                db.session.rollback()
                flash(exc.message, "error")
                return redirect(url_for("admin.edit_user", user_id=user_id))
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
        else:
            db.session.rollback()

    referral = get_referral_overview(user)
    payout_forecast = build_payout_forecast(user=user)
    tier_accounts = list(db.session.scalars(
        select(Investment).where(
            Investment.user_id == user.id,
            Investment.tenant_id == user.tenant_id,
        ).order_by(Investment.created_at.desc())
    ).all())
    financial_history = list(db.session.scalars(
        select(Transaction).where(
            Transaction.user_id == user.id, Transaction.tenant_id == user.tenant_id,
        ).order_by(Transaction.created_at.desc(), Transaction.id)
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
                }
            )

    return render_template(
        "admin/user_edit.html",
        form=form,
        user=user,
        referral=referral,
        tier_accounts=tier_accounts,
        financial_history=financial_history,
        completed_withdrawals=completed_withdrawals,
        pending_withdrawal_requests=pending_withdrawal_requests,
        upcoming_payments=upcoming_payments,
        forecast_total_cents=sum(payment["total_cents"] for payment in upcoming_payments),
        upcoming_payout_runs=len(upcoming_payments),
        active_page="admin_users",
    )


@admin_bp.get("/profile-requests")
@admin_required
def profile_change_requests():
    """Show profile requests to platform administrators for review."""
    items = list(
        db.session.scalars(
            select(ProfileChangeRequest)
            .order_by(
                ProfileChangeRequest.status != "pending",
                ProfileChangeRequest.created_at.desc(),
            )
            .limit(100)
        ).all()
    )
    users_by_id = {
        item.user_id: db.session.get(User, item.user_id)
        for item in items
    }
    return render_template(
        "admin/profile_change_requests.html",
        requests=items,
        users_by_id=users_by_id,
        form=ProfileChangeDecisionForm(),
        active_page="admin_profile_requests",
    )


@admin_bp.post("/profile-requests/<uuid:request_id>")
@admin_required
def decide_profile_change(request_id: uuid.UUID):
    form = ProfileChangeDecisionForm()
    if not form.validate_on_submit():
        flash("Choose an approval or rejection decision.", "error")
        return redirect(url_for("admin.profile_change_requests"))
    try:
        item = decide_profile_change_request(
            request_id=request_id,
            admin=g.user,
            decision=form.decision.data,
            review_note=form.review_note.data,
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        flash(
            "Profile changes approved and applied." if item.status == "approved"
            else "Profile change request rejected; current profile retained.",
            "success",
        )
    return redirect(url_for("admin.profile_change_requests"))


@admin_bp.get("/withdrawal-address-changes")
@admin_required
def withdrawal_address_changes():
    items = list(
        db.session.scalars(
            select(WithdrawalAddressChangeRequest)
            .order_by(
                WithdrawalAddressChangeRequest.status != "pending",
                WithdrawalAddressChangeRequest.created_at.desc(),
            )
            .limit(100)
        ).all()
    )
    user_ids = {item.user_id for item in items}
    user_ids.update(item.reviewed_by_id for item in items if item.reviewed_by_id is not None)
    users_by_id = {user_id: db.session.get(User, user_id) for user_id in user_ids}
    return render_template(
        "admin/withdrawal_address_changes.html",
        requests=items,
        users_by_id=users_by_id,
        form=WithdrawalAddressDecisionForm(),
        active_page="admin_address_changes",
    )


@admin_bp.post("/withdrawal-address-changes/<uuid:request_id>")
@admin_required
def decide_withdrawal_address_change(request_id: uuid.UUID):
    form = WithdrawalAddressDecisionForm()
    if not form.validate_on_submit():
        flash("A rejection reason is required when rejecting an address change.", "error")
        return redirect(url_for("admin.withdrawal_address_changes"))
    try:
        item = decide_address_change(
            request_id=request_id,
            admin=g.user,
            decision=form.decision.data,
            rejection_reason=form.rejection_reason.data,
        )
    except ServiceError as exc:
        flash(exc.message, "error")
    else:
        flash(
            "Withdrawal address change approved." if item.status == "approved"
            else "Withdrawal address change rejected; the existing address remains active.",
            "success",
        )
    return redirect(url_for("admin.withdrawal_address_changes"))

@admin_bp.get("/referral-sets")
@admin_required
def referral_sets_index():
    from ..models import ReferralLevelSet, ReferralMembership, ReferralDepositSnapshot
    sets = db.session.scalars(select(ReferralLevelSet).order_by(
        ReferralLevelSet.created_at.desc()
    )).all()
    section = request.args.get("section", "tree")
    if section not in {"tree", "sets", "corrections", "deposits"}:
        abort(404)
    raw_set_id = request.args.get("set_id")
    selected_set = None
    if raw_set_id:
        try:
            selected_id = uuid.UUID(raw_set_id)
        except (TypeError, ValueError):
            abort(404)
        selected_set = next((item for item in sets if item.id == selected_id), None)
        if selected_set is None:
            abort(404)
    elif sets:
        selected_set = sets[0]
    members = db.session.scalars(select(ReferralMembership)).all()
    reviews = db.session.execute(select(ReferralDepositSnapshot, Transaction).join(
        Transaction, Transaction.id == ReferralDepositSnapshot.deposit_id
    ).where(Transaction.status == "pending")).all()
    previews = {}
    for snapshot, deposit in reviews:
        try:
            chain = referral_sets.recipients_for(db.session.get(User, deposit.user_id))
            previews[snapshot.id] = (chain, referral_sets.attribution_digest(chain))
        except ServiceError:
            previews[snapshot.id] = (None, None)
    users = {u.id: u for u in db.session.scalars(select(User))}
    tree = referral_sets.set_tree(g.user, selected_set, max_levels=None) if selected_set else None
    users_by_id = {str(user_id): user for user_id, user in users.items()}
    sets_by_id = {str(item.id): item for item in sets}
    return render_template("admin/referral_sets.html", sets=sets, members=members,
                           reviews=reviews, previews=previews, users=users,
                           selected_set=selected_set, referral_tree=tree,
                           users_by_id=users_by_id, sets_by_id=sets_by_id, section=section,
                           active_page="admin_referrals")


@admin_bp.post("/referral-sets/<uuid:set_id>/<action>")
@admin_required
def referral_set_action(set_id, action):
    try:
        if action in ("approved", "rejected"):
            referral_sets.review_set(g.user, set_id, action)
        elif action in ("suspend", "resume"):
            referral_sets.set_suspended(g.user, set_id, action == "suspend")
        else:
            raise ServiceError("Invalid referral set action.")
        db.session.commit()
    except ServiceError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    except Exception:
        db.session.rollback()
        raise
    else:
        flash("Referral set updated.", "success")
    return redirect(url_for("admin.referral_sets_index"))


@admin_bp.post("/referral-members/<uuid:member_id>/correct")
@admin_required
def correct_referral_parent(member_id):
    try:
        set_id = uuid.UUID(request.form.get("set_id", ""))
        referral_sets.map_member(
            g.user, member_id, set_id, reason=request.form.get("reason", ""),
            expected_digest=request.form.get("preview_digest", ""),
        )
        db.session.commit()
    except (ValueError, ServiceError) as exc:
        db.session.rollback()
        flash(exc.message if isinstance(exc, ServiceError) else "Invalid referral set.", "error")
    except Exception:
        db.session.rollback()
        raise
    else:
        flash("Referral parent corrected for future requests.", "success")
    return redirect(url_for("admin.referral_mapping"))


@admin_bp.get("/referral-mapping")
@admin_required
def referral_mapping():
    from ..models import ReferralLevelSet, ReferralMembership

    search = (request.args.get("q") or "").strip()[:100]
    mapped_exists = exists(select(ReferralMembership.id).where(
        ReferralMembership.user_id == User.id
    ))
    unmapped = list(db.session.scalars(select(User).where(
        ~mapped_exists,
    ).order_by(User.created_at.desc()).limit(200)).all())
    search_results = []
    search_memberships = {}
    if search:
        pattern = f"%{search}%"
        search_conditions = [
            User.full_name.ilike(pattern), User.email.ilike(pattern),
            User.referral_code.ilike(pattern),
        ]
        try:
            search_conditions.append(User.id == uuid.UUID(search))
        except (TypeError, ValueError):
            pass
        search_results = list(db.session.scalars(select(User).where(or_(
            *search_conditions
        )).order_by(User.full_name, User.email).limit(100)).all())
        if search_results:
            search_memberships = {
                item.user_id: item for item in db.session.scalars(select(ReferralMembership).where(
                    ReferralMembership.user_id.in_([member.id for member in search_results])
                )).all()
            }
    sets = list(db.session.scalars(select(ReferralLevelSet).where(
        ReferralLevelSet.status == "approved"
    ).order_by(ReferralLevelSet.created_at.desc()).limit(500)).all())
    all_sets = list(db.session.scalars(select(ReferralLevelSet)).all())
    all_sets_by_id = {item.id: item for item in all_sets}
    all_users_by_id = {item.id: item for item in db.session.scalars(select(User)).all()}
    tenants = {tenant.id: tenant.name for tenant in db.session.scalars(select(Tenant)).all()}
    preview = None
    raw_member_id = request.args.get("preview_member_id")
    raw_set_id = request.args.get("target_set_id")
    if raw_member_id and raw_set_id:
        try:
            preview = referral_sets.preview_mapping(
                g.user, uuid.UUID(raw_member_id), uuid.UUID(raw_set_id)
            )
        except (ValueError, ServiceError) as exc:
            flash(exc.message if isinstance(exc, ServiceError) else "Choose a valid member and set.", "error")
    return render_template(
        "admin/referral_mapping.html", unmapped_members=unmapped,
        search_results=search_results, search_memberships=search_memberships,
        search=search, referral_sets=sets,
        all_sets_by_id=all_sets_by_id,
        all_users_by_id=all_users_by_id,
        tenants=tenants, preview=preview, active_page="admin_referrals",
    )


@admin_bp.post("/referral-mapping")
@admin_required
def apply_referral_mapping():
    try:
        member_id = uuid.UUID(request.form.get("member_id", ""))
        set_id = uuid.UUID(request.form.get("set_id", ""))
        referral_sets.map_member(
            g.user, member_id, set_id,
            reason=request.form.get("reason", ""),
            expected_digest=request.form.get("preview_digest", ""),
        )
        db.session.commit()
    except (ValueError, ServiceError) as exc:
        db.session.rollback()
        flash(exc.message if isinstance(exc, ServiceError) else "Choose a valid member and set.", "error")
    except IntegrityError:
        db.session.rollback()
        flash("The mapping changed concurrently. Review the hierarchy and try again.", "error")
    except Exception:
        db.session.rollback()
        raise
    else:
        flash("Referral mapping saved. Existing downstream members and historical earnings were preserved.", "success")
    return redirect(url_for("admin.referral_mapping"))


@admin_bp.post("/referral-deposits/<uuid:deposit_id>/review")
@admin_required
def review_referral_deposit(deposit_id):
    try:
        if request.form.get("confirm_review") != "yes":
            raise ServiceError("Confirm the attribution review first.")
        referral_sets.review_snapshot(g.user, deposit_id, request.form.get("digest", ""))
        db.session.commit()
    except ServiceError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    except Exception:
        db.session.rollback()
        raise
    else:
        flash("Pending deposit attribution reviewed.", "success")
    return redirect(url_for("admin.referral_sets_index"))
