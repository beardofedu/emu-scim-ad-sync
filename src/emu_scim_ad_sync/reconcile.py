"""Compute and apply the difference between Active Directory and GitHub's SCIM state."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

from .config import Config
from .models import GROUP_SCHEMA, DirectoryGroup, DirectoryUser, ScimGroup, ScimUser
from .scim_client import ScimClient, ScimError

log = logging.getLogger(__name__)

MEMBER_BATCH = 100
PERCENT_GUARD_MIN_USERS = 20


class SafetyError(RuntimeError):
    """Raised when a plan would deprovision more users than the configured guard allows."""


@dataclass
class UserChange:
    kind: str  # create | update | reactivate | suspend | delete
    user_name: str
    external_id: Optional[str]
    scim_id: Optional[str] = None
    reason: str = ""
    fields: List[str] = field(default_factory=list)
    desired: Optional[DirectoryUser] = None


@dataclass
class GroupChange:
    kind: str  # create | update | delete
    display_name: str
    external_id: Optional[str]
    scim_id: Optional[str] = None
    rename_to: Optional[str] = None
    add_external_ids: List[str] = field(default_factory=list)
    remove_scim_ids: List[str] = field(default_factory=list)
    add_user_names: List[str] = field(default_factory=list)
    remove_user_names: List[str] = field(default_factory=list)


@dataclass
class Plan:
    users: List[UserChange] = field(default_factory=list)
    groups: List[GroupChange] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    active_scim_users: int = 0

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for c in self.users:
            out[f"user_{c.kind}"] = out.get(f"user_{c.kind}", 0) + 1
        for g in self.groups:
            out[f"group_{g.kind}"] = out.get(f"group_{g.kind}", 0) + 1
        return out

    @property
    def deprovisions(self) -> List[UserChange]:
        return [
            c
            for c in self.users
            if c.kind in ("suspend", "delete") and c.reason == "out_of_scope"
        ]

    def is_empty(self) -> bool:
        return not self.users and not self.groups

    def to_dict(self) -> Dict[str, Any]:
        users = []
        for c in self.users:
            d = asdict(c)
            d.pop("desired", None)
            users.append(d)
        return {
            "counts": self.counts(),
            "users": users,
            "groups": [asdict(g) for g in self.groups],
            "warnings": self.warnings,
        }

    def render(self) -> str:
        lines = []
        for c in self.users:
            detail = f" ({', '.join(c.fields)})" if c.fields else ""
            reason = f" [{c.reason}]" if c.reason else ""
            lines.append(f"  user  {c.kind:<10} {c.user_name}{detail}{reason}")
        for g in self.groups:
            parts = []
            if g.rename_to:
                parts.append(f"rename -> {g.rename_to}")
            if g.add_user_names:
                parts.append(f"+{len(g.add_user_names)} members")
            if g.remove_user_names:
                parts.append(f"-{len(g.remove_user_names)} members")
            detail = f" ({', '.join(parts)})" if parts else ""
            lines.append(f"  group {g.kind:<10} {g.display_name}{detail}")
        for w in self.warnings:
            lines.append(f"  warning: {w}")
        counts = ", ".join(f"{k}={v}" for k, v in sorted(self.counts().items())) or "no changes"
        return "Plan: " + counts + ("\n" + "\n".join(lines) if lines else "")


def _ci(value: Optional[str]) -> str:
    return (value or "").casefold()


def diff_user(current: ScimUser, desired: DirectoryUser) -> List[str]:
    changed = []
    if _ci(current.user_name) != _ci(desired.user_name):
        changed.append("userName")
    if (current.external_id or "") != desired.external_id:
        changed.append("externalId")
    if current.given_name != desired.given_name:
        changed.append("name.givenName")
    if current.family_name != desired.family_name:
        changed.append("name.familyName")
    if current.display_name != desired.display_name:
        changed.append("displayName")
    if _ci(current.email) != _ci(desired.email):
        changed.append("emails")
    if set(current.roles or ["user"]) != {desired.role}:
        changed.append("roles")
    return changed


def plan_users(
    ad_users: Iterable[DirectoryUser], scim_users: Iterable[ScimUser], cfg: Config
) -> Plan:
    plan = Plan()
    scim_list = list(scim_users)
    plan.active_scim_users = sum(1 for u in scim_list if u.active)
    by_ext = {u.external_id: u for u in scim_list if u.external_id}
    by_name = {_ci(u.user_name): u for u in scim_list}
    protected = {_ci(n) for n in cfg.sync.protected_user_names}
    mode = cfg.sync.deprovision_mode
    matched: Set[str] = set()

    for user in ad_users:
        if _ci(user.user_name) in protected:
            continue
        current = by_ext.get(user.external_id) or by_name.get(_ci(user.user_name))
        if current is None:
            if user.enabled:
                plan.users.append(
                    UserChange("create", user.user_name, user.external_id, desired=user)
                )
            continue
        matched.add(current.id)
        if current.external_id and current.external_id != user.external_id:
            plan.warnings.append(
                f"{user.user_name}: matched by userName but externalId differs "
                f"({current.external_id} -> {user.external_id})"
            )
        if user.enabled and not current.active:
            plan.users.append(
                UserChange(
                    "reactivate",
                    user.user_name,
                    user.external_id,
                    current.id,
                    reason="enabled_in_ad",
                    fields=["active"] + diff_user(current, user),
                    desired=user,
                )
            )
        elif not user.enabled and current.active:
            if mode != "none":
                plan.users.append(
                    UserChange(
                        "suspend",
                        user.user_name,
                        user.external_id,
                        current.id,
                        reason="disabled_in_ad",
                    )
                )
        elif current.active:
            changed = diff_user(current, user)
            if changed:
                plan.users.append(
                    UserChange(
                        "update",
                        user.user_name,
                        user.external_id,
                        current.id,
                        fields=changed,
                        desired=user,
                    )
                )

    for current in scim_list:
        if current.id in matched or _ci(current.user_name) in protected:
            continue
        if mode == "none":
            if current.active:
                plan.warnings.append(
                    f"{current.user_name}: not in AD scope (deprovision_mode=none)"
                )
            continue
        if mode == "delete":
            plan.users.append(
                UserChange(
                    "delete", current.user_name, current.external_id, current.id, "out_of_scope"
                )
            )
        elif current.active:
            plan.users.append(
                UserChange(
                    "suspend", current.user_name, current.external_id, current.id, "out_of_scope"
                )
            )
    return plan


def plan_groups(
    plan: Plan,
    ad_groups: Iterable[DirectoryGroup],
    ad_users: Iterable[DirectoryUser],
    scim_groups: Iterable[ScimGroup],
    scim_users: Iterable[ScimUser],
    cfg: Config,
) -> None:
    users = list(ad_users)
    dn_to_ext = {u.dn: u.external_id for u in users if u.enabled}
    ext_to_name = {u.external_id: u.user_name for u in users}
    scim_list = list(scim_users)
    id_to_ext = {u.id: u.external_id for u in scim_list if u.external_id}
    id_to_name = {u.id: u.user_name for u in scim_list}
    groups_by_ext = {g.external_id: g for g in scim_groups if g.external_id}
    all_scim_groups = list(groups_by_ext.values())
    seen: Set[str] = set()

    for group in ad_groups:
        seen.add(group.external_id)
        desired = sorted({dn_to_ext[dn] for dn in group.member_dns if dn in dn_to_ext})
        current = groups_by_ext.get(group.external_id)
        if current is None:
            plan.groups.append(
                GroupChange(
                    "create",
                    group.display_name,
                    group.external_id,
                    add_external_ids=desired,
                    add_user_names=[ext_to_name.get(e, e) for e in desired],
                )
            )
            continue
        current_ext = {id_to_ext.get(mid) for mid in current.member_ids}
        to_add = [e for e in desired if e not in current_ext]
        desired_set = set(desired)
        to_remove = sorted(m for m in current.member_ids if id_to_ext.get(m) not in desired_set)
        rename = group.display_name if current.display_name != group.display_name else None
        if to_add or to_remove or rename:
            plan.groups.append(
                GroupChange(
                    "update",
                    current.display_name,
                    group.external_id,
                    current.id,
                    rename_to=rename,
                    add_external_ids=to_add,
                    remove_scim_ids=to_remove,
                    add_user_names=[ext_to_name.get(e, e) for e in to_add],
                    remove_user_names=[id_to_name.get(m, m) for m in to_remove],
                )
            )

    for current in all_scim_groups:
        if current.external_id in seen:
            continue
        if cfg.groups.delete_unmanaged:
            plan.groups.append(
                GroupChange("delete", current.display_name, current.external_id, current.id)
            )
        else:
            plan.warnings.append(
                f"SCIM group {current.display_name!r} is not in AD scope (delete_unmanaged=false)"
            )


def check_safety(plan: Plan, ad_user_count: int, cfg: Config) -> None:
    count = len(plan.deprovisions)
    if ad_user_count == 0 and plan.active_scim_users > 0:
        raise SafetyError(
            "AD returned zero in-scope users but GitHub has active SCIM users; refusing to "
            "deprovision everyone. Check ldap.user_filter / base_dn."
        )
    if count > cfg.sync.max_deprovisions:
        raise SafetyError(
            f"plan would deprovision {count} users (> sync.max_deprovisions="
            f"{cfg.sync.max_deprovisions}); rerun with --allow-mass-deprovision if intended"
        )
    active = plan.active_scim_users
    if active >= PERCENT_GUARD_MIN_USERS and count:
        pct = 100.0 * count / active
        if pct > cfg.sync.max_deprovision_percent:
            raise SafetyError(
                f"plan would deprovision {pct:.1f}% of active users (> "
                f"sync.max_deprovision_percent={cfg.sync.max_deprovision_percent}); rerun with "
                "--allow-mass-deprovision if intended"
            )


@dataclass
class SyncResult:
    plan: Plan
    applied: int = 0
    failures: List[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.failures


class Reconciler:
    def __init__(self, directory: Any, client: ScimClient, cfg: Config) -> None:
        self.directory = directory
        self.client = client
        self.cfg = cfg

    def build_plan(self) -> tuple:
        ad_users = self.directory.fetch_users()
        ad_groups = self.directory.fetch_groups() if self.cfg.groups.enabled else []
        scim_users = self.client.list_users()
        scim_groups = self.client.list_groups() if self.cfg.groups.enabled else []
        log.info(
            "loaded state",
            extra={
                "ad_users": len(ad_users),
                "ad_groups": len(ad_groups),
                "scim_users": len(scim_users),
                "scim_groups": len(scim_groups),
            },
        )
        plan = plan_users(ad_users, scim_users, self.cfg)
        if self.cfg.groups.enabled:
            plan_groups(plan, ad_groups, ad_users, scim_groups, scim_users, self.cfg)
        return plan, ad_users, scim_users

    def run(self, dry_run: bool = False, allow_mass_deprovision: bool = False) -> SyncResult:
        plan, ad_users, scim_users = self.build_plan()
        for w in plan.warnings:
            log.warning(w)
        if not allow_mass_deprovision:
            check_safety(plan, len(ad_users), self.cfg)
        result = SyncResult(plan=plan, dry_run=dry_run)
        if dry_run or plan.is_empty():
            log.info("sync plan computed", extra={"dry_run": dry_run, **plan.counts()})
            return result

        ext_to_id = {u.external_id: u.id for u in scim_users if u.external_id}
        ext_to_name = {u.external_id: u.user_name for u in ad_users}
        order = {"create": 0, "reactivate": 1, "update": 2, "suspend": 3, "delete": 4}
        for change in sorted(plan.users, key=lambda c: order[c.kind]):
            self._apply_user(change, ext_to_id, result)
        for gchange in plan.groups:
            self._apply_group(gchange, ext_to_id, ext_to_name, result)
        log.info(
            "sync complete",
            extra={"applied": result.applied, "failures": len(result.failures), **plan.counts()},
        )
        return result

    def _apply_user(self, c: UserChange, ext_to_id: Dict[str, str], result: SyncResult) -> None:
        try:
            if c.kind == "create":
                assert c.desired is not None
                created = self.client.create_user(c.desired.to_scim(active=True))
                if c.external_id:
                    ext_to_id[c.external_id] = created.id
            elif c.kind in ("update", "reactivate"):
                assert c.desired is not None and c.scim_id
                self.client.replace_user(
                    c.scim_id, c.desired.to_scim(active=True), reactivating=c.kind == "reactivate"
                )
                if c.external_id:
                    ext_to_id[c.external_id] = c.scim_id
            elif c.kind == "suspend":
                assert c.scim_id
                self.client.set_user_active(c.scim_id, False)
            elif c.kind == "delete":
                assert c.scim_id
                self.client.delete_user(c.scim_id)
            result.applied += 1
            log.info(
                "user change applied",
                extra={"action": c.kind, "user_name": c.user_name, "fields": c.fields},
            )
        except ScimError as exc:
            msg = f"user {c.kind} {c.user_name}: {exc}"
            result.failures.append(msg)
            log.error(
                "user change failed",
                extra={"action": c.kind, "user_name": c.user_name, "error": str(exc)},
            )

    def _apply_group(
        self,
        g: GroupChange,
        ext_to_id: Dict[str, str],
        ext_to_name: Dict[str, str],
        result: SyncResult,
    ) -> None:
        try:
            if g.kind == "delete":
                assert g.scim_id
                self.client.delete_group(g.scim_id)
            else:
                group_id = g.scim_id
                if g.kind == "create":
                    created = self.client.create_group(
                        {
                            "schemas": [GROUP_SCHEMA],
                            "externalId": g.external_id,
                            "displayName": g.display_name,
                            "members": [],
                        }
                    )
                    group_id = created.id
                assert group_id
                ops: List[Dict[str, Any]] = []
                if g.rename_to:
                    ops.append({"op": "replace", "path": "displayName", "value": g.rename_to})
                if ops:
                    self.client.patch_group(group_id, ops)
                adds = []
                for ext in g.add_external_ids:
                    scim_id = ext_to_id.get(ext)
                    if scim_id:
                        adds.append({"value": scim_id, "display": ext_to_name.get(ext, ext)})
                    else:
                        log.warning(
                            "group member has no SCIM user; skipping",
                            extra={"group": g.display_name, "external_id": ext},
                        )
                for batch in _chunks(adds, MEMBER_BATCH):
                    self.client.patch_group(
                        group_id, [{"op": "add", "path": "members", "value": batch}]
                    )
                removes = [{"value": m} for m in g.remove_scim_ids]
                for batch in _chunks(removes, MEMBER_BATCH):
                    self.client.patch_group(
                        group_id, [{"op": "remove", "path": "members", "value": batch}]
                    )
            result.applied += 1
            log.info(
                "group change applied",
                extra={
                    "action": g.kind,
                    "group": g.display_name,
                    "added": len(g.add_external_ids),
                    "removed": len(g.remove_scim_ids),
                },
            )
        except ScimError as exc:
            result.failures.append(f"group {g.kind} {g.display_name}: {exc}")
            log.error(
                "group change failed",
                extra={"action": g.kind, "group": g.display_name, "error": str(exc)},
            )


def _chunks(items: List[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]
