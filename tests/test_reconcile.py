from __future__ import annotations

import pytest
from helpers import BASE_DN, FakeDirectory, FakeScim, ad_user, make_config, scim_user_for

from emu_scim_ad_sync.models import DirectoryGroup, ScimGroup, ScimUser
from emu_scim_ad_sync.reconcile import (
    Reconciler,
    SafetyError,
    check_safety,
    plan_groups,
    plan_users,
)


def kinds(plan):
    return sorted((c.kind, c.user_name) for c in plan.users)


def test_create_update_noop_and_suspend_out_of_scope(cfg):
    a, b, c, gone = ad_user(1), ad_user(2), ad_user(3), ad_user(4)
    b_scim = scim_user_for(b)
    b_scim.display_name = "Old Name"
    plan = plan_users(
        [a, b, c], [b_scim, scim_user_for(c), scim_user_for(gone)], cfg
    )
    assert kinds(plan) == [
        ("create", a.user_name),
        ("suspend", gone.user_name),
        ("update", b.user_name),
    ]
    update = next(ch for ch in plan.users if ch.kind == "update")
    assert update.fields == ["displayName"]
    assert [d.user_name for d in plan.deprovisions] == [gone.user_name]


def test_case_insensitive_username_and_email_do_not_churn(cfg):
    u = ad_user(1)
    s = scim_user_for(u)
    s.user_name = u.user_name.upper()
    s.email = u.email.upper()
    assert plan_users([u], [s], cfg).users == []


def test_disabled_in_ad_suspends_and_reenabled_reactivates(cfg):
    disabled = ad_user(1, enabled=False)
    back = ad_user(2)
    plan = plan_users(
        [disabled, back], [scim_user_for(disabled), scim_user_for(back, active=False)], cfg
    )
    by_kind = {c.kind: c for c in plan.users}
    assert by_kind["suspend"].reason == "disabled_in_ad"
    assert by_kind["reactivate"].fields[0] == "active"
    assert plan.deprovisions == []


def test_disabled_user_not_in_github_is_not_created_and_suspended_stays_quiet(cfg):
    new_disabled = ad_user(1, enabled=False)
    already = ad_user(2, enabled=False)
    plan = plan_users([new_disabled, already], [scim_user_for(already, active=False)], cfg)
    assert plan.users == []


def test_match_by_username_when_external_id_changes(cfg):
    u = ad_user(1)
    s = scim_user_for(u)
    s.external_id = "legacy-id"
    plan = plan_users([u], [s], cfg)
    assert [(c.kind, c.fields) for c in plan.users] == [("update", ["externalId"])]
    assert plan.warnings


def test_role_change_detected(cfg):
    u = ad_user(1, role="enterprise_owner")
    s = scim_user_for(u)
    s.roles = ["user"]
    assert plan_users([u], [s], cfg).users[0].fields == ["roles"]


def test_delete_mode_hard_deletes_out_of_scope_including_suspended():
    cfg = make_config(sync__deprovision_mode="delete")
    a, b = ad_user(1), ad_user(2)
    plan = plan_users([], [scim_user_for(a), scim_user_for(b, active=False)], cfg)
    assert sorted(c.kind for c in plan.users) == ["delete", "delete"]


def test_none_mode_and_protected_users():
    cfg = make_config(sync__deprovision_mode="none", sync__protected_user_names=["Admin@corp"])
    admin = ScimUser(id="x", user_name="admin@corp", external_id=None, active=True)
    gone = scim_user_for(ad_user(2))
    plan = plan_users([], [admin, gone], cfg)
    assert plan.users == []
    assert len(plan.warnings) == 1 and gone.user_name in plan.warnings[0]


def test_groups_create_update_and_unmanaged(cfg):
    a, b, c = ad_user(1), ad_user(2), ad_user(3, enabled=False)
    sa, sb = scim_user_for(a, "sa"), scim_user_for(b, "sb")
    new_group = DirectoryGroup("cn=new," + BASE_DN.lower(), "g-new", "New", {a.dn, b.dn, c.dn})
    existing = DirectoryGroup("cn=eng," + BASE_DN.lower(), "g-eng", "Engineering", {b.dn})
    scim_groups = [
        ScimGroup("G1", "Eng", "g-eng", {"sa"}),
        ScimGroup("G2", "Stale", "g-stale", set()),
    ]
    plan = plan_users([a, b, c], [sa, sb], cfg)
    plan_groups(plan, [new_group, existing], [a, b, c], scim_groups, [sa, sb], cfg)
    create = next(g for g in plan.groups if g.kind == "create")
    assert create.add_external_ids == sorted([a.external_id, b.external_id])
    update = next(g for g in plan.groups if g.kind == "update")
    assert update.rename_to == "Engineering"
    assert update.add_external_ids == [b.external_id]
    assert update.remove_scim_ids == ["sa"]
    assert any("Stale" in w for w in plan.warnings)

    cfg.groups.delete_unmanaged = True
    plan2 = plan_users([a, b, c], [sa, sb], cfg)
    plan_groups(plan2, [new_group, existing], [a, b, c], scim_groups, [sa, sb], cfg)
    assert [g.scim_id for g in plan2.groups if g.kind == "delete"] == ["G2"]


def test_safety_guards(cfg):
    scim = [scim_user_for(ad_user(i)) for i in range(1, 41)]
    keep = [ad_user(i) for i in range(1, 31)]
    plan = plan_users(keep, scim, cfg)  # 10 of 40 = 25%
    with pytest.raises(SafetyError, match="%"):
        check_safety(plan, len(keep), cfg)

    cfg.sync.max_deprovision_percent = 100
    cfg.sync.max_deprovisions = 5
    with pytest.raises(SafetyError, match="max_deprovisions"):
        check_safety(plan, len(keep), cfg)

    with pytest.raises(SafetyError, match="zero"):
        check_safety(plan_users([], scim[:1], cfg), 0, cfg)

    small = plan_users([ad_user(1)], [scim_user_for(ad_user(1)), scim_user_for(ad_user(2))], cfg)
    check_safety(small, 1, cfg)  # 50% but below the percent-guard population threshold


def test_reconciler_applies_in_order_and_wires_new_users_into_groups(cfg):
    a, b, gone = ad_user(1), ad_user(2), ad_user(3)
    sb = scim_user_for(b, "sb")
    group = DirectoryGroup("cn=eng," + BASE_DN.lower(), "g-eng", "Eng", {a.dn, b.dn})
    client = FakeScim([sb, scim_user_for(gone, "sgone")])
    result = Reconciler(FakeDirectory([a, b], [group]), client, cfg).run()
    assert result.ok
    assert client.calls[0] == ("create_user", a.user_name)
    assert ("set_user_active", "sgone", False) in client.calls
    assert ("create_group", "Eng") in client.calls
    add_ops = [c for c in client.calls if c[0] == "patch_group"]
    members = add_ops[0][2][0]["value"]
    assert add_ops[0][2][0]["op"] == "add"
    assert sorted(m["value"] for m in members) == sorted(["u-new-1", "sb"])


def test_reconciler_dry_run_makes_no_writes(cfg):
    client = FakeScim([])
    result = Reconciler(FakeDirectory([ad_user(1)]), client, cfg).run(dry_run=True)
    assert result.dry_run and client.calls == []
    assert "user_create=1" in result.plan.render()


def test_reconciler_records_failures_and_continues(cfg):
    a, b = ad_user(1), ad_user(2)
    client = FakeScim([])
    client.fail_on = {a.user_name}
    result = Reconciler(FakeDirectory([a, b]), client, cfg).run()
    assert not result.ok and len(result.failures) == 1
    assert ("create_user", b.user_name) in client.calls


def test_reconciler_safety_blocks_before_writes(cfg):
    cfg.sync.max_deprovisions = 0
    client = FakeScim([scim_user_for(ad_user(9))])
    with pytest.raises(SafetyError):
        Reconciler(FakeDirectory([ad_user(1)]), client, cfg).run()
    assert client.calls == []
    result = Reconciler(FakeDirectory([ad_user(1)]), client, cfg).run(allow_mass_deprovision=True)
    assert result.ok
