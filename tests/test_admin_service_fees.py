"""Gross withdrawal, fee-wallet and refund accounting regressions."""

from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import AdminFeeCredit, AdminFeeWallet
from app.services.errors import ServiceError
from app.services.service_fees import credit_withdrawal_fee
from app.models import Transaction, Wallet
from app.services.ledger import credit
from app.services.wallet import (
    admin_confirm_withdrawal,
    admin_reject_withdrawal,
    request_withdrawal,
    wallet_totals,
    eligible_earnings_summary,
)
from tests.conftest import make_user


@pytest.fixture
def funded_member(app, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    member = make_user(email="fee-member@example.com")
    credit(wallet=member.wallet, amount_cents=20_000, kind="return",
           description="Test earnings", details={"credit_type": "daily_deposit_growth"})
    db.session.commit()
    return member


def withdraw(member, amount):
    return request_withdrawal(
        user=member, amount_cents=amount, network="bsc",
        destination_address="0x" + "cd" * 20,
    )


@pytest.mark.parametrize(("gross", "fee", "net"), [
    (1_500, 30, 1_470),
    (10_000, 200, 9_800),
    (1_524, 30, 1_494),
    (1_525, 31, 1_494),
])
def test_approved_fee_is_credited_once(funded_member, gross, fee, net):
    member = funded_member
    request = withdraw(member, gross)
    assert request.amount_cents == gross
    assert request.details["requested_gross_cents"] == gross
    assert request.details["requested_net_cents"] == net
    assert request.details["service_fee_cents"] == fee
    assert wallet_totals(member)["available_cents"] == 20_000 - gross
    assert wallet_totals(member)["pending_cents"] == gross
    assert db.session.get(AdminFeeWallet, member.tenant_id) is None

    admin_confirm_withdrawal(
        transaction_id=request.id, external_tx_id="TEST-PAYOUT", admin_email="admin@example.test"
    )
    assert wallet_totals(member)["available_cents"] == 20_000 - gross
    assert wallet_totals(member)["pending_cents"] == 0
    assert request.details["sent_net_cents"] == net
    assert db.session.get(AdminFeeWallet, member.tenant_id).balance_cents == fee
    assert db.session.scalar(select(func.count(AdminFeeCredit.id))) == 1
    credit_withdrawal_fee(request)
    db.session.commit()
    assert db.session.get(AdminFeeWallet, member.tenant_id).balance_cents == fee
    with pytest.raises(ServiceError, match="already been processed"):
        admin_confirm_withdrawal(
            transaction_id=request.id, external_tx_id="TEST-PAYOUT", admin_email="admin@example.test"
        )
    assert db.session.get(AdminFeeWallet, member.tenant_id).balance_cents == fee


def test_rejection_releases_gross_without_admin_credit(funded_member):
    member = funded_member
    request = withdraw(member, 10_000)
    admin_reject_withdrawal(transaction_id=request.id, admin_email="admin@example.test")
    assert wallet_totals(member)["available_cents"] == 20_000
    assert wallet_totals(member)["pending_cents"] == 0
    assert db.session.get(AdminFeeWallet, member.tenant_id) is None
    assert db.session.scalar(select(func.count(AdminFeeCredit.id))) == 0


def test_full_available_balance_can_be_requested(funded_member):
    request = withdraw(funded_member, 20_000)
    assert request.details["requested_net_cents"] == 19_600
    assert request.details["service_fee_cents"] == 400
    assert wallet_totals(funded_member)["available_cents"] == 0


def test_requestable_amount_respects_window_minimum_and_reservations(funded_member, monkeypatch):
    member = funded_member
    assert eligible_earnings_summary(member)["scheduled_requestable_cents"] == 20000
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 11))
    assert eligible_earnings_summary(member)["scheduled_requestable_cents"] == 0
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    withdraw(member, 19000)
    summary = eligible_earnings_summary(member)
    assert summary["scheduled_available_cents"] == 1000
    assert summary["scheduled_requestable_cents"] == summary["requestable_cents"] == 0


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_direct_fee_credit_requires_completed_withdrawal(funded_member, status):
    request = withdraw(funded_member, 3000)
    if status == "rejected":
        admin_reject_withdrawal(transaction_id=request.id, admin_email="admin@example.test")
    with pytest.raises(ServiceError, match="completed"):
        credit_withdrawal_fee(request)
    assert db.session.scalar(select(func.count(AdminFeeCredit.id))) == 0
    assert db.session.get(AdminFeeWallet, funded_member.tenant_id) is None


@pytest.mark.parametrize("metadata", [
    {}, {"service_fee_cents": 60}, {"requested_net_cents": 2940},
    {"service_fee_cents": 0, "requested_net_cents": 3000},
    {"service_fee_cents": 60, "requested_net_cents": 3000},
    {"service_fee_cents": "60", "requested_net_cents": 2940},
])
def test_legacy_ambiguous_fee_blocks_approval(funded_member, metadata):
    request = withdraw(funded_member, 3000)
    request.details = metadata
    db.session.commit()
    request_id, user_id, tenant_id = request.id, funded_member.id, funded_member.tenant_id
    with pytest.raises(ServiceError, match="manual review"):
        admin_confirm_withdrawal(transaction_id=request_id, external_tx_id="TEST", admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, request_id).status == "pending"
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert (wallet.available_balance_cents, wallet.pending_withdrawal_cents) == (17000, 3000)
        assert fresh.get(AdminFeeWallet, tenant_id) is None


@pytest.mark.parametrize("failure_point", ["wallet", "before_fee", "during_fee", "after_fee"])
def test_approval_failure_rolls_back_everything(funded_member, monkeypatch, failure_point):
    import app.services.wallet as service
    request = withdraw(funded_member, 3000)
    request_id, user_id, tenant_id = request.id, funded_member.id, funded_member.tenant_id
    original_fee = service.credit_withdrawal_fee
    def fail(*args, **kwargs):
        if failure_point == "after_fee":
            original_fee(*args, **kwargs)
        raise RuntimeError("injected approval failure")
    if failure_point == "during_fee":
        import app.services.service_fees as fees
        monkeypatch.setattr(fees, "AdminFeeCredit", fail)
    else:
        monkeypatch.setattr(service, "_user_wallet" if failure_point == "wallet" else "credit_withdrawal_fee", fail)
    with pytest.raises(RuntimeError, match="injected"):
        admin_confirm_withdrawal(transaction_id=request_id, external_tx_id="TEST", admin_email="admin@example.test")
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, request_id).status == "pending"
        wallet = fresh.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert (wallet.available_balance_cents, wallet.pending_withdrawal_cents) == (17000, 3000)
        assert fresh.get(AdminFeeWallet, tenant_id) is None
        assert fresh.scalar(select(func.count(AdminFeeCredit.id))) == 0
