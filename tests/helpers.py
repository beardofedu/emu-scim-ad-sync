from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from emu_scim_ad_sync.config import Config, GroupsConfig, LdapConfig
from emu_scim_ad_sync.models import DirectoryGroup, DirectoryUser, ScimGroup, ScimUser

BASE_DN = "DC=corp,DC=example,DC=com"


def guid_bytes(n: int) -> bytes:
    return uuid.UUID(int=n).bytes_le


def guid_str(n: int) -> str:
    return str(uuid.UUID(int=n))


def make_config(**overrides: Any) -> Config:
    cfg = Config()
    cfg.ldap = LdapConfig(url="ldaps://dc.example.com", base_dn=BASE_DN, bind_dn="")
    cfg.github.enterprise = "acme"
    cfg.groups = GroupsConfig(enabled=True)
    cfg.github.min_write_interval_seconds = 0
    for key, value in overrides.items():
        section, name = key.split("__")
        setattr(getattr(cfg, section), name, value)
    return cfg


def ad_user(
    n: int, name: Optional[str] = None, enabled: bool = True, role: str = "user"
) -> DirectoryUser:
    name = name or f"user{n}@corp.example.com"
    return DirectoryUser(
        dn=f"cn=user{n},ou=people,{BASE_DN}".lower(),
        user_name=name,
        external_id=guid_str(n),
        given_name=f"Given{n}",
        family_name=f"Family{n}",
        display_name=f"Given{n} Family{n}",
        email=f"user{n}@example.com",
        enabled=enabled,
        role=role,
    )


def scim_user_for(u: DirectoryUser, scim_id: Optional[str] = None, active: bool = True) -> ScimUser:
    return ScimUser(
        id=scim_id or f"scim-{u.external_id[-4:]}",
        user_name=u.user_name,
        external_id=u.external_id,
        active=active,
        given_name=u.given_name,
        family_name=u.family_name,
        display_name=u.display_name,
        email=u.email,
        roles=[u.role],
    )


class FakeDirectory:
    def __init__(self, users: List[DirectoryUser], groups: Optional[List[DirectoryGroup]] = None):
        self.users = users
        self.groups = groups or []
        self.closed = False

    def connect(self) -> None:
        pass

    def fetch_users(self) -> List[DirectoryUser]:
        return list(self.users)

    def fetch_groups(self) -> List[DirectoryGroup]:
        return list(self.groups)

    def close(self) -> None:
        self.closed = True


class FakeScim:
    """In-memory stand-in for ScimClient that records calls."""

    def __init__(
        self, users: Optional[List[ScimUser]] = None, groups: Optional[List[ScimGroup]] = None
    ):
        self.users = {u.id: u for u in users or []}
        self.groups = {g.id: g for g in groups or []}
        self.calls: List[tuple] = []
        self._n = 0
        self.fail_on: set = set()

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-new-{self._n}"

    def list_users(self) -> List[ScimUser]:
        return list(self.users.values())

    def list_groups(self) -> List[ScimGroup]:
        return list(self.groups.values())

    def create_user(self, payload: Dict[str, Any]) -> ScimUser:
        from emu_scim_ad_sync.scim_client import ScimError

        if payload["userName"] in self.fail_on:
            raise ScimError("boom", 400)
        u = ScimUser.from_resource({"id": self._id("u"), **payload})
        self.users[u.id] = u
        self.calls.append(("create_user", payload["userName"]))
        return u

    def replace_user(
        self, user_id: str, payload: Dict[str, Any], reactivating: bool = False
    ) -> None:
        self.calls.append(("replace_user", user_id, payload["active"], reactivating))

    def set_user_active(self, user_id: str, active: bool) -> None:
        self.calls.append(("set_user_active", user_id, active))

    def delete_user(self, user_id: str) -> None:
        self.calls.append(("delete_user", user_id))

    def create_group(self, payload: Dict[str, Any]) -> ScimGroup:
        g = ScimGroup(
            id=self._id("g"),
            display_name=payload["displayName"],
            external_id=payload["externalId"],
        )
        self.groups[g.id] = g
        self.calls.append(("create_group", payload["displayName"]))
        return g

    def patch_group(self, group_id: str, operations: List[Dict[str, Any]]) -> None:
        self.calls.append(("patch_group", group_id, operations))

    def delete_group(self, group_id: str) -> None:
        self.calls.append(("delete_group", group_id))
