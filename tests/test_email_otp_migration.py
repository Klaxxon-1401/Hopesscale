"""Additive OTP migration tests use only temporary SQLite files."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select

from app.cli import _apply_admin_service_fee_sqlite_schema, _apply_email_otp_schema
from app.cli import _apply_referral_sets_sqlite_schema
from app.models import ReferralLevelSet, ReferralMembership


def _legacy_database(path):
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("CREATE TABLE tenants (id CHAR(32) PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE users (id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, "
            "email VARCHAR(255) NOT NULL, FOREIGN KEY(tenant_id) REFERENCES tenants(id))"
        )
        connection.execute("INSERT INTO tenants (id) VALUES ('tenant-a')")
        connection.execute("INSERT INTO users (id, tenant_id, email) VALUES ('user-a', 'tenant-a', 'a@example.com')")


def test_email_otp_migration_is_repeatable_and_preserves_existing_user(tmp_path):
    path = tmp_path / "otp-migration.db"
    _legacy_database(path)
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            _apply_email_otp_schema(connection)
            connection.commit()
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            _apply_email_otp_schema(connection)
            connection.commit()
        inspector = inspect(engine)
        assert {"mobile_number", "email_verified_at"}.issubset(
            {column["name"] for column in inspector.get_columns("users")}
        )
        assert "email_otp_challenges" in inspector.get_table_names()
        mobile_index = {item["name"]: item for item in inspector.get_indexes("users")}["uq_users_mobile_number"]
        assert mobile_index["unique"]
        assert mobile_index["column_names"] == ["mobile_number"]
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
            assert connection.execute("SELECT email FROM users WHERE id='user-a'").fetchone()[0] == "a@example.com"
    finally:
        engine.dispose()


def test_incompatible_existing_otp_table_rolls_back_added_user_columns(tmp_path):
    path = tmp_path / "otp-incompatible.db"
    _legacy_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE email_otp_challenges (id CHAR(32) PRIMARY KEY)")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            with pytest.raises(Exception, match="incomplete or incompatible"):
                _apply_email_otp_schema(connection)
            connection.rollback()
        inspector = inspect(engine)
        assert {column["name"] for column in inspector.get_columns("users")} == {
            "id", "tenant_id", "email"
        }
        assert {column["name"] for column in inspector.get_columns("email_otp_challenges")} == {"id"}
    finally:
        engine.dispose()


def test_existing_email_otp_rows_are_preserved_and_marked_legacy(tmp_path):
    path = tmp_path / "otp-upgrade.db"
    _legacy_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE email_otp_challenges ("
            "id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, user_id CHAR(32) NOT NULL, "
            "purpose VARCHAR(20) NOT NULL, code_digest VARCHAR(64) NOT NULL, issued_at DATETIME NOT NULL, "
            "expires_at DATETIME NOT NULL, attempt_count INTEGER NOT NULL, max_attempts INTEGER NOT NULL, "
            "consumed_at DATETIME, invalidated_at DATETIME, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, "
            "CONSTRAINT ck_email_otp_challenges_email_otp_purpose CHECK (purpose IN ('registration','login','withdrawal')), "
            "CONSTRAINT ck_email_otp_challenges_email_otp_attempts CHECK (attempt_count >= 0 AND attempt_count <= max_attempts), "
            "FOREIGN KEY(tenant_id) REFERENCES tenants(id), FOREIGN KEY(user_id) REFERENCES users(id))"
        )
        connection.execute("CREATE INDEX ix_email_otp_user_purpose_created ON email_otp_challenges(tenant_id,user_id,purpose,created_at)")
        connection.execute("CREATE UNIQUE INDEX uq_email_otp_one_active_purpose ON email_otp_challenges(tenant_id,user_id,purpose) WHERE consumed_at IS NULL AND invalidated_at IS NULL")
        connection.execute(
            "INSERT INTO email_otp_challenges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("c" * 32, "tenant-a", "user-a", "login", "d" * 64,
             "2027-01-01 00:00:00", "2027-01-01 00:10:00", 0, 5, None, None,
             "2027-01-01 00:00:00", "2027-01-01 00:00:00"),
        )
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            _apply_email_otp_schema(connection)
            connection.commit()
        with sqlite3.connect(path) as connection:
            row = connection.execute(
                "SELECT id,context_kind,context_digest FROM email_otp_challenges"
            ).fetchone()
            assert row == ("c" * 32, "legacy", None)
        active = {item["name"]: item for item in inspect(engine).get_indexes("email_otp_challenges")}[
            "uq_email_otp_one_active_purpose"
        ]
        assert active["column_names"] == ["tenant_id", "user_id", "purpose", "context_kind"]
    finally:
        engine.dispose()


def test_referral_schema_migration_preserves_codes_and_copies_existing_edges():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE tenants (id CHAR(32) PRIMARY KEY)")
            connection.exec_driver_sql(
                "CREATE TABLE users (id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, "
                "referral_code VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, "
                "UNIQUE(id, tenant_id))"
            )
            connection.exec_driver_sql(
                "CREATE TABLE referrals (id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, "
                "referrer_id CHAR(32) NOT NULL, referred_user_id CHAR(32) NOT NULL, code_used VARCHAR(16) NOT NULL, "
                "status VARCHAR(20) NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE transactions (id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, "
                "kind VARCHAR(20) NOT NULL, status VARCHAR(20) NOT NULL, created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, UNIQUE(id, tenant_id))"
            )
            tenant_id, parent_id, child_id = uuid4(), uuid4(), uuid4()
            now = datetime.now(timezone.utc)
            connection.exec_driver_sql("INSERT INTO tenants (id) VALUES (?)", (tenant_id.hex,))
            connection.exec_driver_sql(
                "INSERT INTO users (id,tenant_id,referral_code,created_at,updated_at) VALUES (?,?,?,?,?)",
                [(parent_id.hex, tenant_id.hex, "ABCD2345", now.isoformat(), now.isoformat()),
                 (child_id.hex, tenant_id.hex, "EFGH6789", now.isoformat(), now.isoformat())],
            )
            connection.exec_driver_sql(
                "INSERT INTO referrals (id,tenant_id,referrer_id,referred_user_id,code_used,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uuid4().hex, tenant_id.hex, parent_id.hex, child_id.hex, "ABCD2345", "active",
                 now.isoformat(), now.isoformat()),
            )

        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            result = _apply_referral_sets_sqlite_schema(connection)
            connection.commit()
        assert result == {"initial_sets": 2, "memberships": 1, "pending_deposit_reviews": 0}
        with engine.connect() as connection:
            sets = connection.execute(select(ReferralLevelSet.owner_id, ReferralLevelSet.code)).all()
            membership = connection.execute(select(ReferralMembership.user_id, ReferralMembership.tenant_id,
                                                  ReferralMembership.code_used)).one()
            codes_by_owner = {owner: code for owner, code in sets}
            assert codes_by_owner[parent_id] == "ABCD2345"
            assert codes_by_owner[child_id] == "EFGH6789"
            assert membership.user_id == child_id
            assert membership.tenant_id == tenant_id
            assert membership.code_used == "ABCD2345"

        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            repeated = _apply_referral_sets_sqlite_schema(connection)
            connection.commit()
        assert repeated == {"initial_sets": 0, "memberships": 0, "pending_deposit_reviews": 0}
    finally:
        engine.dispose()


def _fee_schema_database(engine, duplicate=False):
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE tenants (id CHAR(32) PRIMARY KEY)")
        connection.exec_driver_sql(
            "CREATE TABLE transactions (id CHAR(32) PRIMARY KEY, tenant_id CHAR(32) NOT NULL, "
            "kind VARCHAR(20) NOT NULL, external_reference VARCHAR(255))"
        )
        if duplicate:
            connection.exec_driver_sql(
                "INSERT INTO transactions VALUES "
                "('tx-one','tenant-a','deposit','same-ref'),('tx-two','tenant-a','deposit','same-ref')"
            )


def test_admin_fee_schema_creation_and_repeatability_in_temporary_sqlite():
    engine = create_engine("sqlite://")
    try:
        _fee_schema_database(engine)
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            first = _apply_admin_service_fee_sqlite_schema(connection)
            connection.commit()
        assert first == {"fee_wallet_tables_created": 2, "deposit_reference_index_created": 1}
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            second = _apply_admin_service_fee_sqlite_schema(connection)
            connection.commit()
        assert second == {"fee_wallet_tables_created": 0, "deposit_reference_index_created": 0}
        inspector = inspect(engine)
        assert {"admin_fee_wallets", "admin_fee_credits"}.issubset(inspector.get_table_names())
        index = {item["name"]: item for item in inspector.get_indexes("transactions")}
        assert index["uq_transactions_deposit_external_reference"]["unique"]
        assert index["uq_transactions_deposit_external_reference"]["column_names"] == ["external_reference"]
    finally:
        engine.dispose()


def test_duplicate_deposit_references_refuse_fee_schema_migration():
    engine = create_engine("sqlite://")
    try:
        _fee_schema_database(engine, duplicate=True)
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            with pytest.raises(Exception, match="Duplicate deposit external references"):
                _apply_admin_service_fee_sqlite_schema(connection)
            connection.rollback()
        inspector = inspect(engine)
        assert "admin_fee_wallets" not in inspector.get_table_names()
        assert "admin_fee_credits" not in inspector.get_table_names()
        assert "uq_transactions_deposit_external_reference" not in {
            item["name"] for item in inspector.get_indexes("transactions")
        }
    finally:
        engine.dispose()
