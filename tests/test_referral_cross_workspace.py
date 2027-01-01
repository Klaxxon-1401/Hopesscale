"""Cross-workspace referral mapping keeps financial ownership in place."""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import (
    DepositReferralCommission, ReferralAudit, ReferralAward, ReferralLevelSet,
    ReferralMembership, Transaction, User, Wallet,
)
from app.services import referral_sets
from app.services.errors import ServiceError
from app.services.referrals import pay_commissions_for_deposit
from app.services.wallet import admin_confirm_deposit, eligible_earnings_summary
from tests.conftest import make_user
from tests.test_multiple_investment_accounts import pending_deposit


def _global_admin():
    admin = make_user(email=f"global-admin-{uuid4().hex}@example.test")
    admin.role = "admin"
    db.session.commit()
    return admin


def _preview_and_map(admin, member, target):
    preview = referral_sets.preview_mapping(admin, member.id, target.id)
    result = referral_sets.map_member(
        admin, member.id, target.id, reason="Approved cross-workspace mapping review",
        expected_digest=preview["digest"],
    )
    db.session.commit()
    return result


def test_registration_without_invitation_remains_unmapped_and_invalid_is_rejected(app):
    from app.services.auth import register_user
    from tests.conftest import DEFAULT_PASSWORD

    member = register_user(
        full_name="Unmapped Member", email=f"unmapped-{uuid4().hex}@example.test",
        password=DEFAULT_PASSWORD, workspace_name="Unmapped Workspace", referral_code="",
    ).user
    assert db.session.scalar(select(ReferralMembership.id).where(
        ReferralMembership.user_id == member.id)) is None
    with pytest.raises(ServiceError, match="referral code"):
        register_user(
            full_name="Invalid Invite", email=f"invalid-{uuid4().hex}@example.test",
            password=DEFAULT_PASSWORD, workspace_name="Invalid Workspace", referral_code="NOT-A-CODE",
        )


def test_global_admin_can_approve_suspend_and_resume_another_workspace_set(app):
    admin = _global_admin()
    owner = make_user(email=f"other-owner-{uuid4().hex}@example.test")
    assert admin.tenant_id != owner.tenant_id
    pending = referral_sets.request_set(owner)
    db.session.commit()

    referral_sets.review_set(admin, pending.id, "approved")
    db.session.commit()
    assert pending.status == "approved" and pending.code
    assert pending.reviewed_by_id == admin.id
    assert pending.tenant_id == owner.tenant_id
    referral_sets.set_suspended(admin, pending.id, True)
    db.session.commit()
    assert pending.status == "suspended"
    referral_sets.set_suspended(admin, pending.id, False)
    db.session.commit()
    assert pending.status == "approved"


def test_cross_workspace_mapping_preserves_member_wallet_and_downstream(app):
    admin = _global_admin()
    root = make_user(email=f"network-root-{uuid4().hex}@example.test")
    member = make_user(email=f"separate-member-{uuid4().hex}@example.test")
    child = make_user(email=f"downstream-{uuid4().hex}@example.test", referrer=member)
    assert len({admin.tenant_id, root.tenant_id, member.tenant_id}) == 3
    member_tenant, wallet_id = member.tenant_id, member.wallet.id
    wallet_count = db.session.scalar(select(func.count()).select_from(Wallet).where(
        Wallet.user_id == member.id))
    root_initial = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))

    membership = _preview_and_map(admin, member, root_initial)

    assert membership.tenant_id == root.tenant_id
    assert membership.member_tenant_id == member_tenant
    with pytest.raises(ServiceError, match="not available"):
        referral_sets.set_tree(member, root_initial)
    assert member.tenant_id == member_tenant and member.wallet.id == wallet_id
    assert db.session.scalar(select(func.count()).select_from(Wallet).where(
        Wallet.user_id == member.id)) == wallet_count == 1
    assert db.session.scalar(select(ReferralMembership.level_set_id).where(
        ReferralMembership.user_id == child.id)) is not None
    assert [row[0] for row in referral_sets.downline(root)] == [member.id, child.id]

    audit = db.session.scalar(select(ReferralAudit).where(
        ReferralAudit.action == "member_mapped", ReferralAudit.target_id == member.id))
    assert audit.actor_id == admin.id
    assert audit.tenant_id == admin.tenant_id
    assert audit.details["reason"] == "Approved cross-workspace mapping review"
    assert audit.details["member_tenant_id"] == str(member_tenant)


def test_cross_workspace_deposit_attribution_credits_beneficiary_tenant_once(app):
    admin = _global_admin()
    root = make_user(email=f"commission-root-{uuid4().hex}@example.test")
    depositor = make_user(email=f"commission-depositor-{uuid4().hex}@example.test")
    target = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))
    _preview_and_map(admin, depositor, target)
    deposit = pending_deposit(depositor, 100_000)
    source_tenant, beneficiary_tenant = deposit.tenant_id, root.tenant_id
    root_wallet_before = db.session.scalar(select(Wallet.available_balance_cents).where(
        Wallet.user_id == root.id, Wallet.tenant_id == beneficiary_tenant))

    approved = admin_confirm_deposit(
        transaction_id=deposit.id, admin_email=admin.email,
        external_tx_id=deposit.external_reference,
    )
    assert approved.tenant_id == source_tenant
    db.session.expire_all()
    commissions = db.session.scalars(select(DepositReferralCommission).where(
        DepositReferralCommission.deposit_id == deposit.id)).all()
    awards = db.session.scalars(select(ReferralAward).where(
        ReferralAward.deposit_id == deposit.id)).all()
    assert len(commissions) == len(awards) == 1
    assert commissions[0].tenant_id == source_tenant
    assert commissions[0].beneficiary_tenant_id == beneficiary_tenant
    assert awards[0].tenant_id == source_tenant
    assert awards[0].beneficiary_tenant_id == beneficiary_tenant
    assert awards[0].level_set_tenant_id == target.tenant_id
    assert db.session.scalar(select(Wallet.available_balance_cents).where(
        Wallet.user_id == root.id, Wallet.tenant_id == beneficiary_tenant)) == root_wallet_before + 3_000
    assert eligible_earnings_summary(root)["scheduled_available_cents"] == 3_000
    assert db.session.scalar(select(Wallet.available_balance_cents).where(
        Wallet.user_id == root.id, Wallet.tenant_id == source_tenant)) is None

    assert pay_commissions_for_deposit(depositor, approved) == []
    db.session.commit()
    with Session(db.engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(DepositReferralCommission).where(
            DepositReferralCommission.deposit_id == deposit.id)) == 1
        assert fresh.scalar(select(func.count()).select_from(ReferralAward).where(
            ReferralAward.deposit_id == deposit.id)) == 1
        assert fresh.scalar(select(Wallet.available_balance_cents).where(
            Wallet.user_id == root.id, Wallet.tenant_id == beneficiary_tenant)) == root_wallet_before + 3_000
        payout = fresh.scalar(select(Transaction).where(
            Transaction.tenant_id == beneficiary_tenant,
            Transaction.user_id == root.id,
            Transaction.kind == "referral",
        ).order_by(Transaction.created_at.desc()))
        assert payout is not None and payout.amount_cents == 3_000


def test_cross_workspace_mapping_rejects_self_duplicate_and_circular_paths(app):
    admin = _global_admin()
    root = make_user(email=f"guard-root-{uuid4().hex}@example.test")
    member = make_user(email=f"guard-member-{uuid4().hex}@example.test")
    root_set = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))
    preview = referral_sets.preview_mapping(admin, member.id, root_set.id)
    referral_sets.map_member(admin, member.id, root_set.id, reason="First mapping",
                             expected_digest=preview["digest"])
    db.session.commit()

    refreshed = referral_sets.preview_mapping(admin, member.id, root_set.id)
    with pytest.raises(ServiceError, match="already belongs"):
        referral_sets.map_member(admin, member.id, root_set.id, reason="Repeat mapping",
                                 expected_digest=refreshed["digest"])
    with pytest.raises(ServiceError, match="own referral set"):
        referral_sets.preview_mapping(admin, root.id, root_set.id)

    member_set = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == member.id, ReferralLevelSet.is_initial.is_(True)))
    with pytest.raises(ServiceError, match="circular"):
        referral_sets.preview_mapping(admin, root.id, member_set.id)

    # The database's global unique key is a final guard if a concurrent request
    # reaches an INSERT after the service's membership lookup.
    duplicate = ReferralMembership(
        tenant_id=root_set.tenant_id, member_tenant_id=member.tenant_id,
        user_id=member.id, level_set_id=root_set.id,
        code_used=root_set.code, active=True,
    )
    db.session.add(duplicate)
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_mapping_does_not_rewrite_pending_deposit_attribution(app):
    admin = _global_admin()
    root = make_user(email=f"pending-root-{uuid4().hex}@example.test")
    member = make_user(email=f"pending-member-{uuid4().hex}@example.test")
    deposit = pending_deposit(member, 100_000)
    from app.models import ReferralDepositSnapshot
    snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
        ReferralDepositSnapshot.deposit_id == deposit.id))
    assert snapshot.state == "ready" and snapshot.recipients == []

    target = db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))
    _preview_and_map(admin, member, target)
    db.session.refresh(snapshot)
    assert snapshot.recipients == []

    approved = admin_confirm_deposit(
        transaction_id=deposit.id, admin_email=admin.email,
        external_tx_id=deposit.external_reference,
    )
    assert approved.status == "completed"
    assert db.session.scalar(select(func.count()).select_from(ReferralAward).where(
        ReferralAward.deposit_id == deposit.id)) == 0


def test_sqlite_cross_workspace_migration_preserves_legacy_records_and_repeats():
    """Upgrade an isolated in-memory prior schema without touching local DBs."""
    from app.cli import _migrate_referral_cross_workspace_sqlite

    engine = create_engine("sqlite://")
    tenant_id, root_id, child_id = (uuid4().hex for _ in range(3))
    deposit_id, payout_id, set_id = (uuid4().hex for _ in range(3))
    created = "2027-01-01 00:00:00"
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("CREATE TABLE tenants (id CHAR(32) PRIMARY KEY)")
        connection.exec_driver_sql("""
            CREATE TABLE users (
              id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, referral_code VARCHAR(16) NOT NULL,
              UNIQUE(id, tenant_id)
            )
        """)
        connection.exec_driver_sql("""
            CREATE TABLE transactions (
              id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, UNIQUE(id, tenant_id)
            )
        """)
        definitions = {
            "referral_level_sets": "id CHAR(32), tenant_id CHAR(32), owner_id CHAR(32), is_initial BOOLEAN, status VARCHAR(16), code VARCHAR(16), approved_at DATETIME, reviewed_by_id CHAR(32), created_at DATETIME, updated_at DATETIME",
            "referral_memberships": "id CHAR(32), tenant_id CHAR(32), user_id CHAR(32), level_set_id CHAR(32), code_used VARCHAR(16), active BOOLEAN, created_at DATETIME, updated_at DATETIME",
            "referral_deposit_snapshots": "id CHAR(32), tenant_id CHAR(32), deposit_id CHAR(32), state VARCHAR(16), recipients JSON, reviewed_by_id CHAR(32), created_at DATETIME, updated_at DATETIME",
            "referral_awards": "id CHAR(32), tenant_id CHAR(32), deposit_id CHAR(32), beneficiary_id CHAR(32), level_set_id CHAR(32), transaction_id CHAR(32), level INTEGER, rate_bps INTEGER, amount_cents BIGINT, created_at DATETIME, updated_at DATETIME",
            "referral_audit": "id CHAR(32), tenant_id CHAR(32), actor_id CHAR(32), action VARCHAR(40), target_id CHAR(32), details JSON, created_at DATETIME, updated_at DATETIME",
            "deposit_referral_commissions": "id CHAR(32), tenant_id CHAR(32), beneficiary_id CHAR(32), source_user_id CHAR(32), deposit_id CHAR(32), transaction_id CHAR(32), level INTEGER, rate_bps INTEGER, amount_cents BIGINT, created_at DATETIME, updated_at DATETIME",
        }
        for table_name, columns in definitions.items():
            connection.exec_driver_sql(f"CREATE TABLE {table_name} ({columns})")
        connection.exec_driver_sql(
            "CREATE INDEX legacy_membership_lookup ON referral_memberships (user_id)"
        )
        connection.exec_driver_sql("INSERT INTO tenants VALUES (?)", (tenant_id,))
        connection.exec_driver_sql("INSERT INTO users VALUES (?, ?, ?)", (root_id, tenant_id, "ROOTCODE10"))
        connection.exec_driver_sql("INSERT INTO users VALUES (?, ?, ?)", (child_id, tenant_id, "CHILDCODE10"))
        connection.exec_driver_sql("INSERT INTO transactions VALUES (?, ?)", (deposit_id, tenant_id))
        connection.exec_driver_sql("INSERT INTO transactions VALUES (?, ?)", (payout_id, tenant_id))
        connection.exec_driver_sql("INSERT INTO referral_level_sets VALUES (?, ?, ?, 1, 'approved', 'ROOTCODE10', ?, NULL, ?, ?)",
                                   (set_id, tenant_id, root_id, created, created, created))
        connection.exec_driver_sql("INSERT INTO referral_memberships VALUES (?, ?, ?, ?, 'ROOTCODE10', 1, ?, ?)",
                                   (uuid4().hex, tenant_id, child_id, set_id, created, created))
        connection.exec_driver_sql("INSERT INTO referral_deposit_snapshots VALUES (?, ?, ?, 'ready', '[]', NULL, ?, ?)",
                                   (uuid4().hex, tenant_id, deposit_id, created, created))
        connection.exec_driver_sql("INSERT INTO referral_awards VALUES (?, ?, ?, ?, ?, ?, 1, 300, 3000, ?, ?)",
                                   (uuid4().hex, tenant_id, deposit_id, root_id, set_id, payout_id, created, created))
        connection.exec_driver_sql("INSERT INTO deposit_referral_commissions VALUES (?, ?, ?, ?, ?, ?, 1, 300, 3000, ?, ?)",
                                   (uuid4().hex, tenant_id, root_id, child_id, deposit_id, payout_id, created, created))

        connection.commit()
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        result = _migrate_referral_cross_workspace_sqlite(connection)
        connection.commit()
        assert result == {"tables_rebuilt": 5}
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        membership = connection.exec_driver_sql(
            "SELECT tenant_id,member_tenant_id FROM referral_memberships WHERE user_id=?", (child_id,)
        ).one()
        assert tuple(membership) == (tenant_id, tenant_id)
        award = connection.exec_driver_sql(
            "SELECT amount_cents,beneficiary_tenant_id,level_set_tenant_id FROM referral_awards"
        ).one()
        assert tuple(award) == (3000, None, None)
        commission = connection.exec_driver_sql(
            "SELECT amount_cents,beneficiary_tenant_id FROM deposit_referral_commissions"
        ).one()
        assert tuple(commission) == (3000, None)
        assert connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='legacy_membership_lookup'"
        ).scalar_one() == "legacy_membership_lookup"
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        assert _migrate_referral_cross_workspace_sqlite(connection) == {"tables_rebuilt": 0}
        connection.commit()
        other_tenant = uuid4().hex
        connection.exec_driver_sql("INSERT INTO tenants VALUES (?)", (other_tenant,))
        connection.commit()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.exec_driver_sql(
            "UPDATE referral_memberships SET member_tenant_id=? WHERE user_id=?",
            (other_tenant, child_id),
        )
        with pytest.raises(Exception, match="inconsistent"):
            _migrate_referral_cross_workspace_sqlite(connection)
        connection.rollback()
        assert connection.exec_driver_sql(
            "SELECT member_tenant_id FROM referral_memberships WHERE user_id=?", (child_id,)
        ).scalar_one() == tenant_id
    engine.dispose()
