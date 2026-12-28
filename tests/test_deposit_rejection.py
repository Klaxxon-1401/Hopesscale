"""Deposit rejection preserves terminal decisions and accounting."""
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Investment, Transaction, Wallet
from app.services import ledger
from app.services.errors import ServiceError
from app.services.investments import create_investment
from app.services.wallet import admin_confirm_deposit, admin_reject_deposit
from tests.conftest import make_user
from tests.test_multiple_investment_accounts import pending_deposit


def test_stale_pending_deposit_cannot_be_rejected_after_approval(app):
    user = make_user(email="stale-deposit@example.com")
    deposit = pending_deposit(user, 100_000)
    deposit_id, reference, user_id = deposit.id, deposit.external_reference, user.id
    # Keep the old ORM instance alive in the rejecting session.
    assert deposit.status == "pending"
    with app.app_context():
        admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test",
                              external_tx_id=reference)
    assert deposit.status == "pending"
    with pytest.raises(ServiceError, match="already been processed"):
        admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "completed"
        assert fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit_id)) == 1
        assert fresh.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.idempotency_key == f"deposit-bonus:{deposit_id}")) == 1
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 5_000


def test_rejection_failure_rolls_back_and_retry_succeeds(app, monkeypatch):
    user = make_user(email="reject-retry@example.com")
    deposit = pending_deposit(user, 100_000)
    deposit_id, user_id = deposit.id, user.id

    def fail():
        raise RuntimeError("injected rejection failure")

    with monkeypatch.context() as patch:
        patch.setattr("app.services.wallet.utcnow", fail)
        with pytest.raises(RuntimeError, match="injected rejection failure"):
            admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "pending"
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 0
        assert fresh.scalar(select(func.count()).select_from(Investment).where(Investment.user_id == user_id)) == 0
    admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    with pytest.raises(ServiceError, match="already been processed"):
        admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "rejected"
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 0


def test_pending_deposit_with_linked_credit_requires_review(app):
    user = make_user(email="linked-credit@example.com")
    deposit = pending_deposit(user, 100_000)
    deposit_id, user_id = deposit.id, user.id
    ledger.credit(wallet=user.wallet, amount_cents=5_000, kind="return", description="Synthetic bonus",
                  details={"credit_type": "deposit_bonus", "deposit_id": str(deposit_id)})
    db.session.commit()
    with pytest.raises(ServiceError, match="manual review"):
        admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "pending"
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 5_000


def test_investment_has_no_fixed_maximum(app):
    from app.constants import TIERS
    from app.forms import InvestmentForm

    amount = 500_000_001
    with app.test_request_context():
        form = InvestmentForm(data={"amount": "5000000.01", "acknowledge": True})
        assert form.validate()
        assert form.amount.cents == amount
    user = make_user(email="large-position@example.com")
    ledger.credit(wallet=user.wallet, amount_cents=amount, kind="return", description="Synthetic funds")
    db.session.commit()
    position = create_investment(user=user, plan_code=user.tier_code, amount_cents=amount)
    assert position.principal_cents == amount
def test_rejection_commit_failure_rolls_back_and_allows_retry(app, monkeypatch):
    user = make_user(email="reject-commit@example.com")
    deposit = pending_deposit(user, 100_000)
    deposit_id, reference, user_id = deposit.id, deposit.external_reference, user.id

    def fail_commit():
        db.session.flush()
        raise RuntimeError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(db.session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        request = fresh.get(Transaction, deposit_id)
        assert request.status == "pending"
        assert (request.details or {}).get("review") != "rejected"
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 0

    admin_reject_deposit(transaction_id=deposit_id, admin_email="admin@example.test")
    with pytest.raises(ServiceError, match="already been processed"):
        admin_confirm_deposit(transaction_id=deposit_id, admin_email="admin@example.test", external_tx_id=reference)
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, deposit_id).status == "rejected"
        assert fresh.scalar(select(func.count()).select_from(Investment).where(
            Investment.source_deposit_id == deposit_id)) == 0
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == user_id)) == 0