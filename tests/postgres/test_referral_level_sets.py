"""Guarded PostgreSQL referral-set concurrency and accounting."""
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import (
    ReferralAward, ReferralDepositSnapshot, ReferralLevelSet, ReferralMembership,
    Transaction, User, Wallet,
)
from app.services import referral_sets
from app.services.referrals import pay_commissions_for_deposit
from app.services.wallet import admin_confirm_deposit
from tests.conftest import make_user
from tests.test_multiple_investment_accounts import pending_deposit

pytestmark = pytest.mark.postgres_concurrency


@pytest.fixture
def referral_network(pg_app, pg_member):
    with pg_app.app_context():
        root = db.session.get(User, pg_member[0])
        child = make_user(email=f"child-{uuid4().hex}@example.com", referrer=root)
        admin = make_user(email=f"admin-{uuid4().hex}@example.com", referrer=root)
        admin.role = "admin"
        db.session.commit()
        return root.id, child.id, admin.id, root.tenant_id


def test_concurrent_set_approval_allocates_one_code(pg_app, referral_network, pg_race):
    root_id, _, admin_id, tenant_id = referral_network
    with pg_app.app_context():
        entry = referral_sets.request_set(db.session.get(User, root_id))
        db.session.commit()
        set_id = entry.id

    def approve():
        item = referral_sets.review_set(db.session.get(User, admin_id), set_id, "approved")
        db.session.commit()
        return item.code

    result = pg_race(approve, approve)
    assert sorted(status for status, _ in result) == ["ok", "rejected"]
    with pg_app.app_context(), Session(db.engine) as fresh:
        entry = fresh.get(ReferralLevelSet, set_id)
        assert entry.status == "approved" and entry.code
        assert fresh.scalar(select(func.count()).select_from(ReferralLevelSet).where(
            ReferralLevelSet.id == set_id, ReferralLevelSet.code == entry.code)) == 1


def test_concurrent_deposits_and_commission_retries(pg_app, referral_network, pg_race):
    root_id, child_id, _, tenant_id = referral_network
    with pg_app.app_context():
        child = db.session.get(User, child_id)
        deposits = [pending_deposit(child, amount) for amount in (100_000, 200_000)]
        refs = [(d.id, d.external_reference) for d in deposits]

    def approve(ref):
        return admin_confirm_deposit(transaction_id=ref[0], admin_email="admin@example.test",
                                     external_tx_id=ref[1]).id

    assert all(status == "ok" for status, _ in pg_race(lambda: approve(refs[0]), lambda: approve(refs[1])))

    def retry():
        child = db.session.get(User, child_id)
        return len(pay_commissions_for_deposit(child, db.session.get(Transaction, refs[0][0])))

    # The normal caller owns commit/rollback; retries perform no writes.
    assert pg_race(retry, retry) == [("ok", 0), ("ok", 0)]
    with pg_app.app_context(), Session(db.engine) as fresh:
        awards = fresh.scalars(select(ReferralAward).where(
            ReferralAward.deposit_id.in_([r[0] for r in refs]))).all()
        assert len(awards) == 2
        assert {a.beneficiary_id for a in awards} == {root_id}
        assert sum(a.amount_cents for a in awards) == 9000
        assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == root_id)) == 19000


def test_postgres_commission_failure_rolls_back(pg_app, referral_network, monkeypatch):
    root_id, child_id, _, _ = referral_network
    with pg_app.app_context():
        deposit = pending_deposit(db.session.get(User, child_id), 100_000)
        did, ref = deposit.id, deposit.external_reference
        from app.services import ledger
        original = ledger.credit

        def fail(**kwargs):
            tx = original(**kwargs)
            if kwargs["kind"] == "referral":
                raise RuntimeError("injected")
            return tx

        with monkeypatch.context() as patch:
            patch.setattr(ledger, "credit", fail)
            with pytest.raises(RuntimeError, match="injected"):
                admin_confirm_deposit(transaction_id=did, admin_email="admin@example.test", external_tx_id=ref)
        assert not db.session().in_transaction()
        with Session(db.engine) as fresh:
            assert fresh.get(Transaction, did).status == "pending"
            assert fresh.scalar(select(func.count()).select_from(ReferralAward).where(
                ReferralAward.deposit_id == did)) == 0
            assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == root_id)) == 10000
        admin_confirm_deposit(transaction_id=did, admin_email="admin@example.test", external_tx_id=ref)
        with Session(db.engine) as fresh:
            assert fresh.scalar(select(Wallet.available_balance_cents).where(Wallet.user_id == root_id)) == 13000


def test_cross_workspace_mapping_and_commission_use_beneficiary_wallet(pg_app, pg_race):
    with pg_app.app_context():
        root = make_user(email=f"cross-root-{uuid4().hex}@example.test")
        member = make_user(email=f"cross-member-{uuid4().hex}@example.test")
        admin = make_user(email=f"cross-admin-{uuid4().hex}@example.test")
        admin.role = "admin"
        db.session.commit()
        target = db.session.scalar(select(ReferralLevelSet).where(
            ReferralLevelSet.owner_id == root.id, ReferralLevelSet.is_initial.is_(True)))
        root_id, member_id, admin_id = root.id, member.id, admin.id
        root_tenant, member_tenant = root.tenant_id, member.tenant_id
        assert root_tenant != member_tenant

    def map_member():
        admin = db.session.get(User, admin_id)
        preview = referral_sets.preview_mapping(admin, member_id, target.id)
        referral_sets.map_member(admin, member_id, target.id,
            reason="PostgreSQL cross-workspace regression", expected_digest=preview["digest"])
        db.session.commit()
        return True

    results = pg_race(map_member, map_member)
    assert sorted(status for status, _ in results) == ["ok", "rejected"]
    with pg_app.app_context():
        membership = db.session.scalar(select(ReferralMembership).where(
            ReferralMembership.user_id == member_id))
        assert membership.tenant_id == root_tenant
        assert membership.member_tenant_id == member_tenant
        deposit = pending_deposit(db.session.get(User, member_id), 100_000)
        deposit_id, external_ref = deposit.id, deposit.external_reference
        root_balance = db.session.scalar(select(Wallet.available_balance_cents).where(
            Wallet.user_id == root_id, Wallet.tenant_id == root_tenant))
        admin_email = db.session.get(User, admin_id).email
        admin_confirm_deposit(transaction_id=deposit_id, admin_email=admin_email,
                              external_tx_id=external_ref)
    with pg_app.app_context(), Session(db.engine) as fresh:
        award = fresh.scalar(select(ReferralAward).where(ReferralAward.deposit_id == deposit_id))
        assert award is not None
        assert award.tenant_id == member_tenant
        assert award.beneficiary_tenant_id == root_tenant
        assert award.level_set_tenant_id == root_tenant
        assert fresh.scalar(select(Wallet.available_balance_cents).where(
            Wallet.user_id == root_id, Wallet.tenant_id == root_tenant)) == root_balance + 3_000
        assert fresh.scalar(select(Wallet.id).where(
            Wallet.user_id == root_id, Wallet.tenant_id == member_tenant)) is None


def test_global_admin_parent_correction_preserves_downline_and_pending_attribution(pg_app):
    with pg_app.app_context():
        admin = make_user(email=f"correction-admin-{uuid4().hex}@example.test")
        admin.role = "admin"
        old_root = make_user(email=f"old-root-{uuid4().hex}@example.test")
        new_root = make_user(email=f"new-root-{uuid4().hex}@example.test")
        member = make_user(email=f"corrected-member-{uuid4().hex}@example.test")
        child = make_user(email=f"corrected-child-{uuid4().hex}@example.test", referrer=member)
        db.session.commit()
        old_set = db.session.scalar(select(ReferralLevelSet).where(
            ReferralLevelSet.owner_id == old_root.id, ReferralLevelSet.is_initial.is_(True)))
        new_set = db.session.scalar(select(ReferralLevelSet).where(
            ReferralLevelSet.owner_id == new_root.id, ReferralLevelSet.is_initial.is_(True)))
        member_id, child_id, admin_id, new_root_id = member.id, child.id, admin.id, new_root.id
        member_tenant, new_root_tenant = member.tenant_id, new_root.tenant_id
        member_wallet_id = member.wallet.id

        preview = referral_sets.preview_mapping(admin, member_id, old_set.id)
        referral_sets.map_member(
            admin, member_id, old_set.id,
            reason="Initial synthetic cross-workspace mapping",
            expected_digest=preview["digest"],
        )
        db.session.commit()
        pending = pending_deposit(db.session.get(User, member_id), 100_000)
        pending_id = pending.id
        pending_snapshot = db.session.scalar(select(ReferralDepositSnapshot).where(
            ReferralDepositSnapshot.deposit_id == pending_id))
        original_recipients = list(pending_snapshot.recipients)
        assert original_recipients[0]["user_id"] == str(old_root.id)

        child_membership = db.session.scalar(select(ReferralMembership).where(
            ReferralMembership.user_id == child_id))
        child_membership_before = (
            child_membership.id, child_membership.level_set_id, child_membership.tenant_id,
            child_membership.member_tenant_id, child_membership.code_used, child_membership.active,
        )
        referral_sets.correct_parent(
            admin, member_id, new_set.id, reason="Approved prospective parent correction",
        )
        db.session.commit()
        db.session.expire_all()
        corrected_child = db.session.scalar(select(ReferralMembership).where(
            ReferralMembership.user_id == child_id))
        assert (
            corrected_child.id, corrected_child.level_set_id, corrected_child.tenant_id,
            corrected_child.member_tenant_id, corrected_child.code_used, corrected_child.active,
        ) == child_membership_before
        assert db.session.scalar(select(User.tenant_id).where(User.id == member_id)) == member_tenant
        assert db.session.scalar(select(Wallet.id).where(Wallet.user_id == member_id)) == member_wallet_id
        assert [row[0] for row in referral_sets.downline(db.session.get(User, new_root.id))] == [
            member_id, child_id,
        ]
        assert [row[0] for row in referral_sets.downline(db.session.get(User, old_root.id))] == []
        assert db.session.get(ReferralDepositSnapshot, pending_snapshot.id).recipients == original_recipients

        post_correction = pending_deposit(db.session.get(User, member_id), 100_000)
        post_id, post_reference = post_correction.id, post_correction.external_reference
        admin_email = db.session.get(User, admin_id).email
        admin_confirm_deposit(
            transaction_id=post_id, admin_email=admin_email, external_tx_id=post_reference,
        )
    with pg_app.app_context(), Session(db.engine) as fresh:
        award = fresh.scalar(select(ReferralAward).where(ReferralAward.deposit_id == post_id))
        assert award is not None
        assert award.beneficiary_id == new_root_id
        assert award.level == 1 and award.amount_cents == 3_000
        assert award.tenant_id == member_tenant
        assert award.beneficiary_tenant_id == new_root_tenant
        assert fresh.scalar(select(Wallet.available_balance_cents).where(
            Wallet.user_id == new_root_id, Wallet.tenant_id == new_root_tenant)) == 3_000
        assert fresh.scalar(select(ReferralDepositSnapshot.state).where(
            ReferralDepositSnapshot.deposit_id == pending_id)) == "ready"
        assert fresh.get(Transaction, pending_id).status == "pending"


def test_cross_workspace_migration_is_repeatable_and_preserves_pending_attribution(pg_app):
    """Exercise both referral migrations in a transaction-scoped schema."""
    from pathlib import Path
    from sqlalchemy import text
    from app.models import Base, Referral, Tenant

    schema = "refcross_" + uuid4().hex
    new_tables = {"referral_level_sets", "referral_memberships", "referral_deposit_snapshots",
                  "referral_awards", "referral_audit", "deposit_referral_commissions"}
    first = Path("docs/sql/referral_level_sets.sql").read_text(encoding="utf-8")
    first = first.replace("public.", f"{schema}.").replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    second = Path("docs/sql/referral_cross_workspace_mapping.sql").read_text(encoding="utf-8")
    second = second.replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    with pg_app.app_context(), db.engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            Base.metadata.create_all(bind=conn, tables=[
                table for name, table in Base.metadata.tables.items() if name not in new_tables
            ])
            tenant_id, root_id, child_id, deposit_id, payout_id = [uuid4() for _ in range(5)]
            conn.execute(Tenant.__table__.insert().values(id=tenant_id, name="Synthetic", slug="synthetic"))
            root_code, child_code = "R22TABCD23", "C234DEFG45"
            for uid, code in ((root_id, root_code), (child_id, child_code)):
                conn.execute(User.__table__.insert().values(
                    id=uid, tenant_id=tenant_id, email=f"{uid}@example.test",
                    password_hash="synthetic", full_name="Cross Workspace Test",
                    role="investor", status="active", referral_code=code,
                ))
            conn.execute(Referral.__table__.insert().values(
                tenant_id=tenant_id, referrer_id=root_id, referred_user_id=child_id,
                code_used=root_code, status="active",
            ))
            conn.execute(Transaction.__table__.insert().values(
                id=deposit_id, tenant_id=tenant_id, user_id=child_id, kind="deposit",
                direction="credit", status="pending", amount_cents=100_000,
                description="Synthetic pending deposit", details={},
            ))
            cursor = conn.connection.driver_connection.cursor()
            try:
                cursor.execute(first, prepare=False)
                conn.exec_driver_sql("""
                    CREATE TABLE deposit_referral_commissions (
                      id uuid PRIMARY KEY, tenant_id uuid NOT NULL, beneficiary_id uuid NOT NULL,
                      source_user_id uuid NOT NULL, deposit_id uuid NOT NULL, transaction_id uuid NOT NULL UNIQUE,
                      level integer NOT NULL, rate_bps integer NOT NULL, amount_cents bigint NOT NULL,
                      created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
                      CONSTRAINT uq_deposit_commission_beneficiary UNIQUE(deposit_id,beneficiary_id)
                    )
                """)
                cursor.execute(second, prepare=False)
                cursor.execute(second, prepare=False)
            finally:
                cursor.close()
            assert conn.scalar(text("SELECT member_tenant_id FROM referral_memberships WHERE user_id=:user"),
                               {"user": child_id}) == tenant_id
            columns = {row[0] for row in conn.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name='referral_awards'
            """))}
            assert {"beneficiary_tenant_id", "level_set_tenant_id"}.issubset(columns)
            assert conn.scalar(text("SELECT state FROM referral_deposit_snapshots WHERE deposit_id=:id"),
                               {"id": deposit_id}) == "review"
            assert conn.scalar(text("SELECT status FROM transactions WHERE id=:id"),
                               {"id": deposit_id}) == "pending"
            assert conn.scalar(text("SELECT count(*) FROM referral_awards")) == 0
            assert conn.scalar(text("SELECT count(*) FROM referral_memberships")) == 1
            assert conn.scalar(text("SELECT count(*) FROM referral_level_sets")) == 2
        finally:
            transaction.rollback()
    with pg_app.app_context(), db.engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": schema}) is None
def test_migration_preserves_legacy_graph_and_is_repeatable(pg_app):
    """Exercise SQL inside a disposable transaction-scoped schema, always rolled back."""
    from pathlib import Path
    from sqlalchemy import text
    from app.models import Base, Referral, Tenant

    schema = "refplan_" + uuid4().hex
    new_tables = {"referral_level_sets", "referral_memberships", "referral_deposit_snapshots",
                  "referral_awards", "referral_audit"}
    sql = Path("docs/sql/referral_level_sets.sql").read_text(encoding="utf-8")
    sql = sql.replace("public.", f"{schema}.")
    sql = sql.replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    with pg_app.app_context(), db.engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            Base.metadata.create_all(bind=conn, tables=[
                t for name, t in Base.metadata.tables.items() if name not in new_tables])
            tenant_id, root_id, child_id, deposit_id = [uuid4() for _ in range(4)]
            conn.execute(Tenant.__table__.insert().values(id=tenant_id, name="Synthetic", slug="synthetic"))
            for uid, code in ((root_id, "8UJBED6N"), (child_id, "BBBBBBBBBB")):
                conn.execute(User.__table__.insert().values(id=uid, tenant_id=tenant_id,
                    email=f"{uid}@example.test", password_hash="synthetic", full_name="Test Member",
                    role="investor", status="active", referral_code=code))
            conn.execute(Referral.__table__.insert().values(tenant_id=tenant_id, referrer_id=root_id,
                referred_user_id=child_id, code_used="8UJBED6N", status="active"))
            conn.execute(Transaction.__table__.insert().values(id=deposit_id, tenant_id=tenant_id,
                user_id=child_id, kind="deposit", direction="credit", status="pending",
                amount_cents=100_000, description="Synthetic pending", details={}))
            cursor = conn.connection.driver_connection.cursor()
            try:
                cursor.execute(sql, prepare=False)
                cursor.execute(sql, prepare=False)
            finally:
                cursor.close()
            assert conn.scalar(text("SELECT count(*) FROM referral_level_sets")) == 2
            assert conn.scalar(text("SELECT count(*) FROM referral_memberships")) == 1
            assert conn.scalar(text("SELECT code FROM referral_level_sets WHERE owner_id=:owner"),
                               {"owner": root_id}) == "8UJBED6N"
            assert conn.scalar(text("SELECT code FROM referral_level_sets WHERE owner_id=:owner"),
                               {"owner": child_id}) == "BBBBBBBBBB"
            assert conn.scalar(text("SELECT code_used FROM referral_memberships WHERE user_id=:user"),
                               {"user": child_id}) == "8UJBED6N"
            assert conn.scalar(text("SELECT state FROM referral_deposit_snapshots")) == "review"
            assert conn.scalar(text("SELECT count(*) FROM referral_awards")) == 0
            assert conn.scalar(text("SELECT status FROM transactions")) == "pending"
        finally:
            transaction.rollback()
    with pg_app.app_context(), db.engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": schema}) is None


@pytest.mark.parametrize("code", ["8UJBED6", "8UJBED6N0", "0UJBED6N"])
def test_migration_rejects_invalid_legacy_referral_code_atomically(pg_app, code):
    """Only the verified 8-character and current 10-character formats are allowed."""
    from pathlib import Path
    from sqlalchemy import text
    from app.models import Base, Tenant, User

    schema = "refbadcode_" + uuid4().hex
    new_tables = {"referral_level_sets", "referral_memberships", "referral_deposit_snapshots",
                  "referral_awards", "referral_audit"}
    sql = Path("docs/sql/referral_level_sets.sql").read_text(encoding="utf-8")
    sql = sql.replace("public.", f"{schema}.")
    sql = sql.replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    with pg_app.app_context(), db.engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            Base.metadata.create_all(bind=conn, tables=[
                t for name, t in Base.metadata.tables.items() if name not in new_tables])
            tenant_id, user_id = uuid4(), uuid4()
            conn.execute(Tenant.__table__.insert().values(
                id=tenant_id, name="Synthetic", slug="synthetic"))
            conn.execute(User.__table__.insert().values(
                id=user_id, tenant_id=tenant_id, email=f"{user_id}@example.test",
                password_hash="synthetic", full_name="Test Member", role="investor",
                status="active", referral_code=code))
            cursor = conn.connection.driver_connection.cursor()
            try:
                with pytest.raises(Exception, match="Invalid legacy referral codes"):
                    cursor.execute(sql, prepare=False)
            finally:
                cursor.close()
        finally:
            transaction.rollback()
    with pg_app.app_context(), db.engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": schema}) is None


def test_migration_rejects_partial_schema_atomically(pg_app):
    """An unmarked partial schema is rejected and the isolated transaction is rolled back."""
    from pathlib import Path
    from sqlalchemy import text

    schema = "refpartial_" + uuid4().hex
    sql = Path("docs/sql/referral_level_sets.sql").read_text(encoding="utf-8")
    sql = sql.replace("public.", f"{schema}.")
    sql = sql.replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    with pg_app.app_context(), db.engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            conn.exec_driver_sql("CREATE TABLE referral_memberships (id integer)")
            cursor = conn.connection.driver_connection.cursor()
            try:
                with pytest.raises(Exception, match="Partial referral set schema"):
                    cursor.execute(sql, prepare=False)
            finally:
                cursor.close()
        finally:
            transaction.rollback()
    with pg_app.app_context(), db.engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": schema}) is None


def test_migration_rejects_marked_incompatible_schema_atomically(pg_app):
    """A previously marked schema missing a required global unique key is rejected."""
    from pathlib import Path
    from sqlalchemy import text
    from app.models import Base

    schema = "refmarked_" + uuid4().hex
    new_tables = {"referral_level_sets", "referral_memberships", "referral_deposit_snapshots",
                  "referral_awards", "referral_audit"}
    sql = Path("docs/sql/referral_level_sets.sql").read_text(encoding="utf-8")
    sql = sql.replace("public.", f"{schema}.")
    sql = sql.replace("BEGIN;", "", 1).rsplit("COMMIT;", 1)[0]
    with pg_app.app_context(), db.engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            Base.metadata.create_all(bind=conn, tables=[
                t for name, t in Base.metadata.tables.items() if name not in new_tables])
            cursor = conn.connection.driver_connection.cursor()
            try:
                cursor.execute(sql, prepare=False)
            finally:
                cursor.close()
            conn.exec_driver_sql("ALTER TABLE referral_memberships DROP CONSTRAINT uq_ref_membership_user")
            cursor = conn.connection.driver_connection.cursor()
            try:
                with pytest.raises(Exception, match="Missing or incompatible referral constraint"):
                    cursor.execute(sql, prepare=False)
            finally:
                cursor.close()
        finally:
            transaction.rollback()
    with pg_app.app_context(), db.engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": schema}) is None
