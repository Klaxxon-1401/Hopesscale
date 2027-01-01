"""Phase 3 set-scoped referral tree tests."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select

from app.extensions import db
from app.models import ReferralLevelSet, ReferralMembership
from app.services import referral_sets
from tests.conftest import make_user
from tests.test_referral_level_sets import admin_for, approved_set, invited
from app.utils import utcnow


def _initial(user):
    return db.session.scalar(select(ReferralLevelSet).where(
        ReferralLevelSet.owner_id == user.id, ReferralLevelSet.is_initial.is_(True)
    ))


def _authenticate(client, user):
    with client.session_transaction() as browser_session:
        browser_session["user_id"] = str(user.id)
        browser_session["tenant_id"] = str(user.tenant_id)
        browser_session["authenticated_at"] = utcnow().timestamp()
        browser_session["otp_verified"] = True


def test_set_tree_keeps_simultaneous_sets_and_descendants_separate(app):
    root = make_user(email="tree-root@example.test")
    admin = admin_for(root)
    extra = approved_set(root, admin)
    initial_child = invited(root.referral_code)
    extra_child = invited(extra.code)
    initial_grandchild = invited(initial_child.referral_code)
    extra_grandchild = invited(extra_child.referral_code)
    child_extra = approved_set(initial_child, admin)
    child_extra_member = invited(child_extra.code)

    initial_tree = referral_sets.set_tree(root, _initial(root))
    extra_tree = referral_sets.set_tree(root, extra)
    initial_ids = {node["user"].id for node in initial_tree["children"]}
    initial_child_node = next(node for node in initial_tree["children"] if node["user"].id == initial_child.id)
    initial_descendant_ids = {node["user"].id for node in initial_child_node["children"]}
    extra_ids = {node["user"].id for node in extra_tree["children"]}

    assert initial_child.id in initial_ids
    assert admin.id in initial_ids
    assert extra_child.id not in initial_ids
    assert initial_descendant_ids == {initial_grandchild.id}
    assert child_extra_member.id not in initial_descendant_ids
    assert initial_child_node["direct_referral_count"] == 1
    assert extra_child.id in extra_ids
    assert extra_grandchild.id in {node["user"].id for node in extra_tree["children"][0]["children"]}
    assert initial_tree["direct_referral_count"] == len(initial_tree["children"])


def test_set_tree_respects_five_level_cap_and_membership_activity(app):
    root = make_user(email="tree-depth-root@example.test")
    chain = [root]
    for _ in range(6):
        chain.append(invited(chain[-1].referral_code))
    tree = referral_sets.set_tree(root, _initial(root))
    current = tree
    depths = []
    while current["children"]:
        current = current["children"][0]
        depths.append(current["level"])
    assert depths == [1, 2, 3, 4, 5]
    assert chain[6].id not in {node["user"].id for node in tree["children"]}
    assert current["user"].id == chain[5].id
    assert current["children"] == []
    assert current["direct_referral_count"] == 1

    first_edge = db.session.scalar(select(ReferralMembership).where(
        ReferralMembership.user_id == chain[1].id
    ))
    first_edge.active = False
    db.session.commit()
    inactive_tree = referral_sets.set_tree(root, _initial(root))
    inactive_node = next(node for node in inactive_tree["children"] if node["user"].id == chain[1].id)
    assert not inactive_node["membership"].active
    assert inactive_node["children"] == []


def test_member_can_select_only_owned_set_and_sees_reduced_member_details(app, client):
    owner = make_user(email="tree-private-owner@example.test", full_name="Private Owner")
    admin = admin_for(owner)
    extra = approved_set(owner, admin)
    child = invited(extra.code)
    other = make_user(email="tree-other-owner@example.test", workspace_name="Other tree tenant")
    other_set = _initial(other)

    _authenticate(client, owner)
    page = client.get(f"/referrals?set_id={extra.id}")
    assert page.status_code == 200, page.headers.get("Location")
    assert b"Private Owner" in page.data
    assert child.referral_code.encode() in page.data
    assert child.email.encode() not in page.data
    assert b"Registered" in page.data and b"Referral membership" in page.data
    assert b"<details" in page.data and b"<summary" in page.data
    assert client.get(f"/referrals?set_id={other_set.id}").status_code == 404
    assert client.get(f"/referrals?set_id={uuid4()}").status_code == 404


def test_admin_tree_is_global_and_shows_full_member_details(app):
    owner = make_user(email="tree-admin-owner@example.test")
    admin = admin_for(owner)
    child = invited(owner.referral_code)
    other_owner = make_user(email="tree-other-owner-admin@example.test", workspace_name="Other admin tree tenant")
    other_set = _initial(other_owner)

    client = app.test_client()
    _authenticate(client, admin)
    page = client.get(f"/admin/referral-sets?set_id={_initial(owner).id}")
    assert page.status_code == 200
    assert child.email.encode() in page.data
    assert child.full_name.encode() in page.data
    assert child.referral_code.encode() in page.data
    assert b"<details" in page.data and b"<summary" in page.data
    assert b"Referral-set" in page.data or b"Referral sets" in page.data
    assert b"Parent corrections" in page.data
    assert b"Pending deposit attribution" in page.data
    other_page = client.get(f"/admin/referral-sets?set_id={other_set.id}")
    assert other_page.status_code == 200
    assert other_owner.full_name.encode() in other_page.data


def test_non_admin_cannot_open_administrator_referral_tree(app, client):
    member = make_user(email="tree-not-admin@example.test")
    _authenticate(client, member)
    assert client.get("/admin/referral-sets").status_code in {302, 403}


def test_pending_set_tree_is_empty_without_exposing_other_sets(app):
    owner = make_user(email="tree-pending-owner@example.test")
    pending = referral_sets.request_set(owner)
    db.session.commit()
    tree = referral_sets.set_tree(owner, pending)
    assert tree["user"].id == owner.id
    assert tree["children"] == []


def test_parent_correction_moves_node_in_future_tree_view(app):
    root = make_user(email="tree-correction-root@example.test")
    admin = admin_for(root)
    parent = invited(root.referral_code)
    child = invited(root.referral_code)
    referral_sets.correct_parent(admin, child.id, _initial(parent).id, reason="Tree parent correction test")
    db.session.commit()

    tree = referral_sets.set_tree(root, _initial(root))
    parent_node = next(node for node in tree["children"] if node["user"].id == parent.id)
    assert child.id not in {node["user"].id for node in tree["children"]}
    assert child.id in {node["user"].id for node in parent_node["children"]}


def test_tree_cycle_guard_and_direct_count_for_wide_branch(app):
    root = make_user(email="tree-cycle-root@example.test")
    children = [invited(root.referral_code) for _ in range(12)]
    chain_root = make_user(email="tree-cycle-chain-root@example.test")
    first = invited(chain_root.referral_code)
    second = invited(first.referral_code)
    # A member can own a set while occupying one membership position. This
    # synthetic historical cycle must not make the display traversal recurse.
    db.session.add(ReferralMembership(
        tenant_id=chain_root.tenant_id,
        user_id=chain_root.id,
        member_tenant_id=chain_root.tenant_id,
        level_set_id=_initial(second).id,
        code_used=second.referral_code,
        active=True,
    ))
    db.session.commit()

    wide = referral_sets.set_tree(root, _initial(root))
    cycle = referral_sets.set_tree(chain_root, _initial(chain_root))
    assert {node["user"].id for node in wide["children"]} == {member.id for member in children}
    assert wide["direct_referral_count"] == 12
    assert len(cycle["children"]) == 1
    assert len(cycle["children"][0]["children"]) == 1
    assert all(node["user"].id != chain_root.id for node in cycle["children"][0]["children"])
