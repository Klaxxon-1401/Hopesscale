"""Authorization and bounded pagination for financial pages."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import InvestmentReturnAccrual, ReferralLevelSet, WithdrawalAddress
from app.services.ledger import credit
from tests.conftest import fund_wallet, login, make_user
from tests.test_referral_cross_workspace import _global_admin, _preview_and_map


def history(account):
    return f"/portfolio/accounts/{account}/accruals"


def initial(user):
    return db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == user.id, ReferralLevelSet.is_initial.is_(True)))


def html(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return response.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/dashboard", "/portfolio", history(uuid4()), "/wallet",
                                  "/referrals", "/admin/finance"])
def test_login_precedes_financial_access(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert urlsplit(response.location).path == "/login"


def test_finance_requires_authenticated_admin(app, client):
    member = make_user(email="ordinary@example.com")
    login(client, member.email)
    assert client.get("/admin/finance").status_code == 403
    admin = make_user(email="finance-admin@example.com")
    admin.role = "admin"
    member.mobile_number = "+15558884444"
    deposit = fund_wallet(member, 100_000)
    address = db.session.scalar(select(WithdrawalAddress.address).where(
        WithdrawalAddress.user_id == member.id))
    db.session.commit()
    staff = app.test_client()
    assert login(staff, admin.email).status_code == 302
    with staff.session_transaction() as session:
        assert session["user_id"] == str(admin.id) and session["otp_verified"]
    body = html(staff, "/admin/finance")
    assert "Settled investment returns" in body
    for value in (member.email, member.mobile_number, address, str(deposit.id), deposit.reference):
        assert value not in body


@pytest.mark.parametrize("key,value", [("otp_verified", False), ("tenant_id", str(uuid4())),
                                       ("authenticated_at", 0)])
def test_invalid_session_cannot_read_history_or_withdraw(app, client, key, value):
    user = make_user(email="session@example.com")
    account = fund_wallet(user, 100_000).investment_id
    for path, method in [(history(account), client.get), ("/wallet/withdraw", client.post)]:
        login(client, user.email)
        with client.session_transaction() as session:
            session[key] = value
        response = method(path)
        assert response.status_code == 302 and urlsplit(response.location).path == "/login"


def test_financial_histories_bound_offsets_and_isolate_members(app, client):
    peer = make_user(email="private-peer@example.com")
    member = make_user(email="viewer@example.com", referrer=peer)
    outsider = make_user(email="private-outside@example.com")
    assert peer.tenant_id == member.tenant_id != outsider.tenant_id
    account = fund_wallet(member, 100_000).investment_id
    own_set = initial(member)
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    for i in range(21):
        db.session.add(InvestmentReturnAccrual(
            investment_id=account, tenant_id=member.tenant_id, period_index=i + 1,
            period_started_at=start + timedelta(days=i),
            period_ended_at=start + timedelta(days=i + 1), amount_cents=101,
            calculation_version="base-calendar-v1"))
        tx = credit(wallet=member.wallet, kind="referral", amount_cents=201+i,
                    description="Authorized commission", details={"level": 1})
        tx.created_at = start + timedelta(days=i)
    db.session.commit()
    private = []
    foreign = []
    for i, owner in enumerate((peer, outsider)):
        deposit = fund_wallet(owner, 100_000)
        owner.mobile_number = f"+1555888777{i}"
        secret = credit(wallet=owner.wallet, kind="referral", amount_cents=87654+i,
                        description="Private commission", details={"level": 1})
        db.session.commit()
        address = db.session.scalar(select(WithdrawalAddress.address).where(
            WithdrawalAddress.user_id == owner.id))
        private.extend([owner.email, owner.mobile_number, address, str(secret.id), secret.id.hex,
                        str(deposit.id), secret.reference, f"${secret.amount_cents/100:,.2f}",
                        f"${owner.wallet.available_balance_cents/100:,.2f}"])
        foreign.append((deposit.investment_id, initial(owner).id))
    login(client, member.email)
    for investment_id, set_id in foreign:
        for value in ("1", "2", "9"*100):
            assert client.get(f"{history(investment_id)}?page={value}").status_code == 404
            assert client.get(f"/referrals?set_id={set_id}&history_page={value}").status_code == 404
    assert client.get("/referrals?set_id=bad&history_page=2").status_code == 404
    for path in ("/dashboard", "/portfolio", "/wallet", history(account), "/referrals"):
        body = html(client, path)
        assert all(item not in body for item in private), path
    for prefix in (history(account)+"?page=", f"/referrals?set_id={own_set.id}&history_page="):
        for value in ("1", "0", "-1", "", "bad", "1_2", "3", "2147483647", "9"*5000, "2"):
            body = html(client, prefix+value)
            assert all(item not in body for item in private)
            second = value == "2"
            assert ("Page 2 of 2" if second else "Page 1 of 2") in body
            if prefix.startswith("/referrals"):
                section = body.split('id="commission-history-title"')[1].split("</section>")[0]
                assert ("$2.01" in section) == second
                assert ("$2.21" in section) != second
                assert str(own_set.id) in section
            else:
                section = body
                assert ("$21.21" in section) != second
                assert "$1.01" in section
            rows = section.split("<tbody>")[1].split("</tbody>")[0]
            assert rows.count("<tr>") == (1 if second else 20)


def test_cross_workspace_source_visible_only_to_beneficiary(app, client):
    admin = _global_admin()
    owner = make_user(email="beneficiary@example.com")
    source = make_user(email="source-private@example.com")
    assert source.tenant_id != owner.tenant_id
    _preview_and_map(admin, source, initial(owner))
    deposit = fund_wallet(source, 100_000)
    login(client, owner.email)
    body = html(client, "/referrals")
    section = body.split('id="commission-history-title"')[1].split("</section>")[0]
    assert "$1,000.00" in section and "$30.00" in section
    assert source.email not in body and str(deposit.id) not in body
    outsider = make_user(email="unrelated@example.com")
    other = app.test_client()
    login(other, outsider.email)
    assert "$1,000.00" not in html(other, "/referrals")
