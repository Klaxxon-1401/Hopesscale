"""Verify withdrawal transaction cleanup and actual PostgreSQL lock release."""

from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import User, Wallet, WithdrawalAddress
from app.services.email_otp import OTPError, issue_challenge, verify_challenge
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


def test_missing_destination_releases_lock(pg_app, pg_member, pg_snapshot):
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        # pg_member creates the standard verified destination; remove that
        # synthetic fixture record so this test exercises the missing-address
        # rejection path it is intended to cover.
        address = db.session.scalar(select(WithdrawalAddress).where(
            WithdrawalAddress.user_id == user.id,
            WithdrawalAddress.tenant_id == user.tenant_id,
        ))
        assert address is not None
        db.session.delete(address)
        db.session.commit()
    before = pg_snapshot(pg_member)
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        with pytest.raises(ServiceError):
            wallet_service.request_withdrawal(
                user=user, amount_cents=5_000, request_token=uuid4().hex,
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
        # The route intentionally carries the one-use OTP consumption in the
        # same transaction as the reservation; no unrelated writes may enter.
        from app.models import EmailOTPChallenge
        assert not db.session.new and not db.session.deleted
        assert all(isinstance(item, EmailOTPChallenge) for item in db.session.dirty)
        assert len(db.session.dirty) == 1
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
        "request_token": token, "amount": "50.00", "acknowledge": "y",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/wallet/withdraw/verify")
    otp = pg_app.extensions["email_otp_test_outbox"][email]
    response = client.post("/wallet/withdraw/verify", data={"code": otp})
    assert response.status_code == 302
    assert len(observed) == 1
    assert observed[0][:5] == (withdrawal_id, pg_member[0], "withdrawal", "pending", 5_000)
    assert observed[0][5] == f"withdrawal:{pg_member[0]}:{token}"
    assert observed[0][6]["requested_net_cents"] == 4_900
    assert pg_snapshot(pg_member) == before


def test_concurrent_withdrawal_otp_confirmation_reserves_once(pg_app, pg_member, pg_snapshot):
    token = uuid4().hex
    context = None
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        intent = wallet_service.preview_withdrawal_intent(
            user=user, amount_cents=5_000, bucket="scheduled", request_token=token,
        )
        context = intent["context"]
        challenge = issue_challenge(user, "withdrawal", context=context,
                                    context_kind="withdrawal_request")
        challenge_id = challenge.id
        code = pg_app.extensions["email_otp_test_outbox"][user.email]
        engine = db.engine
    before = pg_snapshot(pg_member)
    gate = Barrier(2, timeout=8)

    def confirm():
        with pg_app.app_context():
            gate.wait()
            try:
                user = db.session.get(User, pg_member[0])
                verify_challenge(challenge_id, "withdrawal", code, context=context,
                                 context_kind="withdrawal_request", commit=False)
                request = wallet_service.request_withdrawal(
                    user=user, amount_cents=5_000, bucket="scheduled", request_token=token,
                    authorization_challenge_id=challenge_id, expected_intent_context=context,
                )
                return "ok", request.id
            except OTPError:
                db.session.rollback()
                return "rejected", None
            finally:
                db.session.remove()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=20) for future in [pool.submit(confirm), pool.submit(confirm)]]
    assert sorted(status for status, _ in results) == ["ok", "rejected"]
    after = pg_snapshot(pg_member)
    withdrawals = [tx for tx in after["transactions"] if tx["kind"] == "withdrawal"]
    assert len(withdrawals) == 1
    assert (after["available"], after["reserved"]) == (5_000, 5_000)
    assert len([tx for tx in after["transactions"] if tx["kind"] == "withdrawal" and tx["idempotency_key"] == f"withdrawal:{pg_member[0]}:{token}"]) == 1


def test_withdrawal_otp_revalidates_balance_before_reservation(pg_app, pg_member, pg_request, pg_snapshot):
    token = uuid4().hex
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        intent = wallet_service.preview_withdrawal_intent(
            user=user, amount_cents=5_000, bucket="scheduled", request_token=token,
        )
        challenge = issue_challenge(user, "withdrawal", context=intent["context"],
                                    context_kind="withdrawal_request")
        challenge_id = challenge.id
        code = pg_app.extensions["email_otp_test_outbox"][user.email]
    with pg_app.app_context():
        pg_request(pg_member, amount=7_000, token=uuid4().hex)
    with pg_app.app_context():
        user = db.session.get(User, pg_member[0])
        verify_challenge(challenge_id, "withdrawal", code, context=intent["context"],
                         context_kind="withdrawal_request", commit=False)
        with pytest.raises(ServiceError, match="exceeds available earnings"):
            wallet_service.request_withdrawal(
                user=user, amount_cents=5_000, bucket="scheduled", request_token=token,
                authorization_challenge_id=challenge_id,
                expected_intent_context=intent["context"],
            )
        assert not db.session().in_transaction()
    after = pg_snapshot(pg_member)
    assert (after["available"], after["reserved"]) == (3_000, 7_000)
    assert len([tx for tx in after["transactions"] if tx["kind"] == "withdrawal"]) == 1
