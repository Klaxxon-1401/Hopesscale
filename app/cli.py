"""Flask CLI commands for local setup and scheduled daily return settlement."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.schema import CreateTable

from .extensions import db
from .config import BASE_DIR
from .models import (
    DepositReferralCommission, Investment, Referral, ReferralCommission, Tenant, Transaction, User, Wallet,
)
from .models import AdminFeeCredit, AdminFeeWallet, EmailOTPChallenge
from .models import WithdrawalAddress, WithdrawalAddressChangeRequest
from .models import ReferralAward, ReferralAudit, ReferralDepositSnapshot, ReferralLevelSet, ReferralMembership
from .models.investment import generate_account_code
from .models.user import generate_referral_code
from .seed import (
    create_demo_operations,
    ensure_demo_accounts,
    ensure_demo_operations,
    reset_demo_members,
    seed_demo,
)
from .services.investments import credit_due_returns
from .utils import is_valid_referral_code, normalize_email, normalize_mobile_number


def _apply_email_otp_schema(connection) -> None:
    """Apply/validate the additive SQLite email-OTP schema in one transaction."""
    inspector = inspect(connection)
    if "users" not in inspector.get_table_names():
        raise click.ClickException("The users table is missing; refusing OTP migration.")
    columns = {column["name"]: column for column in inspector.get_columns("users")}
    for name, sql_type in (("mobile_number", "VARCHAR(16)"), ("email_verified_at", "DATETIME")):
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE users ADD COLUMN {name} {sql_type}")
        elif name == "mobile_number" and "16" not in str(columns[name]["type"]):
            raise click.ClickException("The existing users.mobile_number column is incompatible.")
        elif name == "email_verified_at" and "DATETIME" not in str(columns[name]["type"]).upper():
            raise click.ClickException("The existing users.email_verified_at column is incompatible.")
        elif name in columns and not columns[name]["nullable"]:
            raise click.ClickException(f"The existing users.{name} column must be nullable.")

    inspector = inspect(connection)
    stored_mobiles = connection.execute(
        text("SELECT mobile_number FROM users WHERE mobile_number IS NOT NULL")
    ).scalars().all()
    if any(normalize_mobile_number(value) != value for value in stored_mobiles):
        raise click.ClickException("Existing mobile numbers are not canonical E.164; manual review is required.")
    if len(stored_mobiles) != len(set(stored_mobiles)):
        raise click.ClickException("Duplicate existing mobile numbers found; manual review is required.")
    mobile_index = {
        item["name"]: item for item in inspector.get_indexes("users")
    }.get("uq_users_mobile_number")
    if mobile_index and (
        not mobile_index.get("unique") or mobile_index.get("column_names") != ["mobile_number"]
    ):
        raise click.ClickException("The existing mobile-number unique index is incompatible.")
    if not mobile_index:
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX uq_users_mobile_number ON users (mobile_number)"
        )

    if "email_otp_challenges" not in inspector.get_table_names():
        EmailOTPChallenge.__table__.create(connection, checkfirst=False)
        return

    base_required = {
        "id", "tenant_id", "user_id", "purpose", "code_digest", "issued_at", "expires_at",
        "attempt_count", "max_attempts", "consumed_at", "invalidated_at", "created_at", "updated_at",
    }
    before = {column["name"] for column in inspector.get_columns("email_otp_challenges")}
    if not base_required.issubset(before):
        raise click.ClickException("The existing email_otp_challenges schema is incomplete or incompatible.")

    otp_columns = {column["name"]: column for column in inspector.get_columns("email_otp_challenges")}
    for name, sql_type in (("context_kind", "VARCHAR(32)"), ("context_digest", "VARCHAR(64)")):
        if name not in otp_columns:
            # Existing OTP rows are retained but made unusable for new context-bound flows.
            default = " NOT NULL DEFAULT 'legacy'" if name == "context_kind" else ""
            connection.exec_driver_sql(f"ALTER TABLE email_otp_challenges ADD COLUMN {name} {sql_type}{default}")
        elif sql_type not in str(otp_columns[name]["type"]).upper():
            raise click.ClickException(f"The existing email_otp_challenges.{name} column is incompatible.")

    inspector = inspect(connection)
    otp_columns = {column["name"]: column for column in inspector.get_columns("email_otp_challenges")}
    if otp_columns["context_kind"]["nullable"]:
        raise click.ClickException("The existing email_otp_challenges.context_kind column must be non-null.")

    required = {
        "id", "tenant_id", "user_id", "purpose", "context_kind", "context_digest", "code_digest", "issued_at", "expires_at",
        "attempt_count", "max_attempts", "consumed_at", "invalidated_at", "created_at", "updated_at",
    }
    existing = {column["name"] for column in inspector.get_columns("email_otp_challenges")}
    indexes = {item["name"]: item for item in inspector.get_indexes("email_otp_challenges")}
    foreign_keys = inspector.get_foreign_keys("email_otp_challenges")
    checks = inspector.get_check_constraints("email_otp_challenges")
    expected_fks = {
        ("tenant_id", "tenants", "id"),
        ("user_id", "users", "id"),
    }
    actual_fks = {
        (fk["constrained_columns"][0], fk["referred_table"], fk["referred_columns"][0])
        for fk in foreign_keys
        if len(fk["constrained_columns"]) == 1 and len(fk["referred_columns"]) == 1
    }
    normal_index = indexes.get("ix_email_otp_user_purpose_created")
    active_index = indexes.get("uq_email_otp_one_active_purpose")
    if (
        not required.issubset(existing)
        or normal_index is None
        or normal_index.get("column_names") != ["tenant_id", "user_id", "purpose", "created_at"]
        or active_index is None
          or active_index.get("column_names") not in (
              ["tenant_id", "user_id", "purpose"],
              ["tenant_id", "user_id", "purpose", "context_kind"],
          )
        or not active_index.get("unique")
        or actual_fks != expected_fks
        or not any("registration" in str(check.get("sqltext", "")) for check in checks)
          or not any("attempt_count" in str(check.get("sqltext", "")) for check in checks)
    ):
        raise click.ClickException("The existing email_otp_challenges schema is incomplete or incompatible.")
    connection.exec_driver_sql("DROP INDEX IF EXISTS uq_email_otp_one_active_purpose")
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX uq_email_otp_one_active_purpose "
        "ON email_otp_challenges (tenant_id, user_id, purpose, context_kind) "
        "WHERE consumed_at IS NULL AND invalidated_at IS NULL"
    )


@click.command("migrate-email-otp")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_email_otp_command(confirm: str) -> None:
    """Back up and add OTP fields to the one configured local SQLite database."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("This additive migration is restricted to local development.")
    url = db.engine.url
    expected = (BASE_DIR / "instance" / "hopesscale.db").resolve()
    if url.drivername != "sqlite" or url.database in {None, "", ":memory:"}:
        raise click.ClickException("Refusing migration: configured database is not the approved local SQLite file.")
    configured = Path(url.database).resolve()
    if configured != expected:
        raise click.ClickException("Refusing migration: database target is not the approved active local database.")
    if not configured.is_file():
        raise click.ClickException("The approved active database file does not exist.")

    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    backup = configured.with_name(f"{configured.stem}_before_email_otp_{stamp}{configured.suffix}")
    if backup.exists():
        raise click.ClickException("The timestamped backup path already exists; refusing to overwrite it.")
    with sqlite3.connect(str(configured)) as source, sqlite3.connect(str(backup)) as target:
        source.backup(target)
    with db.engine.connect() as connection:
        # SQLite's legacy driver mode may defer BEGIN for DDL. Start explicitly
        # so ALTER TABLE and CREATE TABLE participate in the same rollback.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            _apply_email_otp_schema(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            # Keep the backup as the exact pre-migration state for review.
            raise
    click.echo(f"Email OTP schema applied to the approved local database. Backup: {backup.name}")


def _apply_referral_sets_sqlite_schema(connection) -> dict[str, int]:
    """Create the five Phase 2 tables and preserve legacy referral attribution."""
    tables = (
        ReferralLevelSet.__table__, ReferralMembership.__table__,
        ReferralDepositSnapshot.__table__, ReferralAward.__table__, ReferralAudit.__table__,
    )
    table_names = {table.name for table in tables}
    inspector = inspect(connection)
    existing_names = set(inspector.get_table_names())
    present = table_names.intersection(existing_names)
    if present and present != table_names:
        raise click.ClickException("Partial referral-set schema found; manual review required.")

    user_rows = connection.execute(
        select(User.id, User.tenant_id, User.referral_code, User.created_at, User.updated_at)
    ).mappings().all()
    users = {row["id"]: row for row in user_rows}
    codes = [row["referral_code"] for row in user_rows]
    if any(not is_valid_referral_code(code or "") for code in codes):
        raise click.ClickException("Invalid existing member referral code found; manual review required.")
    if len(codes) != len(set(codes)):
        raise click.ClickException("Duplicate existing member referral code found; manual review required.")

    referral_rows = connection.execute(
        select(Referral.id, Referral.tenant_id, Referral.referrer_id, Referral.referred_user_id,
               Referral.code_used, Referral.status, Referral.created_at, Referral.updated_at)
    ).mappings().all()
    parents: dict[UUID, UUID] = {}
    for edge in referral_rows:
        referrer = users.get(edge["referrer_id"])
        child = users.get(edge["referred_user_id"])
        if (referrer is None or child is None or edge["referrer_id"] == edge["referred_user_id"]
                or edge["tenant_id"] != referrer["tenant_id"] or edge["tenant_id"] != child["tenant_id"]
                or edge["referred_user_id"] in parents):
            raise click.ClickException("Existing referral relationships are inconsistent; manual review required.")
        parents[edge["referred_user_id"]] = edge["referrer_id"]
    for start in parents:
        seen: set[UUID] = set()
        current = start
        while current in parents:
            if current in seen:
                raise click.ClickException("Existing referral cycle found; manual review required.")
            seen.add(current)
            current = parents[current]

    # These parent keys are already unique by primary ID. Explicit composite
    # indexes make SQLite enforce the same tenant-scoped foreign keys as PostgreSQL.
    for table_name, index_name in (("users", "uq_user_id_tenant"),
                                   ("transactions", "uq_transaction_id_tenant")):
        current = {index["name"]: index for index in inspect(connection).get_indexes(table_name)}
        index = current.get(index_name)
        expected_columns = ["id", "tenant_id"]
        if index and (not index.get("unique") or index.get("column_names") != expected_columns):
            raise click.ClickException(f"Existing {index_name} index is incompatible.")
        if not index:
            connection.exec_driver_sql(
                f"CREATE UNIQUE INDEX {index_name} ON {table_name} (id, tenant_id)"
            )

    if not present:
        for table in tables:
            table.create(connection, checkfirst=False)
    else:
        for table in tables:
            current_inspector = inspect(connection)
            columns = {column["name"] for column in current_inspector.get_columns(table.name)}
            if not {column.name for column in table.columns}.issubset(columns):
                raise click.ClickException(f"Existing {table.name} schema is incomplete; manual review required.")
            expected_indexes = {index.name for index in table.indexes}
            actual_indexes = {index["name"] for index in current_inspector.get_indexes(table.name)}
            if not expected_indexes.issubset(actual_indexes):
                raise click.ClickException(f"Existing {table.name} indexes are incomplete; manual review required.")
            expected_foreign_keys = set()
            for constraint in table.foreign_key_constraints:
                elements = list(constraint.elements)
                expected_foreign_keys.add((
                    tuple(column.name for column in constraint.columns),
                    elements[0].column.table.name,
                    tuple(element.column.name for element in elements),
                ))
            actual_foreign_keys = {
                (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                for fk in current_inspector.get_foreign_keys(table.name)
            }
            if not expected_foreign_keys.issubset(actual_foreign_keys):
                raise click.ClickException(f"Existing {table.name} tenant/record foreign keys are incomplete; manual review required.")

    set_table = ReferralLevelSet.__table__
    member_table = ReferralMembership.__table__
    snapshot_table = ReferralDepositSnapshot.__table__
    initial_sets: dict[uuid.UUID, uuid.UUID] = {}
    sets_created = 0
    for row in user_rows:
        existing = connection.execute(
            select(set_table.c.id, set_table.c.tenant_id, set_table.c.code).where(
                set_table.c.owner_id == row["id"], set_table.c.is_initial.is_(True)
            )
        ).first()
        if existing:
            if existing.tenant_id != row["tenant_id"] or existing.code != row["referral_code"]:
                raise click.ClickException("An existing initial referral set conflicts with its member code.")
            initial_sets[row["id"]] = existing.id
            continue
        set_id = uuid4()
        connection.execute(set_table.insert().values(
            id=set_id, tenant_id=row["tenant_id"], owner_id=row["id"], is_initial=True,
            status="approved", code=row["referral_code"], approved_at=row["created_at"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        ))
        initial_sets[row["id"]] = set_id
        sets_created += 1

    memberships_created = 0
    for edge in referral_rows:
        set_id = initial_sets.get(edge["referrer_id"])
        if set_id is None:
            raise click.ClickException("A legacy referral has no matching initial set; manual review required.")
        existing = connection.execute(
            select(member_table.c.id, member_table.c.level_set_id, member_table.c.code_used).where(
                member_table.c.user_id == edge["referred_user_id"]
            )
        ).first()
        if existing:
            if existing.level_set_id != set_id or existing.code_used != edge["code_used"]:
                raise click.ClickException("Existing referral membership conflicts with legacy attribution.")
            continue
        connection.execute(member_table.insert().values(
            id=uuid4(), tenant_id=edge["tenant_id"], user_id=edge["referred_user_id"],
            member_tenant_id=users[edge["referred_user_id"]]["tenant_id"],
            level_set_id=set_id, code_used=edge["code_used"], active=edge["status"] == "active",
            created_at=edge["created_at"], updated_at=edge["updated_at"],
        ))
        memberships_created += 1

    deposits = connection.execute(
        select(Transaction.id, Transaction.tenant_id, Transaction.created_at, Transaction.updated_at)
        .where(Transaction.kind == "deposit", Transaction.status == "pending")
    ).mappings().all()
    snapshots_created = 0
    for deposit in deposits:
        exists = connection.execute(
            select(snapshot_table.c.id).where(snapshot_table.c.deposit_id == deposit["id"])
        ).first()
        if exists:
            continue
        connection.execute(snapshot_table.insert().values(
            id=uuid4(), tenant_id=deposit["tenant_id"], deposit_id=deposit["id"],
            state="review", recipients=[], reviewed_by_id=None,
            created_at=deposit["created_at"], updated_at=deposit["updated_at"],
        ))
        snapshots_created += 1

    return {"initial_sets": sets_created, "memberships": memberships_created,
            "pending_deposit_reviews": snapshots_created}


@click.command("migrate-referral-sets-sqlite")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_referral_sets_sqlite_command(confirm: str) -> None:
    """Back up and add Phase 2 referral-set schema to the one local SQLite DB."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("This migration is restricted to local development.")
    url = db.engine.url
    expected = (BASE_DIR / "instance" / "hopesscale.db").resolve()
    if url.drivername != "sqlite" or url.database in {None, "", ":memory:"}:
        raise click.ClickException("Refusing migration: configured database is not the approved local SQLite file.")
    configured = Path(url.database).resolve()
    if configured != expected or not configured.is_file():
        raise click.ClickException("Refusing migration: target is not the approved existing local database.")
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    backup = configured.with_name(f"{configured.stem}_before_referral_sets_{stamp}{configured.suffix}")
    if backup.exists():
        raise click.ClickException("The timestamped backup path already exists; refusing to overwrite it.")
    with sqlite3.connect(str(configured)) as source, sqlite3.connect(str(backup)) as target:
        source.backup(target)
    with db.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            result = _apply_referral_sets_sqlite_schema(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    click.echo(
        f"Referral-set schema installed. Initial sets: {result['initial_sets']}; "
        f"memberships: {result['memberships']}; pending deposits held for review: "
        f"{result['pending_deposit_reviews']}. Backup: {backup.name}"
    )


def _migrate_referral_cross_workspace_sqlite(connection) -> dict[str, int]:
    """Atomically rebuild referral tables for separated set/member tenants.

    Only referral metadata tables are rebuilt. Existing financial transaction
    and commission amounts are copied byte-for-byte; historical commission
    tenant metadata remains NULL when it was not recorded before this upgrade.
    """
    tables = (
        ReferralLevelSet.__table__, ReferralMembership.__table__,
        ReferralDepositSnapshot.__table__, ReferralAward.__table__,
        DepositReferralCommission.__table__,
    )
    names = {table.name for table in tables}
    inspector = inspect(connection)
    if not names.issubset(set(inspector.get_table_names())):
        raise click.ClickException("Required referral tables are missing; manual review required.")

    new_fields = {
        "referral_memberships": {"member_tenant_id"},
        "referral_awards": {"beneficiary_tenant_id", "level_set_tenant_id"},
        "deposit_referral_commissions": {"beneficiary_tenant_id"},
    }
    present_new = {
        table_name: new_fields.get(table_name, set()).intersection(
            {column["name"] for column in inspector.get_columns(table_name)}
        )
        for table_name in names
    }
    if any(present_new[name] for name in present_new) and any(
        present_new[name] != new_fields.get(name, set()) for name in present_new
    ):
        raise click.ClickException("Partial cross-workspace referral schema found; manual review required.")
    if all(present_new[name] == new_fields.get(name, set()) for name in present_new):
        # A completed schema must include every model column and FK. Never treat
        # a few matching columns as proof that an interrupted/manual schema is safe.
        for table in tables:
            current = inspect(connection)
            actual_columns = {item["name"] for item in current.get_columns(table.name)}
            expected_columns = {column.name for column in table.columns}
            if actual_columns != expected_columns:
                raise click.ClickException(f"Existing {table.name} is incompatible; manual review required.")
            expected_fks = {
                (tuple(column.name for column in constraint.columns),
                 list(constraint.elements)[0].column.table.name,
                 tuple(element.column.name for element in constraint.elements))
                for constraint in table.foreign_key_constraints
            }
            actual_fks = {
                (tuple(item["constrained_columns"]), item["referred_table"],
                 tuple(item["referred_columns"]))
                for item in current.get_foreign_keys(table.name)
            }
            if not expected_fks.issubset(actual_fks):
                raise click.ClickException(f"Existing {table.name} foreign keys are incomplete.")
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        if violations:
            raise click.ClickException("Existing referral foreign-key data is inconsistent; manual review required.")
        invalid_members = connection.exec_driver_sql("""
            SELECT count(*) FROM referral_memberships m
            LEFT JOIN users u ON u.id=m.user_id
            LEFT JOIN referral_level_sets s ON s.id=m.level_set_id
            WHERE u.id IS NULL OR s.id IS NULL OR u.tenant_id<>m.member_tenant_id
               OR s.tenant_id<>m.tenant_id
        """).scalar_one()
        if invalid_members:
            raise click.ClickException("Existing referral membership tenant metadata is inconsistent.")
        return {"tables_rebuilt": 0}

    token = "__phaseb_cross_workspace"
    staging = {table.name: f"{table.name}{token}" for table in tables}
    old = {table.name: f"{table.name}{token}_old" for table in tables}
    current_names = set(inspect(connection).get_table_names())
    if current_names.intersection(set(staging.values()) | set(old.values())):
        raise click.ClickException("Referral migration staging table exists; manual review required.")

    prior_index_sql = {
        table.name: [row[0] for row in connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
            (table.name,),
        ).all()]
        for table in tables
    }

    # Refuse data that cannot be carried into the target model exactly.
    for table in tables:
        actual_columns = {item["name"] for item in inspect(connection).get_columns(table.name)}
        expected_old = {column.name for column in table.columns} - new_fields.get(table.name, set())
        if actual_columns != expected_old:
            raise click.ClickException(f"Existing {table.name} columns differ from the supported prior schema.")
    broken_members = connection.exec_driver_sql("""
        SELECT count(*) FROM referral_memberships m
        LEFT JOIN users u ON u.id=m.user_id
        LEFT JOIN referral_level_sets s ON s.id=m.level_set_id
        WHERE u.id IS NULL OR s.id IS NULL OR s.tenant_id<>m.tenant_id
           OR u.tenant_id<>m.tenant_id
    """).scalar_one()
    if broken_members:
        raise click.ClickException("Existing referral memberships are inconsistent; manual review required.")

    # Build all new tables and copy rows before swapping any names. The caller
    # holds one BEGIN IMMEDIATE transaction with FK enforcement disabled only
    # for the rebuild; PRAGMA foreign_key_check runs before commit.
    for table in tables:
        ddl = str(CreateTable(table).compile(dialect=connection.dialect))
        ddl = ddl.replace(f"CREATE TABLE {table.name}", f"CREATE TABLE {staging[table.name]}", 1)
        if ddl == str(CreateTable(table).compile(dialect=connection.dialect)):
            raise click.ClickException(f"Could not prepare the {table.name} schema rebuild.")
        connection.exec_driver_sql(ddl)
        source_columns = {item["name"] for item in inspect(connection).get_columns(table.name)}
        target_columns = []
        expressions = []
        for column in table.columns:
            if column.name == "member_tenant_id" and table.name == "referral_memberships":
                target_columns.append(column.name)
                expressions.append(f"(SELECT tenant_id FROM users WHERE users.id=legacy.user_id)")
            elif column.name in source_columns:
                target_columns.append(column.name)
                expressions.append(f"legacy.{column.name}")
            elif column.nullable or column.server_default is not None:
                continue
            else:
                raise click.ClickException(f"Cannot preserve required {table.name}.{column.name}.")
        columns_sql = ", ".join(target_columns)
        values_sql = ", ".join(expressions)
        connection.exec_driver_sql(
            f"INSERT INTO {staging[table.name]} ({columns_sql}) "
            f"SELECT {values_sql} FROM {table.name} AS legacy"
        )

    for table in tables:
        connection.exec_driver_sql(f"ALTER TABLE {table.name} RENAME TO {old[table.name]}")
    for table in tables:
        connection.exec_driver_sql(f"ALTER TABLE {staging[table.name]} RENAME TO {table.name}")
    for table in tables:
        connection.exec_driver_sql(f"DROP TABLE {old[table.name]}")
    for table in tables:
        for index in table.indexes:
            index.create(connection, checkfirst=True)
        for statement in prior_index_sql[table.name]:
            if statement.upper().startswith("CREATE UNIQUE INDEX "):
                statement = statement.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
            elif statement.upper().startswith("CREATE INDEX "):
                statement = statement.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
            connection.exec_driver_sql(statement)
    violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    if violations:
        raise click.ClickException(
            f"Foreign-key validation failed after referral rebuild ({violations[:5]}); transaction rolled back."
        )
    return {"tables_rebuilt": len(tables)}


@click.command("migrate-referral-cross-workspace-sqlite")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_referral_cross_workspace_sqlite_command(confirm: str) -> None:
    """Back up and transactionally separate referral-set and member tenancy."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("This migration is restricted to local development.")
    url = db.engine.url
    expected = (BASE_DIR / "instance" / "hopesscale.db").resolve()
    if url.drivername != "sqlite" or url.database in {None, "", ":memory:"}:
        raise click.ClickException("Refusing migration: configured database is not the approved local SQLite file.")
    configured = Path(url.database).resolve()
    if configured != expected or not configured.is_file():
        raise click.ClickException("Refusing migration: target is not the approved existing local database.")
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    backup = configured.with_name(f"{configured.stem}_before_referral_cross_workspace_{stamp}{configured.suffix}")
    if backup.exists():
        raise click.ClickException("The timestamped backup path already exists; refusing to overwrite it.")
    with sqlite3.connect(str(configured)) as source, sqlite3.connect(str(backup)) as target:
        source.backup(target)
    with db.engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            result = _migrate_referral_cross_workspace_sqlite(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    click.echo(f"Cross-workspace referral schema verified. Tables rebuilt: {result['tables_rebuilt']}. Backup: {backup.name}")


def _apply_admin_service_fee_sqlite_schema(connection) -> dict[str, int]:
    """Add fee-wallet tables and the model's partial deposit-reference index."""
    tables = (AdminFeeWallet.__table__, AdminFeeCredit.__table__)
    names = {table.name for table in tables}
    present = names.intersection(inspect(connection).get_table_names())
    if present and present != names:
        raise click.ClickException("Partial admin service-fee schema found; manual review required.")

    duplicate = connection.execute(text("""
        SELECT external_reference, COUNT(*)
        FROM transactions
        WHERE kind='deposit' AND external_reference IS NOT NULL
        GROUP BY external_reference HAVING COUNT(*) > 1 LIMIT 1
    """)).first()
    if duplicate:
        raise click.ClickException("Duplicate deposit external references exist; reconcile before adding the unique index.")

    if not present:
        AdminFeeWallet.__table__.create(connection, checkfirst=False)
        AdminFeeCredit.__table__.create(connection, checkfirst=False)
    else:
        for table in tables:
            current_inspector = inspect(connection)
            columns = {column["name"] for column in current_inspector.get_columns(table.name)}
            if not {column.name for column in table.columns}.issubset(columns):
                raise click.ClickException(f"Existing {table.name} table is incomplete; manual review required.")
            expected_indexes = {index.name for index in table.indexes}
            actual_indexes = {index["name"] for index in current_inspector.get_indexes(table.name)}
            if not expected_indexes.issubset(actual_indexes):
                raise click.ClickException(f"Existing {table.name} indexes are incomplete; manual review required.")
            expected_fks = set()
            for constraint in table.foreign_key_constraints:
                elements = list(constraint.elements)
                expected_fks.add((tuple(column.name for column in constraint.columns),
                                  elements[0].column.table.name,
                                  tuple(element.column.name for element in elements)))
            actual_fks = {
                (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                for fk in current_inspector.get_foreign_keys(table.name)
            }
            if not expected_fks.issubset(actual_fks):
                raise click.ClickException(f"Existing {table.name} foreign keys are incomplete; manual review required.")

    index_name = "uq_transactions_deposit_external_reference"
    index = {item["name"]: item for item in inspect(connection).get_indexes("transactions")}.get(index_name)
    if index and (not index.get("unique") or index.get("column_names") != ["external_reference"]):
        raise click.ClickException("Existing deposit-reference index is incompatible; manual review required.")
    if not index:
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX uq_transactions_deposit_external_reference "
            "ON transactions (external_reference) "
            "WHERE kind = 'deposit' AND external_reference IS NOT NULL"
        )
    return {"fee_wallet_tables_created": 0 if present else 2,
            "deposit_reference_index_created": 0 if index else 1}


@click.command("migrate-admin-service-fee-sqlite")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_admin_service_fee_sqlite_command(confirm: str) -> None:
    """Back up and close local service-fee schema gaps in the active SQLite DB."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("This migration is restricted to local development.")
    url = db.engine.url
    expected = (BASE_DIR / "instance" / "hopesscale.db").resolve()
    if url.drivername != "sqlite" or url.database in {None, "", ":memory:"}:
        raise click.ClickException("Refusing migration: configured database is not the approved local SQLite file.")
    configured = Path(url.database).resolve()
    if configured != expected or not configured.is_file():
        raise click.ClickException("Refusing migration: target is not the approved existing local database.")
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    backup = configured.with_name(f"{configured.stem}_before_admin_fee_schema_{stamp}{configured.suffix}")
    if backup.exists():
        raise click.ClickException("The timestamped backup path already exists; refusing to overwrite it.")
    with sqlite3.connect(str(configured)) as source, sqlite3.connect(str(backup)) as target:
        source.backup(target)
    with db.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            result = _apply_admin_service_fee_sqlite_schema(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    click.echo(
        f"Admin service-fee schema complete. Tables created: {result['fee_wallet_tables_created']}; "
        f"deposit-reference index created: {result['deposit_reference_index_created']}. "
        f"Backup: {backup.name}"
    )


def _validate_withdrawal_address_schema(connection) -> bool:
    """Return True for a matching schema; reject partial or incompatible tables."""
    tables = (WithdrawalAddress.__table__, WithdrawalAddressChangeRequest.__table__)
    inspector = inspect(connection)
    existing = set(inspector.get_table_names())
    required_parents = {"users", "email_otp_challenges"}
    if not required_parents.issubset(existing):
        raise click.ClickException("Required users or email OTP tables are missing; refusing address migration.")
    present = {table.name for table in tables}.intersection(existing)
    if present and len(present) != len(tables):
        raise click.ClickException("Only part of the withdrawal address schema exists; manual review is required.")
    if not present:
        return False

    for table in tables:
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        expected_columns = {column.name for column in table.columns}
        indexes = {item["name"]: item for item in inspector.get_indexes(table.name)}
        expected_indexes = {item.name: item for item in table.indexes}
        if not expected_columns.issubset(columns):
            raise click.ClickException(f"Existing {table.name} columns are incomplete; manual review is required.")
        for index_name, expected in expected_indexes.items():
            actual = indexes.get(index_name)
            if (actual is None or actual.get("column_names") != [column.name for column in expected.columns]
                    or bool(actual.get("unique")) != bool(expected.unique)):
                raise click.ClickException(f"Existing {table.name} index {index_name} is incompatible.")
        actual_unique = {
            tuple(item["column_names"])
            for item in inspector.get_unique_constraints(table.name)
        }
        expected_unique = {
            tuple(constraint.columns.keys())
            for constraint in table.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        }
        if not expected_unique.issubset(actual_unique):
            raise click.ClickException(f"Existing {table.name} unique constraints are incomplete or incompatible.")
        actual_fks = {
            (tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
            for item in inspector.get_foreign_keys(table.name)
        }
        expected_fks = {
            (tuple(constraint.columns.keys()), next(iter(constraint.elements)).column.table.name,
             tuple(element.column.name for element in constraint.elements))
            for constraint in table.foreign_key_constraints
        }
        if not expected_fks.issubset(actual_fks):
            raise click.ClickException(f"Existing {table.name} foreign keys are incomplete or incompatible.")
        expected_checks = {
            constraint.name for constraint in table.constraints
            if constraint.__class__.__name__ == "CheckConstraint"
        }
        actual_checks = {
            item["name"] for item in inspector.get_check_constraints(table.name)
        }
        if not expected_checks.issubset(actual_checks):
            raise click.ClickException(f"Existing {table.name} check constraints are incomplete or incompatible.")
    return True


@click.command("migrate-withdrawal-addresses")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_withdrawal_addresses_command(confirm: str) -> None:
    """Back up and add the two permanent withdrawal address tables locally."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("This additive migration is restricted to local development.")
    url = db.engine.url
    expected_db = (BASE_DIR / "instance" / "hopesscale.db").resolve()
    if url.drivername != "sqlite" or url.database in {None, "", ":memory:"}:
        raise click.ClickException("Refusing migration: configured database is not the approved local SQLite file.")
    configured = Path(url.database).resolve()
    if configured != expected_db or not configured.is_file():
        raise click.ClickException("Refusing migration: database target is not the approved active local SQLite database.")

    with db.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            already_exists = _validate_withdrawal_address_schema(connection)
            connection.rollback()
        except Exception:
            connection.rollback()
            raise
    if already_exists:
        click.echo("Withdrawal address schema already exists and matches the application models; no changes made.")
        return

    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    backup = configured.with_name(f"{configured.stem}_before_withdrawal_addresses_{stamp}{configured.suffix}")
    if backup.exists():
        raise click.ClickException("The timestamped backup path already exists; refusing to overwrite it.")
    with sqlite3.connect(str(configured)) as source, sqlite3.connect(str(backup)) as target:
        source.backup(target)
    with db.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            for table in (WithdrawalAddress.__table__, WithdrawalAddressChangeRequest.__table__):
                table.create(connection, checkfirst=False)
            if not _validate_withdrawal_address_schema(connection):
                raise click.ClickException("Withdrawal address schema validation failed after creation.")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    click.echo(f"Withdrawal address schema applied. Backup: {backup.name}")




@click.command("wipe-test-users")
@click.option("--admin-email", required=True, help="Email of the admin account to preserve.")
@click.option("--confirm", required=True, help="Must exactly match the admin email.")
@with_appcontext
def wipe_test_users_command(admin_email: str, confirm: str) -> None:
    """Delete all platform data except one admin identity, wallet, and tenant."""
    if admin_email != confirm:
        raise click.ClickException("--confirm must exactly match --admin-email.")

    admin = db.session.scalar(
        select(User).where(User.email == admin_email, User.role == "admin")
    )
    if admin is None:
        raise click.ClickException("The requested admin account was not found.")

    other_admins = db.session.scalar(
        select(User.id).where(User.role == "admin", User.id != admin.id).limit(1)
    )
    if other_admins:
        raise click.ClickException(
            "More than one admin exists. Refusing to delete other admin accounts."
        )

    admin_tenant_id = admin.tenant_id
    admin_id = admin.id
    try:
        db.session.execute(delete(ReferralCommission))
        db.session.execute(delete(DepositReferralCommission))
        db.session.execute(delete(Referral))
        db.session.execute(delete(Investment))
        db.session.execute(delete(Transaction))
        db.session.execute(delete(Wallet).where(Wallet.user_id != admin_id))
        db.session.execute(delete(User).where(User.id != admin_id))
        db.session.execute(delete(Tenant).where(Tenant.id != admin_tenant_id))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    click.echo(
        f"Removed all non-admin users and platform activity. Preserved {admin_email}, "
        "the admin wallet, and the admin tenant."
    )


@click.command("migrate-member-ids")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_member_ids_command(confirm: str) -> None:
    """Replace legacy member IDs with unique ten-character IDs.

    Existing invite URLs for IDs that are changed will stop working.
    Historical Referral.code_used values remain as signup audit snapshots.
    """
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')

    users = list(db.session.scalars(select(User).order_by(User.created_at, User.id)).all())
    used_codes = {user.referral_code for user in users if user.referral_code}
    updated = 0
    try:
        for user in users:
            if is_valid_referral_code(user.referral_code):
                continue
            for _ in range(100):
                candidate = generate_referral_code()
                if candidate not in used_codes:
                    user.referral_code = candidate
                    used_codes.add(candidate)
                    updated += 1
                    break
            else:
                raise click.ClickException("Could not allocate a unique member ID. No changes were saved.")
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    click.echo(
        f"Updated {updated} member ID(s) to the ten-character format; "
        f"{len(users) - updated} already complied."
    )


@click.command("change-admin-email")
@click.option("--current-email", required=True, help="Current admin sign-in email.")
@click.option("--new-email", required=True, help="New admin sign-in email.")
@click.option("--confirm", required=True, help="Must exactly match the new email.")
@with_appcontext
def change_admin_email_command(current_email: str, new_email: str, confirm: str) -> None:
    """Change one admin's sign-in email without changing its password."""
    current_email = normalize_email(current_email)
    new_email = normalize_email(new_email)
    if not current_email or not new_email or new_email != normalize_email(confirm):
        raise click.ClickException("--confirm must exactly match --new-email.")
    admin = db.session.scalar(
        select(User).where(User.email == current_email, User.role == "admin")
    )
    if admin is None:
        raise click.ClickException("The current admin account was not found.")
    existing = db.session.scalar(select(User.id).where(User.email == new_email))
    if existing and existing != admin.id:
        raise click.ClickException("The new email is already used by another account.")
    admin.email = new_email
    db.session.commit()
    click.echo(f"Admin sign-in email changed to {new_email}. Password unchanged.")

@click.command("set-admin-password")
@with_appcontext
def set_admin_password_command() -> None:
    """Set a private password for the single Hopesscale administrator."""
    admin_email = "admin@hopesscale.com"
    admin = db.session.scalar(
        select(User).where(User.email == admin_email, User.role == "admin")
    )
    if admin is None:
        raise click.ClickException(
            "admin@hopesscale.com was not found. Initialise the local demo database first."
        )

    other_admin = db.session.scalar(
        select(User.id).where(User.role == "admin", User.id != admin.id).limit(1)
    )
    if other_admin is not None:
        raise click.ClickException(
            "More than one administrator exists. No password was changed; review admin accounts first."
        )

    password = click.prompt(
        "New password for admin@hopesscale.com",
        hide_input=True,
        confirmation_prompt=True,
    )
    minimum = int(current_app.config.get("MIN_PASSWORD_LENGTH", 12))
    if len(password) < minimum:
        raise click.ClickException(f"Use at least {minimum} characters.")
    if len(password) > 128:
        raise click.ClickException("Password must be 128 characters or fewer.")
    if password.casefold() in {
        "password1234", "passwordpassword", "qwertyuiop12", "letmein123456", "123456789012"
    }:
        raise click.ClickException("That password is too common. Choose a stronger one.")

    admin.set_password(password)
    db.session.commit()
    click.echo("Administrator password updated. It was not displayed or stored in the source code.")


@click.command("init-db")
@click.option("--seed", is_flag=True, help="Create the Hopesscale local demo workspace.")
@with_appcontext
def init_db_command(seed: bool) -> None:
    """Create tables for a fresh local SQLite database.

    Production deployments should run versioned Alembic migrations instead;
    this command exists to keep the prototype easy to start.
    """
    db.create_all()
    ensure_tier_columns()
    click.echo("Database tables are ready.")
    if seed:
        created = seed_demo()
        if created:
            click.echo("Hopesscale demo workspace seeded. Set the administrator password with: flask --app run.py set-admin-password")
        else:
            click.echo("Demo workspace already exists; top-up check running.")
        # Repairs databases seeded by older releases (e.g. a missing admin
        # account) without touching existing balances or transactions.
        result = ensure_demo_accounts()
        if result["created"] or result["repaired"]:
            click.echo(
                "Demo accounts created: "
                f"{', '.join(result['created']) or 'none'}; repaired: "
                f"{', '.join(result['repaired']) or 'none'}."
            )
        operations = ensure_demo_operations()
        if operations["created"]:
            click.echo(
                "Demo operations created: " + ", ".join(operations["created"]) + "."
            )


@click.command("ensure-demo")
@with_appcontext
def ensure_demo_command() -> None:
    """Create or repair demo sign-ins and reviewable Operations samples."""
    if current_app.config.get("ENV_NAME") == "production":
        raise click.ClickException("Refusing to prepare demo data in production.")
    result = ensure_demo_accounts()
    operations = ensure_demo_operations()
    click.echo(
        "Demo accounts ready. Created: "
        f"{', '.join(result['created']) or 'none'}; repaired: "
        f"{', '.join(result['repaired']) or 'none'}."
    )
    click.echo(
        "Demo operations ready. Created: "
        f"{', '.join(operations['created']) or 'none'}."
    )


@click.command("reset-demo-members")
@with_appcontext
def reset_demo_members_command() -> None:
    """Replace seeded demo members/activity while preserving the admin account."""
    if current_app.config.get("ENV_NAME") == "production":
        raise click.ClickException("Refusing to reset demo data in production.")
    result = reset_demo_members()
    click.echo(
        "Demo members reset. Removed: "
        f"{', '.join(result['removed']) or 'none'}; created: "
        f"{', '.join(result['created']) or 'none'}; repaired: "
        f"{', '.join(result['repaired']) or 'none'}."
    )


@click.command("seed-operations")
@with_appcontext
def seed_operations_command() -> None:
    """Add a fresh pair of sample deposit/withdrawal requests for review."""
    if current_app.config.get("ENV_NAME") == "production":
        raise click.ClickException("Refusing to seed demo data in production.")
    result = create_demo_operations()
    click.echo(
        "Demo operations created: "
        f"{', '.join(result['created']) or 'none'}."
    )


@click.command("seed-demo")
@with_appcontext
def seed_demo_command() -> None:
    """Seed the fictional demo workspace."""
    if current_app.config.get("ENV_NAME") == "production":
        raise click.ClickException("Refusing to seed demo data in production.")
    created = seed_demo()
    click.echo(
        "Demo workspace seeded."
        if created
        else "Demo workspace already exists; no changes made."
    )


@click.command("credit-returns")
@click.option(
    "--as-of",
    "as_of",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Deprecated. Settlement uses the current UTC time; only today's date is accepted.",
)
@with_appcontext
def credit_returns_command(as_of: datetime | None) -> None:
    """Accrue returns and settle on the authorized UTC dates."""
    from .models.base import utcnow
    if as_of and as_of.date() != utcnow().date():
        raise click.ClickException("Settlement cannot be backdated or future-dated.")
    result = credit_due_returns()
    click.echo(
        f"Credited {result.credited_count} return(s), "
        f"${result.credited_cents / 100:,.2f}, "
        f"matured {result.investments_matured} position(s)."
    )


def ensure_tier_columns() -> None:
    """Add tier and split-payout snapshot columns to existing demo databases."""
    with db.engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if "users" in tables:
            user_columns = {column["name"] for column in inspect(connection).get_columns("users")}
            if "tier_code" not in user_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE users ADD COLUMN tier_code VARCHAR(16) NOT NULL DEFAULT 'finpulse'"
                )
            connection.exec_driver_sql(
                "UPDATE users SET tier_code = 'finpulse' WHERE tier_code IN ('tier1', 'tier2')"
            )
        if "investments" in tables:
            investment_columns = {
                column["name"] for column in inspect(connection).get_columns("investments")
            }
            if "source_deposit_id" not in investment_columns:
                source_deposit_type = (
                    "UUID" if connection.dialect.name == "postgresql" else "CHAR(32)"
                )
                connection.exec_driver_sql(
                    f"ALTER TABLE investments ADD COLUMN source_deposit_id {source_deposit_type}"
                )
                connection.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_investments_source_deposit_id "
                    "ON investments (source_deposit_id)"
                )
            if "notice_seen" not in investment_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE investments ADD COLUMN notice_seen BOOLEAN NOT NULL DEFAULT FALSE"
                )
            if "monthly_return_base_cents" not in investment_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE investments ADD COLUMN monthly_return_base_cents BIGINT"
                )
            if "installments_credited" not in investment_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE investments ADD COLUMN installments_credited INTEGER NOT NULL DEFAULT 0"
                )
            if "account_code" not in investment_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE investments ADD COLUMN account_code VARCHAR(16)"
                )

            rows = connection.execute(
                text("SELECT id FROM investments WHERE account_code IS NULL OR account_code = ''")
            ).fetchall()
            used_codes = set(
                connection.execute(
                    text(
                        "SELECT account_code FROM investments "
                        "WHERE account_code IS NOT NULL AND account_code != ''"
                    )
                ).scalars()
            )
            for (investment_id,) in rows:
                code = generate_account_code()
                while code in used_codes:
                    code = generate_account_code()
                used_codes.add(code)
                connection.execute(
                    text(
                        "UPDATE investments SET account_code = :code "
                        "WHERE id = :investment_id"
                    ),
                    {"code": code, "investment_id": investment_id},
                )
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_investments_account_code "
                "ON investments (account_code)"
            )



@click.command("migrate-deposit-hash-index")
@click.option("--confirm", required=True, help='Must be exactly "MIGRATE".')
@with_appcontext
def migrate_deposit_hash_index_command(confirm: str) -> None:
    """Install a global unique index for submitted blockchain deposit hashes."""
    if confirm != "MIGRATE":
        raise click.ClickException('--confirm must exactly match "MIGRATE".')
    if current_app.config.get("ENV_NAME") not in {"development", "testing", "production"}:
        raise click.ClickException("This migration is not available in the selected environment.")

    with db.engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if "transactions" not in tables:
            raise click.ClickException("The transactions table does not exist. Run init-db first.")
        duplicates = connection.execute(text("""
            SELECT lower(external_reference), COUNT(*)
            FROM transactions
            WHERE kind = 'deposit' AND external_reference IS NOT NULL
            GROUP BY lower(external_reference)
            HAVING COUNT(*) > 1
            LIMIT 10
        """)).fetchall()
        if duplicates:
            examples = ", ".join(str(row[0]) for row in duplicates)
            raise click.ClickException(
                "Duplicate deposit transaction hashes exist; reconcile them before adding the unique index: "
                + examples
            )
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_transactions_deposit_external_reference "
            "ON transactions (external_reference) "
            "WHERE kind = 'deposit' AND external_reference IS NOT NULL"
        )

    click.echo("Global unique index installed for deposit transaction hashes.")

def register_cli(app) -> None:
    app.cli.add_command(migrate_email_otp_command)
    app.cli.add_command(migrate_withdrawal_addresses_command)
    app.cli.add_command(migrate_referral_sets_sqlite_command)
    app.cli.add_command(migrate_referral_cross_workspace_sqlite_command)
    app.cli.add_command(migrate_admin_service_fee_sqlite_command)
    app.cli.add_command(set_admin_password_command)
    app.cli.add_command(wipe_test_users_command)
    app.cli.add_command(change_admin_email_command)
    app.cli.add_command(migrate_member_ids_command)
    app.cli.add_command(migrate_deposit_hash_index_command)
    app.cli.add_command(init_db_command)
    app.cli.add_command(seed_demo_command)
    app.cli.add_command(ensure_demo_command)
    app.cli.add_command(reset_demo_members_command)
    app.cli.add_command(seed_operations_command)
    app.cli.add_command(credit_returns_command)
