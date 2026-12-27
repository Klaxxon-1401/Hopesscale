"""Verify withdrawal transaction cleanup and actual PostgreSQL lock release."""

from uuid import uuid4

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import User, Wallet
from app.routes import wallet as wallet_routes
from app.services import wallet as wallet_service
from app.services.errors import ServiceError
from tests.conftest import login

pytestmark = pytest.mark.postgres_concurrency


def _assert_wallet_unlocked(app, member):
    with app.app_context():
        engine = db.engine
    # A separate connection must be able to acquire the row lock immediately.
    with Session(engine) as independent:
        wallet_id = independent.scalar(
            select(Wallet.id).where(
                Wallet.user_id == member[0], Wallet.tenant_id == member[1],
            ).with_for_update(nowait=True)
        )
        assert wallet_id is not None
        independent.rollback()


def _assert_clean(app, member, snapshot, expected):
    assert not db.session().in_transaction()
    assert snapshot(member) == expected
    _assert_wallet_unlocked(app, member)


def test_failure_immediately_after_wallet_lock(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    before = pg_snapshot(pg_member)
    original = wallet_service._user_wallet
    failure = RuntimeError("Injected failure after wallet lock")

    def fail(user):
        original(user)
        raise failure

    monkeypatch.setattr(wallet_service, "_user_wallet", fail)
    with pg_app.app_context():
        with pytest.raises(RuntimeError) as exc:
            pg_request(pg_member, token=uuid4().hex)
        assert exc.value is failure
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_eligibility_query_failure_rolls_back(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    before = pg_snapshot(pg_member)
    failure = RuntimeError("Injected eligibility query failure")

    def fail(user):
        raise failure

    monkeypatch.setattr(wallet_service, "eligible_earnings_summary", fail)
    with pg_app.app_context():
        with pytest.raises(RuntimeError) as exc:
            pg_request(pg_member, token=uuid4().hex)
        assert exc.value is failure
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_insufficient_earnings_releases_lock(pg_app, pg_member, pg_request, pg_snapshot):
    before = pg_snapshot(pg_member)
    with pg_app.app_context():
        with pytest.raises(ServiceError, match="exceeds available earnings"):
            pg_request(pg_member, amount=15_000, token=uuid4().hex)
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_invalid_token_releases_lock(pg_app, pg_member, pg_request, pg_snapshot):
    before = pg_snapshot(pg_member)
    with pg_app.app_context():
        with pytest.raises(ServiceError, match="Invalid withdrawal request token"):
            pg_request(pg_member, token="invalid-token")
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_conflicting_token_releases_lock(pg_app, pg_member, pg_request, pg_snapshot):
    token = uuid4().hex
    with pg_app.app_context():
        pg_request(pg_member, token=token)
    before = pg_snapshot(pg_member)
    with pg_app.app_context():
        with pytest.raises(ServiceError, match="different withdrawal details"):
            pg_request(pg_member, amount=4_000, token=token)
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_invalid_destination_releases_lock(pg_app, pg_member, pg_snapshot):
    before = pg_snapshot(pg_member)
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        with pytest.raises(ServiceError):
            wallet_service.request_withdrawal(
                user=user, amount_cents=5_000, network="bsc",
                destination_address="invalid", request_token=uuid4().hex,
            )
        _assert_clean(pg_app, pg_member, pg_snapshot, before)


def test_matching_token_route_returns_detached_and_releases_lock(
    pg_app, pg_member, pg_request, pg_snapshot, monkeypatch,
):
    token = uuid4().hex
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        user.email = f"pg-route-{uuid4().hex}@example.com"
        email = user.email
        db.session.commit()
        withdrawal_id = pg_request(pg_member, token=token)
    before = pg_snapshot(pg_member)
    client = pg_app.test_client()
    assert login(client, email).status_code == 302
    observed = []
    original = wallet_routes.request_withdrawal

    def verify_route_call(**kwargs):
        # The route must not pass unrelated pending writes into the service.
        assert not db.session.new and not db.session.dirty and not db.session.deleted
        result = original(**kwargs)
        assert inspect(result).detached
        assert not db.session().in_transaction()
        observed.append((
            result.id, result.user_id, result.kind, result.status,
            result.amount_cents, result.idempotency_key, dict(result.details),
        ))
        _assert_wallet_unlocked(pg_app, pg_member)
        return result

    monkeypatch.setattr(wallet_routes, "request_withdrawal", verify_route_call)
    response = client.post("/wallet/withdraw", data={
        "request_token": token, "amount": "50.00", "network": "bsc",
        "destination_address": "0x" + "cd" * 20, "acknowledge": "y",
    })
    assert response.status_code == 302
    assert len(observed) == 1
    assert observed[0][:5] == (withdrawal_id, pg_member[0], "withdrawal", "pending", 5_000)
    assert observed[0][5] == f"withdrawal:{pg_member[0]}:{token}"
    assert observed[0][6]["requested_net_cents"] == 4_900
    assert pg_snapshot(pg_member) == before
