"""Referral sets, attribution snapshots and shared-wallet accounting."""
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import (
    DepositReferralCommission, ReferralAward, ReferralDepositSnapshot, ReferralLevelSet,
    ReferralMembership, Transaction, User, Wallet,
)
from app.services import referral_sets
from app.services.errors import ServiceError
from app.services.referrals import pay_commissions_for_deposit
from app.services.wallet import admin_confirm_deposit
from app.utils import is_valid_referral_code
from tests.conftest import fund_wallet, make_user
from tests.test_multiple_investment_accounts import pending_deposit


def admin_for(owner):
    admin = make_user(email=f"admin-{uuid4().hex}@example.com", referrer=owner)
    admin.role = "admin"
    db.session.commit()
    return admin


def approved_set(owner, admin):
    entry = referral_sets.request_set(owner)
    db.session.flush()
    referral_sets.review_set(admin, entry.id, "approved")
    db.session.commit()
    return entry


def invited(code):
    from app.services.auth import register_user
    from tests.conftest import DEFAULT_PASSWORD
    return register_user(full_name="Member", email=f"m-{uuid4().hex}@example.com",
        password=DEFAULT_PASSWORD, workspace_name="Unused", referral_code=code).user


def test_initial_codes_parallel_sets_and_global_membership(app):
    owner = make_user(email="owner@example.com")
    admin = admin_for(owner)
    initial = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == owner.id, ReferralLevelSet.is_initial.is_(True)))
    assert initial.code == owner.referral_code and initial.status == "approved"
    first = referral_sets.request_set(owner)
    second = referral_sets.request_set(owner)
    db.session.commit()
    assert first.code is None and second.code is None
    with pytest.raises(ServiceError):
        invited("INVALID123")
    referral_sets.review_set(admin, first.id, "approved")
    referral_sets.review_set(admin, second.id, "approved")
    db.session.commit()
    assert len({initial.code, first.code, second.code}) == 3
    a, b = invited(first.code), invited(second.code)
    assert a.tenant_id == b.tenant_id == owner.tenant_id
    assert db.session.scalar(select(func.count()).select_from(Wallet).where(Wallet.user_id == a.id)) == 1
    assert db.session.scalar(select(ReferralMembership.level_set_id).where(
        ReferralMembership.user_id == a.id)) == first.id
    db.session.add(ReferralMembership(tenant_id=owner.tenant_id, user_id=a.id,
        member_tenant_id=a.tenant_id, level_set_id=second.id,
        code_used=second.code, active=True))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


@pytest.mark.parametrize(("code", "expected"), [
    ("8UJBED6N", True),
    ("ABCDEFGHJK", True),
    ("8UJBED6", False),
    ("8UJBED6N2", False),
    ("0UJBED6N", False),
    ("8UJBED6!", False),
])
def test_referral_code_validation_accepts_only_approved_lengths_and_alphabet(code, expected):
    assert is_valid_referral_code(code) is expected


def test_legacy_referral_code_resolves_and_registers_attribution(app, client):
    from tests.conftest import DEFAULT_PASSWORD
    from app.routes.auth import _referrer_preview

    owner = make_user(email="legacy-code-owner@example.com")
    legacy_code = "8UJBED6N"
    initial = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == owner.id, ReferralLevelSet.is_initial.is_(True)))
    owner.referral_code = legacy_code
    initial.code = legacy_code
    db.session.commit()
    assert _referrer_preview(legacy_code).id == owner.id

    link = client.get(f"/{legacy_code}")
    assert link.status_code == 302
    assert "/signup?ref=8UJBED6N" in link.headers["Location"]
    signup = client.get(link.headers["Location"])
    assert signup.status_code == 200

    response = client.post("/signup", data={
        "full_name": "Legacy Invitee",
        "email": "legacy-invitee@example.com",
        "mobile_number": "+919876543210",
        "password": DEFAULT_PASSWORD,
        "confirm_password": DEFAULT_PASSWORD,
        "referral_code": legacy_code,
        "accept_terms": "y",
    })
    assert response.status_code == 302
    from .conftest import complete_email_otp
    complete_email_otp(client, "legacy-invitee@example.com")
    invitee = db.session.scalar(select(User).where(User.email == "legacy-invitee@example.com"))
    membership = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == invitee.id))
    assert invitee.tenant_id == owner.tenant_id
    assert membership.level_set_id == initial.id
    assert membership.code_used == legacy_code
    assert len(invitee.referral_code) == 10
    assert len(referral_sets.available_code()) == 10


def test_independent_branches_and_dual_owner_member(app):
    owner = make_user(email="root@example.com")
    admin = admin_for(owner)
    extra = approved_set(owner, admin)
    a = invited(owner.referral_code)
    b = invited(extra.code)
    a_extra = approved_set(a, admin)
    c = invited(a.referral_code)
    d = invited(a_extra.code)
    for user, expected in [
        (b, [owner.id]), (c, [a.id, owner.id]), (d, [a.id]),
    ]:
        deposit = fund_wallet(user, 100_000)
        awards = db.session.scalars(select(ReferralAward).where(
            ReferralAward.deposit_id == deposit.id).order_by(ReferralAward.level)).all()
        assert [a.beneficiary_id for a in awards] == expected
        assert [a.rate_bps for a in awards] == [300, 100][:len(expected)]
    assert db.session.scalar(select(func.count()).select_from(ReferralMembership).where(
        ReferralMembership.user_id == a.id)) == 1


def test_rolling_five_levels_and_sixth_exclusion(app):
    root = make_user(email="rolling@example.com")
    chain = [root]
    for _ in range(6):
        chain.append(invited(chain[-1].referral_code))
    deposit = fund_wallet(chain[-1], 100_000)
    with Session(db.engine) as fresh:
        awards = fresh.scalars(select(ReferralAward).where(
            ReferralAward.deposit_id == deposit.id).order_by(ReferralAward.level)).all()
        assert [a.beneficiary_id for a in awards] == [u.id for u in reversed(chain[1:-1])]
        assert [a.amount_cents for a in awards] == [3000, 1000, 500, 250, 250]
        for award in awards:
            tx = fresh.get(Transaction, award.transaction_id)
            assert tx.kind == "referral" and tx.amount_cents == award.amount_cents
    assert root.wallet.available_balance_cents == 0


def test_snapshot_survives_parent_correction_and_suspension(app):
    root = make_user(email="snapshot-root@example.com")
    admin = admin_for(root)
    extra = approved_set(root, admin)
    member = invited(extra.code)
    pending = pending_deposit(member, 100_000)
    original = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == pending.id)).recipients
    referral_sets.set_suspended(admin, extra.id, True)
    db.session.commit()
    with pytest.raises(ServiceError):
        invited(extra.code)
    db.session.rollback()
    referral_sets.correct_parent(admin, member.id, root_initial_id(root), reason="Approved attribution correction")
    db.session.commit()
    admin_confirm_deposit(transaction_id=pending.id, admin_email=admin.email,
                          external_tx_id=pending.external_reference)
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == pending.id))
    assert snapshot.recipients == original
    award = db.session.scalar(select(ReferralAward).where(ReferralAward.deposit_id == pending.id))
    assert award.level_set_id == extra.id


def root_initial_id(user):
    return db.session.scalar(select(ReferralLevelSet.id).where(
        ReferralLevelSet.owner_id == user.id, ReferralLevelSet.is_initial.is_(True)))


def test_suspended_set_existing_members_still_generate_commissions(app):
    root = make_user(email="suspended-root@example.com")
    admin = admin_for(root)
    extra = approved_set(root, admin)
    member = invited(extra.code)
    referral_sets.set_suspended(admin, extra.id, True)
    db.session.commit()
    deposit = fund_wallet(member, 100_000)
    assert db.session.scalar(select(ReferralAward.beneficiary_id).where(
        ReferralAward.deposit_id == deposit.id)) == root.id


def test_corrections_reject_cycles_and_allow_global_admin_cross_workspace(app):
    root = make_user(email="cycle-root@example.com")
    admin = admin_for(root)
    child = invited(root.referral_code)
    other = make_user(email="other-tenant@example.com", workspace_name="Other workspace")
    with pytest.raises(ServiceError, match="own referral set"):
        referral_sets.correct_parent(
            admin, child.id, root_initial_id(child), reason="Cycle validation test"
        )
    db.session.rollback()
    referral_sets.correct_parent(
        admin, child.id, root_initial_id(other), reason="Approved cross-workspace correction"
    )
    db.session.commit()
    membership = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == child.id))
    assert membership.tenant_id == other.tenant_id
    assert membership.member_tenant_id == child.tenant_id


def test_duplicate_retry_and_shared_wallet_eligibility(app):
    root = make_user(email="wallet-root@example.com")
    child = invited(root.referral_code)
    deposit = fund_wallet(child, 100_000)
    before = root.wallet.available_balance_cents
    assert before == 3000
    assert pay_commissions_for_deposit(child, deposit) == []
    db.session.commit()
    from app.services.wallet import eligible_earnings_summary
    assert eligible_earnings_summary(root)["scheduled_available_cents"] == 3000
    assert root.wallet.available_balance_cents == before
    assert db.session.scalar(select(func.count()).select_from(DepositReferralCommission).where(
        DepositReferralCommission.deposit_id == deposit.id)) == 1


def test_historical_commissions_remain_global_and_unassigned_to_sets(app, client):
    from app.services import ledger
    from app.services.referrals import get_referral_overview

    root = make_user(email="historical-referral-root@example.com")
    child = invited(root.referral_code)
    deposit = pending_deposit(child, 100_000)
    amount = 1234
    transaction = ledger.credit(wallet=root.wallet, amount_cents=amount, kind="referral",
        description="Synthetic preserved historical referral credit",
        details={"level": 1, "historical": True})
    db.session.add(DepositReferralCommission(tenant_id=root.tenant_id,
        beneficiary_id=root.id, source_user_id=child.id, deposit_id=deposit.id,
        transaction_id=transaction.id, level=1, rate_bps=300, amount_cents=amount))
    db.session.commit()

    overview = get_referral_overview(root)
    initial = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))
    summary = referral_sets.set_summary(root, initial)
    assert overview.total_earned_cents == amount
    assert overview.historical_unassigned_cents == amount
    assert summary["earnings_by_level"] == {}
    from tests.conftest import login
    login(client, root.email)
    page = client.get("/referrals")
    assert page.status_code == 200
    assert b"Historical earnings not assigned to a set" in page.data
    assert b"Per-set earnings show awards recorded with a referral set" in page.data


def test_legacy_pending_requires_explicit_review(app):
    root = make_user(email="legacy-root@example.com")
    admin = admin_for(root)
    child = invited(root.referral_code)
    deposit = pending_deposit(child, 100_000)
    snap = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == deposit.id))
    snap.state = "review"
    snap.recipients = []
    db.session.commit()
    with pytest.raises(ServiceError, match="review"):
        admin_confirm_deposit(transaction_id=deposit.id, admin_email=admin.email,
                              external_tx_id=deposit.external_reference)
    digest = referral_sets.attribution_digest(referral_sets.recipients_for(child))
    referral_sets.review_snapshot(admin, deposit.id, digest)
    db.session.commit()
    admin_confirm_deposit(transaction_id=deposit.id, admin_email=admin.email,
                          external_tx_id=deposit.external_reference)
    assert root.wallet.available_balance_cents == 3000


def test_commission_failure_rolls_back_all_wallets(app, monkeypatch):
    root = make_user(email="rollback-root@example.com")
    child = invited(root.referral_code)
    grandchild = invited(child.referral_code)
    deposit = pending_deposit(grandchild, 100_000)
    did, reference = deposit.id, deposit.external_reference
    from app.services import ledger
    original = ledger.credit

    def fail(**kwargs):
        result = original(**kwargs)
        if kwargs["kind"] == "referral":
            raise RuntimeError("injected commission failure")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "credit", fail)
        with pytest.raises(RuntimeError, match="injected"):
            admin_confirm_deposit(transaction_id=did, admin_email="admin@example.com", external_tx_id=reference)
    assert not db.session().in_transaction()
    with Session(db.engine) as fresh:
        assert fresh.get(Transaction, did).status == "pending"
        assert fresh.scalar(select(func.count()).select_from(ReferralAward).where(
            ReferralAward.deposit_id == did)) == 0
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == root.id)) == 0
    admin_confirm_deposit(transaction_id=did, admin_email="admin@example.com", external_tx_id=reference)


def test_member_request_and_admin_approval_routes(app, client):
    from tests.conftest import login
    root = make_user(email="routes-root@example.com")
    admin = admin_for(root)
    login(client, root.email)
    assert client.post("/referrals/sets/request").status_code == 302
    entry = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.status == "pending"))
    admin_client = app.test_client()
    login(admin_client, admin.email)
    assert admin_client.get("/admin/referral-sets").status_code == 200
    assert admin_client.post(f"/admin/referral-sets/{entry.id}/approved").status_code == 302
    db.session.refresh(entry)
    assert entry.status == "approved" and entry.code
    assert client.get(f"/{entry.code}").status_code == 302
