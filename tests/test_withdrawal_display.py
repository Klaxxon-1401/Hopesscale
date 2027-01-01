"""Cross-page withdrawal estimates use the same limits as withdrawal preview."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.extensions import db
from app.services.errors import ServiceError
from app.services.ledger import credit, debit, reserve_pending_withdrawal
from app.services.wallet import preview_withdrawal_intent
from tests.conftest import fund_wallet, login, make_user


def set_clock(monkeypatch, now):
    for module in ("wallet", "investment_returns", "investments"):
        monkeypatch.setattr(f"app.services.{module}.utcnow", lambda: now)
    monkeypatch.setattr("app.services.wallet.utc_today", lambda: now.date())
    monkeypatch.setattr("app.routes.wallet.utc_today", lambda: now.date())


def check_pages(client, user, amounts, *, note="", spot=False, scheduled=False):
    assert login(client, user.email).status_code == 302
    for path in ("/dashboard", "/portfolio", "/wallet"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        for label, value in amounts.items():
            assert f"<span>{label}</span><strong>${value}</strong>" in body, (path, label)
        assert note in body
        if path == "/wallet":
            assert f'Requestable now ${amounts["Withdrawal eligible now (gross)"]} across' in body
            for title, enabled in (("Request spot bonus withdrawal", spot),
                                   ("Request returns and commissions", scheduled)):
                before, match, _ = body.partition(">" + title + "</button>")
                assert match
                button = before.rsplit("<button", 1)[1]
                assert ("disabled" not in button) == enabled


@pytest.mark.parametrize("day,level_cents,hold,expected,note", [
    (10, 825, "", "15.50", ""),
    (25, 775, "", "15.00", ""),
    (11, 825, "", "0.00", "Scheduled requests are closed"),
    (10, 774, "", "0.00", "below the $15.00 minimum"),
    (10, 825, "address", "0.00", "An active approved withdrawal address is required"),
    (10, 825, "review", "0.00", "Both withdrawal types are blocked"),
    (25, 2325, "pending", "15.50", ""),
    (25, 825, "cash", "0.00", "below the $15.00 minimum"),
])
def test_combined_scheduled_display(app, client, monkeypatch, day, level_cents, hold, expected, note):
    set_clock(monkeypatch, datetime(2027, 1, day, 12, tzinfo=timezone.utc))
    user = make_user(email="combined@example.com", with_withdrawal_address=hold != "address")
    credit(wallet=user.wallet, amount_cents=725, kind="return", description="Settled",
           details={"credit_type": "daily_deposit_growth"})
    credit(wallet=user.wallet, amount_cents=level_cents, kind="referral",
           description="Level five", details={"level": 5})
    if hold == "pending":
        reserve_pending_withdrawal(wallet=user.wallet, amount_cents=1500,
                                   description="Reserved", details={"withdrawal_bucket": "scheduled"})
    elif hold == "review":
        debit(wallet=user.wallet, amount_cents=1, kind="withdrawal", description="Unknown bucket")
    elif hold == "cash":
        debit(wallet=user.wallet, amount_cents=100, kind="investment", description="Cash allocation")
    db.session.commit()

    # Each component alone is below the minimum in the ordinary open case.
    # Rounding each separately would cost $0.32 instead of $0.31.
    allowed = expected != "0.00"
    gross = 1500 if expected == "15.00" else 1550
    intent = dict(user=user, amount_cents=gross, bucket="scheduled", request_token=str(uuid4()))
    if allowed:
        assert preview_withdrawal_intent(**intent)["fee_cents"] == (30 if gross == 1500 else 31)
    else:
        with pytest.raises(ServiceError):
            preview_withdrawal_intent(**intent)
    check_pages(client, user, {
        "Settled returns credited": "7.25",
        "Level 1–5 income credited": f"{level_cents // 100}.{level_cents % 100:02d}",
        "Combined scheduled requestable now": expected,
        "Withdrawal eligible now (gross)": expected,
        "Maximum net payout today": {"15.50": "15.19", "15.00": "14.70", "0.00": "0.00"}[expected],
    }, note=note, scheduled=allowed)


@pytest.mark.parametrize("address,hours,spot,net", [
    (False, 24, "0.00", "0.00"),
    (True, 23, "0.00", "0.00"),
    (True, 24, "50.00", "49.00"),
])
def test_spot_separate_outside_window(app, client, monkeypatch, address, hours, spot, net):
    start = datetime(2027, 1, 11, 0, tzinfo=timezone.utc)
    set_clock(monkeypatch, start)
    user = make_user(email="spot@example.com", with_withdrawal_address=address)
    fund_wallet(user, 100_000)
    credit(wallet=user.wallet, amount_cents=2550, kind="referral",
           description="Level one", details={"level": 1})
    db.session.commit()
    set_clock(monkeypatch, start + timedelta(hours=hours))
    check_pages(client, user, {
        "Vested spot balance": "50.00" if hours == 24 else "0.00",
        "Spot requestable now": spot,
        "Scheduled returns and commissions balance": "25.50",
        "Combined scheduled requestable now": "0.00",
        "Withdrawal eligible now (gross)": spot,
        "Maximum net payout today": net,
    }, note="Scheduled requests are closed", spot=spot != "0.00")


def test_both_buckets_with_spot_reservation(app, client, monkeypatch):
    start = datetime(2027, 1, 9, 12, tzinfo=timezone.utc)
    set_clock(monkeypatch, start)
    user = make_user(email="both@example.com")
    fund_wallet(user, 100_000)
    credit(wallet=user.wallet, amount_cents=1100, kind="referral",
           description="Level three", details={"level": 3})
    db.session.commit()
    set_clock(monkeypatch, start + timedelta(days=1))
    # The first $4 daily return settles on the 10th and brings the pool to $15.
    from app.services.investments import credit_due_returns
    credit_due_returns(user_id=user.id)
    reserve_pending_withdrawal(wallet=user.wallet, amount_cents=1000,
                               description="Spot hold", details={"withdrawal_bucket": "spot"})
    db.session.commit()
    check_pages(client, user, {
        "Settled returns credited": "4.00",
        "Level 1–5 income credited": "11.00",
        "Spot requestable now": "40.00",
        "Combined scheduled requestable now": "15.00",
        "Withdrawal eligible now (gross)": "55.00",
        "Maximum net payout today": "53.90",
    }, spot=True, scheduled=True)
