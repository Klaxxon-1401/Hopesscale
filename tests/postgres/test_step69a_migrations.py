"""Transactional PostgreSQL rehearsal of Step 69A schemas in a throwaway schema."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.extensions import db

pytestmark = pytest.mark.postgres_concurrency


def _run_script(connection, schema, name):
    sql = (Path(__file__).parents[2] / "docs" / "sql" / name).read_text(encoding="utf-8")
    sql = sql.replace("BEGIN;", "").replace("COMMIT;", "").replace("public.", f"{schema}.")
    connection.connection.driver_connection.execute(sql, prepare=False)


def _base_schema(connection, schema):
    connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
    connection.exec_driver_sql('CREATE TABLE tenants (id uuid PRIMARY KEY)')
    connection.exec_driver_sql(
        'CREATE TABLE users (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, '
        'UNIQUE(id, tenant_id))'
    )


def test_step69a_postgres_migrations_are_repeatable_and_keep_schema_in_transaction(pg_app):
    with pg_app.app_context():
        engine = db.engine
    schema = "hs_otp_rehearsal_" + uuid4().hex[:16]
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        _base_schema(connection, schema)
        for migration in (
            "email_otp.sql", "profile_change_requests.sql", "withdrawal_addresses.sql",
        ):
            _run_script(connection, schema, migration)
        # The same files must validate and remain safe on a repeat execution.
        for migration in (
            "email_otp.sql", "profile_change_requests.sql", "withdrawal_addresses.sql",
        ):
            _run_script(connection, schema, migration)
        tables = set(connection.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=:schema"
        ), {"schema": schema}).scalars())
        assert tables == {
            "tenants", "users", "email_otp_challenges", "profile_change_requests",
            "withdrawal_addresses", "withdrawal_address_change_requests",
        }
        otp_columns = set(connection.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=:schema AND table_name='email_otp_challenges'"
        ), {"schema": schema}).scalars())
        assert {"context_kind", "context_digest"}.issubset(otp_columns)
        assert connection.execute(text(
            "SELECT count(*) FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid "
            "JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname=:schema AND c.contype='f' AND c.convalidated"
        ), {"schema": schema}).scalar_one() == 9
        assert connection.execute(text(
            "SELECT count(*) FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid "
            "JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname=:schema "
            "AND c.conname IN ('fk_withdrawal_address_change_user_tenant','fk_withdrawal_address_change_otp',"
            "'fk_withdrawal_address_change_reviewer','uq_withdrawal_address_change_otp',"
            "'withdrawal_address_change_network','withdrawal_address_change_status',"
            "'withdrawal_address_change_current_length','withdrawal_address_change_length',"
            "'withdrawal_address_change_decision_state')"
        ), {"schema": schema}).scalar_one() == 9
        connection.rollback()
        assert connection.execute(text("SELECT to_regnamespace(:schema)"), {"schema": schema}).scalar_one() is None
        connection.rollback()
    engine.dispose()


def test_step69a_incompatible_profile_schema_rolls_back_all_migration_objects(pg_app):
    with pg_app.app_context():
        engine = db.engine
    schema = "hs_bad_profile_" + uuid4().hex[:16]
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        _base_schema(connection, schema)
        _run_script(connection, schema, "email_otp.sql")
        connection.exec_driver_sql(
            'CREATE TABLE profile_change_requests (id uuid PRIMARY KEY, status integer)'
        )
        try:
            _run_script(connection, schema, "profile_change_requests.sql")
        except Exception:
            connection.rollback()
        else:
            pytest.fail("An incompatible existing profile schema was accepted.")
        assert connection.execute(text("SELECT to_regnamespace(:schema)"), {"schema": schema}).scalar_one() is None
        connection.rollback()
    engine.dispose()


def test_step69a_incompatible_withdrawal_address_schema_is_rejected_atomically(pg_app):
    with pg_app.app_context():
        engine = db.engine
    schema = "hs_bad_address_" + uuid4().hex[:16]
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        _base_schema(connection, schema)
        _run_script(connection, schema, "email_otp.sql")
        connection.exec_driver_sql('CREATE TABLE withdrawal_addresses (id uuid PRIMARY KEY, user_id text)')
        try:
            _run_script(connection, schema, "withdrawal_addresses.sql")
        except Exception:
            connection.rollback()
        else:
            pytest.fail("An incompatible existing withdrawal-address schema was accepted.")
        assert connection.execute(text("SELECT to_regnamespace(:schema)"), {"schema": schema}).scalar_one() is None
        connection.rollback()
    engine.dispose()
