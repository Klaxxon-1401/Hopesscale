"""Guarded PostgreSQL referral-set concurrency and accounting."""
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import ReferralAward, ReferralLevelSet, ReferralMembership, Transaction, User, Wallet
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
