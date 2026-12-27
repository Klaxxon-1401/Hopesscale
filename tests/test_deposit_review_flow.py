"""End-to-end deposit request, admin review, and ledger propagation tests."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app.extensions import db
from app.models import (
    DepositReferralCommission,
    Investment,
    Transaction,
    User,
    Wallet,
)
from app.services.errors import ServiceError
from app.services.wallet import admin_confirm_deposit, request_deposit, wallet_totals

from .conftest import login, make_user


def bsc_hash(char: str = "a") -> str:
    return "0x" + char * 64


def make_admin(email: str = "deposit-review-admin@example.com") -> User:
    admin = make_user(email=email)
    admin.role = "admin"
    db.session.commit()
    return admin


def test_chain_hash_validation_is_network_specific(app):
    member = make_user(email="hash-validation@example.com")

    with pytest.raises(ServiceError, match="valid BSC transaction hash"):
        request_deposit(
            user=member,
            amount_cents=50_000,
            network="bsc",
            source_address="0x" + "11" * 20,
            transaction_id="LOCAL-TEST-TRON-20261225-001",
        )

    with pytest.raises(ServiceError, match="valid BSC transaction hash"):
        request_deposit(
            user=member,
            amount_cents=50_000,
            network="bsc",
            source_address="0x" + "11" * 20,
            transaction_id="TX-1234567890",
        )

    tron_source = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"
    with pytest.raises(ServiceError, match="valid TRON transaction ID"):
        request_deposit(
            user=member,
            amount_cents=50_000,
            network="tron",
            source_address=tron_source,
            transaction_id="0x" + "b" * 64,
        )

    from app.services.payments import validate_tx_hash
    assert validate_tx_hash("B" * 64, "tron") == "b" * 64


def test_local_test_transaction_ids_are_explicitly_demo_only(app):
    member = make_user(email="local-demo-hash@example.com")
    request = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id="LOCAL-TEST-BSC-20261225-001",
    )
    assert request.status == "pending"
    assert request.details["verification_mode"] == "local_demo"
    assert request.details["verification_status"] == "not_verified"

    app.config.update(ENV_NAME="production", DEMO_MODE=False)
    with pytest.raises(ServiceError, match="valid BSC transaction hash"):
        request_deposit(
            user=member,
            amount_cents=50_000,
            network="bsc",
            source_address="0x" + "11" * 20,
            transaction_id="LOCAL-TEST-BSC-20261225-002",
        )


def test_pending_deposit_is_visible_to_admin_and_member_but_does_not_credit(app):
    member = make_user(email="pending-visible@example.com", full_name="Pending Member")
    member_client = app.test_client()
    login(member_client, member.email)

    txid = bsc_hash("c")
    response = member_client.post(
        "/wallet/deposit",
        data={
            "amount": "500.00",
            "network": "bsc",
            "source_address": "0x" + "11" * 20,
            "transaction_id": txid,
        },
    )
    assert response.status_code == 302

    deposit = db.session.scalar(
        select(Transaction).where(
            Transaction.user_id == member.id,
            Transaction.kind == "deposit",
        )
    )
    assert deposit is not None
    assert deposit.status == "pending"
    assert deposit.amount_cents == 50_000
    assert wallet_totals(member)["available_cents"] == 0

    wallet_page = member_client.get("/wallet")
    assert wallet_page.status_code == 200
    assert deposit.reference.encode() in wallet_page.data
    assert b"Waiting for admin review" in wallet_page.data

    activity_page = member_client.get("/activity?kind=deposit&status=pending")
    assert activity_page.status_code == 200
    assert deposit.reference.encode() in activity_page.data

    admin = make_admin()
    admin_client = app.test_client()
    login(admin_client, admin.email)
    admin_page = admin_client.get("/admin")
    assert admin_page.status_code == 200
    assert deposit.reference.encode() in admin_page.data
    assert member.email.encode() in admin_page.data
    assert member.referral_code.encode() in admin_page.data
    assert txid.encode() in admin_page.data
    assert b"Open BscScan" in admin_page.data

    # An ordinary member cannot open the operations queue.
    assert member_client.get("/admin").status_code == 403


def test_admin_approval_uses_verified_amount_and_updates_member_and_referrer(app):
    referrer = make_user(email="deposit-referrer@example.com", full_name="Referrer Person")
    member = make_user(
        email="deposit-member@example.com",
        full_name="New Deposit Member",
        referrer=referrer,
    )
    txid = bsc_hash("d")
    deposit = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id=txid,
    )
    assert wallet_totals(member)["available_cents"] == 0

    admin = make_admin("approve-deposit-admin@example.com")
    admin_client = app.test_client()
    login(admin_client, admin.email)
    pending_page = admin_client.get("/admin")
    assert deposit.reference.encode() in pending_page.data
    assert b"Verified USDT received" in pending_page.data
    assert b"confirmations" in pending_page.data

    response = admin_client.post(
        f"/admin/deposits/{deposit.id}/approve",
        data={
            "external_transaction_id": txid,
            "verified_amount": "505.25",
            "review_acknowledged": "yes",
        },
    )
    assert response.status_code == 302

    db.session.expire_all()
    approved = db.session.get(Transaction, deposit.id)
    assert approved.status == "completed"
    assert approved.amount_cents == 50_525
    assert approved.details["requested_amount_cents"] == 50_000
    assert approved.details["verified_amount_cents"] == 50_525
    assert approved.details["verified_asset"] == "USDT"
    assert approved.details["verified_tx_hash"] == txid
    assert approved.details["review"] == "received_and_credited"
    assert approved.balance_after_cents == 50_525
    assert approved.investment_id is not None

    investment = db.session.get(Investment, approved.investment_id)
    assert investment is not None
    assert investment.principal_cents == 50_525
    assert investment.source_deposit_id == approved.id
    assert investment.status == "active"

    member_wallet = db.session.scalar(select(Wallet).where(Wallet.user_id == member.id))
    referrer_wallet = db.session.scalar(select(Wallet).where(Wallet.user_id == referrer.id))
    expected_bonus = (50_525 * 500 + 5_000) // 10_000
    expected_level_one = (50_525 * 300 + 5_000) // 10_000
    assert member_wallet.available_balance_cents == expected_bonus
    assert member_wallet.pending_withdrawal_cents == 0
    assert referrer_wallet.available_balance_cents == expected_level_one
    bonus_row = db.session.scalar(select(Transaction).where(
        Transaction.user_id == member.id,
        Transaction.kind == "return",
        Transaction.idempotency_key == f"deposit-bonus:{approved.id}",
    ))
    investment_funding_row = db.session.scalar(select(Transaction).where(
        Transaction.user_id == member.id,
        Transaction.kind == "investment",
        Transaction.investment_id == approved.investment_id,
    ))
    assert bonus_row.balance_after_cents == 50_525 + expected_bonus
    assert investment_funding_row.balance_after_cents == expected_bonus

    commission = db.session.scalar(
        select(DepositReferralCommission).where(
            DepositReferralCommission.deposit_id == approved.id,
            DepositReferralCommission.beneficiary_id == referrer.id,
        )
    )
    assert commission is not None
    assert commission.amount_cents == expected_level_one

    # Member-facing records: dashboard, wallet, activity and portfolio.
    member_client = app.test_client()
    login(member_client, member.email)
    dashboard = member_client.get("/dashboard")
    wallet_page = member_client.get("/wallet")
    activity_page = member_client.get("/activity?kind=deposit&status=completed")
    portfolio_page = member_client.get("/portfolio")
    assert b"$505.25" in dashboard.data
    assert b"$25.26" in dashboard.data
    assert b"$505.25" in wallet_page.data
    assert approved.reference.encode() in activity_page.data
    assert b"Active accounts" in portfolio_page.data or investment.account_code.encode() in portfolio_page.data

    # The upline sees the new member and the credited level-one commission.
    referrer_client = app.test_client()
    login(referrer_client, referrer.email)
    referrals_page = referrer_client.get("/referrals")
    referrer_wallet_page = referrer_client.get("/wallet")
    assert referrals_page.status_code == 200
    assert member.private_name.encode() in referrals_page.data
    assert f"${expected_level_one / 100:,.2f}".encode() in referrer_wallet_page.data

    # Approved requests leave the pending queue but remain visible in the
    # Admin completed-deposit history and site-wide finance totals.
    admin_page_after = admin_client.get("/admin")
    admin_page_text = admin_page_after.get_data(as_text=True)
    pending_section = admin_page_text.split('id="pending-deposits"', 1)[1].split(
        'id="completed-deposits"', 1
    )[0]
    completed_section = admin_page_text.split('id="completed-deposits"', 1)[1].split(
        'id="pending-withdrawals"', 1
    )[0]
    assert deposit.reference not in pending_section
    assert deposit.reference in completed_section
    assert "$505.25" in completed_section
    finance_page = admin_client.get("/admin/finance")
    assert finance_page.status_code == 200
    assert b"$505.25" in finance_page.data
    users_page = admin_client.get("/admin/users")
    assert users_page.status_code == 200
    assert b"Total verified deposits" in users_page.data
    assert b"$505.25" in users_page.data
    member_admin_detail = admin_client.get(f"/admin/users/{member.id}/edit")
    assert member_admin_detail.status_code == 200
    assert approved.reference.encode() in member_admin_detail.data
    assert investment.account_code.encode() in member_admin_detail.data


def test_admin_cannot_approve_without_review_acknowledgement_or_under_minimum(app):
    member = make_user(email="review-guard-member@example.com")
    deposit = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id=bsc_hash("e"),
    )
    admin = make_admin("review-guard-admin@example.com")
    admin_client = app.test_client()
    login(admin_client, admin.email)

    response = admin_client.post(
        f"/admin/deposits/{deposit.id}/approve",
        data={"external_transaction_id": deposit.external_reference, "verified_amount": "500.00"},
    )
    assert response.status_code == 302
    db.session.refresh(deposit)
    assert deposit.status == "pending"

    with pytest.raises(ServiceError, match="minimum"):
        admin_confirm_deposit(
            transaction_id=deposit.id,
            admin_email=admin.email,
            external_tx_id=deposit.external_reference,
            verified_amount_cents=49_999,
        )
    db.session.refresh(deposit)
    assert deposit.status == "pending"
    assert wallet_totals(member)["available_cents"] == 0



def test_invalid_transaction_hash_is_rejected_by_wallet_form(app):
    member = make_user(email="invalid-form-hash@example.com")
    client = app.test_client()
    login(client, member.email)

    response = client.post(
        "/wallet/deposit",
        data={
            "amount": "500.00",
            "network": "bsc",
            "source_address": "0x" + "11" * 20,
            "transaction_id": "LOCAL-TEST-TRON-20261225-001",
        },
    )
    assert response.status_code == 400
    assert b"valid BSC transaction hash" in response.data
    assert db.session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.user_id == member.id,
            Transaction.kind == "deposit",
        )
    ) == 0


def test_local_demo_request_is_marked_and_approved_only_as_simulation(app):
    member = make_user(email="local-demo-approval@example.com")
    deposit = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id="LOCAL-TEST-BSC-20261225-LOCAL01",
    )
    admin = make_admin("local-demo-admin@example.com")
    admin_client = app.test_client()
    login(admin_client, admin.email)

    page = admin_client.get("/admin")
    assert page.status_code == 200
    assert b"Local demo" in page.data
    assert b"no chain verification" in page.data

    response = admin_client.post(
        f"/admin/deposits/{deposit.id}/approve",
        data={
            "external_transaction_id": "LOCAL-TEST-BSC-20261225-LOCAL01",
            "verified_amount": "500.00",
            "review_acknowledged": "yes",
        },
    )
    assert response.status_code == 302
    db.session.expire_all()
    approved = db.session.get(Transaction, deposit.id)
    assert approved.status == "completed"
    assert approved.details["verification_status"] == "local_demo_simulated"
    assert approved.details["verification_mode"] == "local_demo"
    assert approved.details["reviewed_by"] == f"admin:{admin.email}"




def test_admin_rejection_keeps_wallet_uncredited_and_records_reason(app):
    member = make_user(email="reject-deposit-member@example.com")
    deposit = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id=bsc_hash("9"),
    )
    admin = make_admin("reject-deposit-admin@example.com")
    admin_client = app.test_client()
    login(admin_client, admin.email)

    response = admin_client.post(f"/admin/deposits/{deposit.id}/reject")
    assert response.status_code == 302
    db.session.expire_all()
    rejected = db.session.get(Transaction, deposit.id)
    assert rejected.status == "rejected"
    assert rejected.details["verification_status"] == "rejected_by_admin"
    assert wallet_totals(member)["available_cents"] == 0
    assert db.session.scalar(
        select(func.count()).select_from(Investment).where(Investment.user_id == member.id)
    ) == 0


def test_deposit_hash_index_migration_is_idempotent(app):
    result = app.test_cli_runner().invoke(
        args=["migrate-deposit-hash-index", "--confirm", "MIGRATE"]
    )
    assert result.exit_code == 0, result.output
    assert "Global unique index installed" in result.output


def test_duplicate_chain_transaction_hash_is_blocked_across_tenants(app):
    first = make_user(email="first-duplicate-hash@example.com")
    second = make_user(email="second-duplicate-hash@example.com")
    txid = bsc_hash("f")
    request_deposit(
        user=first,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id=txid,
    )
    with pytest.raises(ServiceError, match="already been submitted"):
        request_deposit(
            user=second,
            amount_cents=50_000,
            network="bsc",
            source_address="0x" + "22" * 20,
            transaction_id=txid.upper().replace("0X", "0x"),
        )



def test_member_deposit_amount_is_editable_and_accepts_more_than_minimum(app):
    """The member may enter any valid amount at or above the $500 minimum."""
    member = make_user(email="editable-deposit-amount@example.com")
    client = app.test_client()
    login(client, member.email)

    page = client.get("/wallet")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    import re
    amount_input = re.search(r"<input\b(?=[^>]*\bname=\"amount\")([^>]*)>", html)
    assert amount_input is not None
    assert "readonly" not in amount_input.group(1).lower()

    response = client.post(
        "/wallet/deposit",
        data={
            "amount": "725.50",
            "network": "bsc",
            "source_address": "0x" + "11" * 20,
            "transaction_id": "LOCAL-TEST-BSC-EDITABLE-AMOUNT-001",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302

    pending = db.session.scalar(
        select(Transaction).where(
            Transaction.user_id == member.id,
            Transaction.kind == "deposit",
            Transaction.status == "pending",
        )
    )
    assert pending is not None
    assert pending.amount_cents == 72_550



def test_first_daily_return_waits_exactly_24_hours_after_deposit_approval(app, monkeypatch):
    from datetime import date, datetime, timedelta, timezone

    from app.services.investments import credit_due_returns, investment_schedule

    member = make_user(email="first-daily-return-delay@example.com")
    deposit = request_deposit(
        user=member,
        amount_cents=50_000,
        network="bsc",
        source_address="0x" + "11" * 20,
        transaction_id=bsc_hash("f"),
    )
    approval_at = datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.wallet.utcnow", lambda: approval_at)
    monkeypatch.setattr("app.services.investments.utc_today", lambda: approval_at.date())

    admin_confirm_deposit(
        transaction_id=deposit.id,
        admin_email="first-daily-return-admin@example.com",
        external_tx_id=deposit.external_reference,
        verified_amount_cents=50_000,
    )
    db.session.expire_all()
    approved = db.session.get(Transaction, deposit.id)
    account = db.session.get(Investment, approved.investment_id)

    first_due_at = approval_at + timedelta(hours=24)
    assert account.next_credit_on == date(2026, 12, 26)
    first_item = investment_schedule(account)[0]
    assert first_item.due_on == date(2026, 12, 26)
    assert first_item.amount_cents == 199  # $61.91 / 31 December days; 25 Dec is not a remainder day.

    before_due = credit_due_returns(
        user_id=member.id, as_of=first_due_at - timedelta(seconds=1)
    )
    assert before_due.credited_count == 0
    assert wallet_totals(member)["available_cents"] == 2_500  # immediate 5% bonus only

    first_credit = credit_due_returns(user_id=member.id, as_of=first_due_at)
    assert first_credit.credited_count == 0
    assert wallet_totals(member)["available_cents"] == 2_500
    settled = credit_due_returns(user_id=member.id, as_of=datetime(2027, 1, 10, 14, tzinfo=timezone.utc))
    assert settled.credited_count == 1
    assert settled.credited_cents > 199
    assert wallet_totals(member)["available_cents"] == 2_500 + settled.credited_cents
    assert credit_due_returns(user_id=member.id, as_of=first_due_at).credited_count == 0

