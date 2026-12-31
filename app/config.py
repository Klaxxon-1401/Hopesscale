"""Application configuration.

Values are read from environment variables so the same code can run locally
against SQLite and in production against PostgreSQL behind a TLS proxy.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _database_uri() -> str:
    """Return a SQLAlchemy URI, normalising hosted PostgreSQL URLs."""
    uri = os.getenv("DATABASE_URL", "").strip()
    if not uri:
        return f"sqlite:///{BASE_DIR / 'instance' / 'hopesscale.db'}"
    if uri.startswith("postgres://"):
        uri = uri.replace("postgres://", "postgresql://", 1)
    if uri.startswith("postgresql://"):
        # requirements-postgres.txt installs psycopg v3, not psycopg2.
        uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)
    return uri


load_dotenv(BASE_DIR / ".env")


class Config:
    # ---------------------------------------------------------------- core
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-this-secret-key")
    APP_NAME = "Hopesscale"
    SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "desk@hopesscale.example")
    ENV_NAME = os.getenv("APP_ENV", "development").lower()
    DEBUG = False
    TESTING = False

    # ------------------------------------------------------------ database
    SQLALCHEMY_DATABASE_URI = _database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
    }

    # ------------------------------------------------------------- session
    SESSION_COOKIE_NAME = "hopesscale_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.getenv("SESSION_HOURS", "8")))
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)

    # --------------------------------------------------------------- forms
    WTF_CSRF_ENABLED = True
    # Flask-WTF expects this value in seconds and passes it to itsdangerous
    # as ``max_age``. A timedelta here fails at request time on modern
    # itsdangerous releases, so keep it an integer.
    WTF_CSRF_TIME_LIMIT = 4 * 60 * 60
    MAX_CONTENT_LENGTH = 256 * 1024  # No uploads; keep request bodies small.

    # ------------------------------------------------------------ security
    TRUST_PROXY_HEADERS = _env_bool("TRUST_PROXY_HEADERS", False)
    FORCE_HTTPS = _env_bool("FORCE_HTTPS", False)
    RATELIMIT_ENABLED = _env_bool("RATELIMIT_ENABLED", True)
    RATELIMIT_STORAGE_URI = os.getenv("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_DEFAULT = os.getenv("RATELIMIT_DEFAULT", "300 per hour")
    MIN_PASSWORD_LENGTH = 12

    # ------------------------------------------------------- password reset
    PASSWORD_RESET_TOKEN_MAX_AGE = int(os.getenv("PASSWORD_RESET_TOKEN_MAX_AGE", "1800"))
    MAIL_SERVER = os.getenv("MAIL_SERVER", "smtp.hostinger.com").strip()
    MAIL_PORT = int(os.getenv("MAIL_PORT", "465"))
    MAIL_USE_TLS = _env_bool("MAIL_USE_TLS", False)
    MAIL_USE_SSL = _env_bool("MAIL_USE_SSL", True)
    MAIL_USERNAME = os.getenv("MAIL_USERNAME", "").strip()
    MAIL_PASSWORD = os.getenv("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.getenv("MAIL_DEFAULT_SENDER", "noreply@hopesscale.com").strip()

    # ---------------------------------------------------------- demo / ops
    # Destructive simulation endpoints are available only while this is true.
    DEMO_MODE = _env_bool("DEMO_MODE", True)
    DEMO_MEMBER_PASSWORD = os.getenv("DEMO_MEMBER_PASSWORD", "HopesscaleDemo!2026")
    WITHDRAWAL_MIN_CENTS = 1_500  # $15.00 — smallest supported withdrawal

    # Public receiving addresses supplied by the operator for each network.
    DEPOSIT_ADDRESSES = {
        "bsc": os.getenv(
            "DEPOSIT_ADDRESS_BSC",
            "0x9d41eD95c91d74B1B23a864aFFD06381399F68A9"
        ).strip(),
        "tron": os.getenv(
            "DEPOSIT_ADDRESS_TRON",
            "TFtKnhq2PrU5abK2y3jfFySU42C5jnPafg"
        ).strip(),
    }

    # Page size for ledger views.
    TRANSACTIONS_PER_PAGE = 12


class DevelopmentConfig(Config):
    ENV_NAME = "development"
    DEBUG = True
    DEMO_MODE = _env_bool("DEMO_MODE", True)
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)


class TestingConfig(Config):
    ENV_NAME = "testing"
    TESTING = True
    DEBUG = True
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    DEMO_MODE = True
    SECRET_KEY = "test-secret-key-with-sufficient-length"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_ENGINE_OPTIONS = {}


class ProductionConfig(Config):
    ENV_NAME = "production"
    DEBUG = False
    DEMO_MODE = False
    SESSION_COOKIE_SECURE = True
    TRUST_PROXY_HEADERS = _env_bool("TRUST_PROXY_HEADERS", True)
    FORCE_HTTPS = _env_bool("FORCE_HTTPS", True)

    @classmethod
    def validate(cls) -> None:
        """Fail closed when production-critical settings are missing."""
        problems: list[str] = []
        secret = os.getenv("SECRET_KEY", "")
        if len(secret) < 32:
            problems.append("SECRET_KEY must be set to at least 32 characters")
        if not os.getenv("DATABASE_URL", "").strip():
            problems.append("DATABASE_URL must point at PostgreSQL")
        if os.getenv("DEMO_MODE", "false").lower() in {"1", "true", "yes"}:
            problems.append("DEMO_MODE must be disabled in production")
        if not _env_bool("TRUST_PROXY_HEADERS", True):
            problems.append("TRUST_PROXY_HEADERS must be enabled behind a TLS proxy")
        if problems:
            raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))


class DemoConfig(Config):
    """Hardened hosted configuration that keeps fictional demo workflows on."""

    ENV_NAME = "demo"
    DEBUG = False
    DEMO_MODE = _env_bool("DEMO_MODE", True)
    SESSION_COOKIE_SECURE = True
    TRUST_PROXY_HEADERS = _env_bool("TRUST_PROXY_HEADERS", True)
    FORCE_HTTPS = _env_bool("FORCE_HTTPS", True)

    @classmethod
    def validate(cls) -> None:
        """Require deployment-grade transport, signing, and database settings."""
        problems: list[str] = []
        secret = os.getenv("SECRET_KEY", "")
        database_url = os.getenv("DATABASE_URL", "").strip()
        if len(secret) < 32:
            problems.append("SECRET_KEY must be set to at least 32 characters")
        if not database_url.startswith(
            ("postgres://", "postgresql://", "postgresql+psycopg://")
        ):
            problems.append("DATABASE_URL must point at PostgreSQL")
        if not _env_bool("TRUST_PROXY_HEADERS", True):
            problems.append("TRUST_PROXY_HEADERS must be enabled behind Render's proxy")
        if not _env_bool("FORCE_HTTPS", True):
            problems.append("FORCE_HTTPS must be enabled for a hosted demo")
        if not _env_bool("SESSION_COOKIE_SECURE", True):
            problems.append("SESSION_COOKIE_SECURE must be enabled for a hosted demo")
        if problems:
            raise RuntimeError("Unsafe demo deployment configuration: " + "; ".join(problems))


CONFIG_MAP = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
    "demo": DemoConfig,
}
