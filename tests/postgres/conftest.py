"""Opt-in, local-only PostgreSQL fixtures. Never remove existing database objects."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import subprocess
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app import create_app
from app.config import TestingConfig
from app.extensions import db
from app.models import AdminFeeCredit, AdminFeeWallet, Transaction, User, Wallet
from app.services.errors import ServiceError
from app.services.ledger import credit
from app.services.wallet import request_withdrawal
from tests.conftest import make_user


def _local_password():
    # The installer preparation stored this password with Windows user DPAPI.
    command = r"""
$ErrorActionPreference = 'Stop'
$secret = Get-Content -LiteralPath (Join-Path $env:LOCALAPPDATA 'HopesscalePostgres\admin-password.dpapi') | ConvertTo-SecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
try { [Console]::Write([Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
"""
    result = subprocess.run(
        ["pwsh.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if result.returncode or not result.stdout.strip():
        pytest.fail("Unable to read the local DPAPI PostgreSQL credential.", pytrace=False)
    return result.stdout.strip()


@pytest.fixture(scope="session")
def pg_app(request):
    if not request.config.getoption("--run-postgres-concurrency"):
        pytest.skip("Pass --run-postgres-concurrency to use the isolated database.")

    phase2g = request.config.getoption("--postgres-phase2g-database")
    phaseb = request.config.getoption("--postgres-phaseb-database")
    settlement = request.config.getoption("--postgres-settlement-database")
    step75 = request.config.getoption("--postgres-step75-database")
    referral_schema = request.config.getoption("--postgres-referral-schema")
    if sum((phase2g, phaseb, settlement, step75)) > 1:
        pytest.fail("Select only one PostgreSQL test database.", pytrace=False)
    if referral_schema and not phase2g:
        pytest.fail("Referral schema opt-in requires the Phase 2G target.", pytrace=False)
    database = ("hopesscale_step75_validation_test" if step75 else
                "hopesscale_phaseb_validation_test" if phaseb else
                "hopesscale_phase2g_test" if phase2g else
                "hopesscale_settlement_test" if settlement else "hopesscale_concurrency_test")
    password = _local_password()
    url = URL.create(
        "postgresql+psycopg", username="postgres", password=password,
        host="127.0.0.1", port=5432, database=database,
    )
    options = {
        "pool_size": 8, "max_overflow": 0, "hide_parameters": True,
        "connect_args": {
            "hostaddr": "127.0.0.1", "connect_timeout": 5,
            "options": "-c statement_timeout=12000 -c lock_timeout=5000",
        },
    }
    # Override only during factory construction, then restore SQLite defaults.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(TestingConfig, "SQLALCHEMY_DATABASE_URI", url)
        patch.setattr(TestingConfig, "SQLALCHEMY_ENGINE_OPTIONS", options)
        application = create_app("testing")
    application.config["ALLOW_TEST_RETURN_CUTOFFS"] = True
    with application.app_context():
        engine = db.engine
    try:
        with engine.connect() as guard:
            target = guard.execute(text(
                "SELECT current_database(), host(inet_server_addr()), "
                "inet_server_port(), current_setting('server_version_num')"
            )).one()
            if tuple(target) != (database, "127.0.0.1", 5432, "180007"):
                pytest.fail("Unexpected PostgreSQL target or version.", pytrace=False)
            locked = guard.scalar(text("SELECT pg_try_advisory_lock(718170204)"))
            if not locked:
                pytest.fail("Another concurrency suite owns the test database.", pytrace=False)
            try:
                objects = guard.execute(text(
                    "SELECT n.nspname, c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                    "AND n.nspname NOT LIKE 'pg_%' "
                    "AND c.relkind IN ('r','p','f','v','m','S')"
                )).all()
                if objects:
                    if not (phase2g or phaseb or step75 or request.config.getoption("--reuse-postgres-concurrency")):
                        pytest.fail(
                            "Test database is not empty. Explicit schema reuse is required.",
                            pytrace=False,
                        )
                    expected = {("public", name) for name in db.metadata.tables}
                    new_tables = {"referral_level_sets", "referral_memberships",
                                  "referral_deposit_snapshots", "referral_awards", "referral_audit"}
                    actual_objects = {tuple(row) for row in objects}
                    legacy = referral_schema and actual_objects == expected - {("public", n) for n in new_tables}
                    if actual_objects != expected and not legacy:
                        pytest.fail("Unexpected database objects; refusing reuse.", pytrace=False)
                    inspector = inspect(guard)
                    for name, table in db.metadata.tables.items():
                        if legacy and name in new_tables:
                            continue
                        actual = {column["name"]: column for column in inspector.get_columns(name)}
                        if set(actual) != set(table.columns.keys()):
                            pytest.fail("Unexpected table columns; refusing reuse.", pytrace=False)
                        for column in table.columns:
                            found = actual[column.name]
                            if (
                                found["type"].compile(dialect=guard.dialect)
                                != column.type.compile(dialect=guard.dialect)
                                or found["nullable"] != column.nullable
                            ):
                                pytest.fail("Unexpected column definition; refusing reuse.", pytrace=False)
                        primary = inspector.get_pk_constraint(name)["constrained_columns"]
                        if primary != [column.name for column in table.primary_key]:
                            pytest.fail("Unexpected primary key; refusing reuse.", pytrace=False)
                    if legacy:
                        # Only additive objects on the verified local Phase 2G schema.
                        guard.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_id_tenant ON users(id, tenant_id)"))
                        guard.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_transaction_id_tenant ON transactions(id, tenant_id)"))
                        db.metadata.create_all(bind=guard, tables=[db.metadata.tables[n] for n in new_tables],
                                               checkfirst=False)
                else:
                    if phase2g or phaseb:
                        pytest.fail("The explicitly selected pre-initialized schema is missing; refusing initialization.", pytrace=False)
                    db.metadata.create_all(bind=guard, checkfirst=False)
                guard.commit()
                yield application
            finally:
                guard.rollback()
                guard.execute(text("SELECT pg_advisory_unlock(718170204)"))
                guard.commit()
    finally:
        engine.dispose()


@pytest.fixture
def pg_member(pg_app, monkeypatch):
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: date(2027, 1, 10))
    with pg_app.app_context():
        member = make_user(email=f"pg-{uuid4().hex}@example.test")
        credit(
            wallet=member.wallet, amount_cents=10_000, kind="return",
            description="Synthetic daily return",
            details={"credit_type": "daily_deposit_growth"},
        )
        db.session.commit()
        return member.id, member.tenant_id


@pytest.fixture
def pg_request():
    def request(member, amount=5_000, token=None):
        user = db.session.get(User, member[0])
        withdrawal = request_withdrawal(
            user=user, amount_cents=amount, bucket="scheduled", request_token=token,
        )
        return withdrawal.id
    return request


@pytest.fixture
def pg_pending(pg_app, pg_member, pg_request):
    with pg_app.app_context():
        return pg_request(pg_member)


@pytest.fixture
def pg_race(pg_app):
    def run(*operations):
        barrier = Barrier(len(operations), timeout=8)

        def worker(operation):
            with pg_app.app_context():
                try:
                    pid = db.session.scalar(text("SELECT pg_backend_pid()"))
                    barrier.wait()
                    try:
                        return pid, "ok", operation()
                    except ServiceError as exc:
                        return pid, "rejected", exc.message
                finally:
                    db.session.rollback()
                    db.session.remove()

        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            futures = [executor.submit(worker, operation) for operation in operations]
            results = [future.result(timeout=20) for future in futures]
        assert len({result[0] for result in results}) == len(operations)
        return [(status, value) for _, status, value in results]
    return run


@pytest.fixture
def pg_snapshot(pg_app):
    with pg_app.app_context():
        engine = db.engine

    def read(member):
        user_id, tenant_id = member
        with Session(engine) as session:
            wallet = session.scalar(select(Wallet).where(Wallet.user_id == user_id))
            transactions = session.scalars(select(Transaction).where(
                Transaction.tenant_id == tenant_id, Transaction.user_id == user_id,
            )).all()
            fee_wallet = session.get(AdminFeeWallet, tenant_id)
            fee_credits = session.scalars(select(AdminFeeCredit).where(
                AdminFeeCredit.tenant_id == tenant_id,
            )).all()
            return {
                "available": wallet.available_balance_cents,
                "reserved": wallet.pending_withdrawal_cents,
                "transactions": [{
                    "id": tx.id, "kind": tx.kind, "status": tx.status,
                    "amount": tx.amount_cents, "details": dict(tx.details or {}),
                    "idempotency_key": tx.idempotency_key,
                } for tx in transactions],
                "fee_balance": fee_wallet.balance_cents if fee_wallet else 0,
                "fees": [(fee.withdrawal_id, fee.amount_cents) for fee in fee_credits],
            }
    return read
