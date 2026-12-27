"""Flask CLI commands for local setup and scheduled daily return settlement."""

from __future__ import annotations

from datetime import datetime

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import delete, inspect, select, text

from .extensions import db
from .models import (
    DepositReferralCommission, Investment, Referral, ReferralCommission, Tenant, Transaction, User, Wallet,
)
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
from .utils import is_valid_referral_code, normalize_email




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
