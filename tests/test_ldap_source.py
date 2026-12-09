from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List

from helpers import BASE_DN, guid_bytes, guid_str, make_config

from emu_scim_ad_sync.config import RoleRule
from emu_scim_ad_sync.ldap_source import (
    LdapDirectory,
    escape_filter_value,
    format_guid,
    format_sid,
    normalize_dn,
)

OWNERS_DN = f"CN=GitHub-Owners,OU=Groups,{BASE_DN}"
ENG_DN = f"CN=Eng (Core),OU=Groups,{BASE_DN}"


def entry(dn: str, attrs: Dict[str, Any], raw: Dict[str, Any] = None) -> Dict[str, Any]:
    return {"type": "searchResEntry", "dn": dn, "attributes": attrs, "raw_attributes": raw or {}}


def person(n: int, **attrs: Any) -> Dict[str, Any]:
    base = {
        "userPrincipalName": f"user{n}@corp.example.com",
        "givenName": f"Given{n}",
        "sn": f"Family{n}",
        "displayName": f"Given{n} Family{n}",
        "mail": f"user{n}@example.com",
        "userAccountControl": 512,
    }
    base.update(attrs)
    return entry(f"CN=User {n},OU=People,{BASE_DN}", base, {"objectGUID": [guid_bytes(n)]})


class FakeConnection:
    """Mimics ``conn.extend.standard.paged_search`` and records filters."""

    def __init__(self, users: List[Dict], groups: List[Dict], memberships: Dict[str, List[int]]):
        self.users = users
        self.groups = groups
        self.memberships = memberships
        self.filters: List[str] = []
        self.extend = self
        self.standard = self

    def paged_search(
        self, search_base, search_filter, search_scope, attributes, paged_size, generator
    ):
        self.filters.append(search_filter)
        m = re.search(r"memberOf(?::[\d.]+:)?=(.*)\)\)$", search_filter)
        if m:
            group_dn = m.group(1).replace("\\28", "(").replace("\\29", ")")
            members = self.memberships.get(group_dn, [])
            wanted = {f"CN=User {n},OU=People,{BASE_DN}" for n in members}
            return iter([u for u in self.users if u["dn"] in wanted])
        if "objectClass=group" in search_filter:
            return iter(self.groups)
        return iter(self.users + [{"type": "searchResRef", "uri": ["ldap://elsewhere"]}])

    def unbind(self):
        pass


def make_dir(conn, **overrides):
    cfg = make_config(**overrides)
    return LdapDirectory(cfg.ldap, cfg.mapping, cfg.roles, cfg.groups, connection=conn), cfg


def test_helpers():
    raw = guid_bytes(42)
    assert format_guid(raw) == guid_str(42)
    assert format_guid("{" + guid_str(42) + "}") == guid_str(42)
    sid = bytes([1, 2, 0, 0, 0, 0, 0, 5]) + (21).to_bytes(4, "little") + (500).to_bytes(4, "little")
    assert format_sid(sid) == "S-1-5-21-500"
    assert escape_filter_value("a(b)*\\") == "a\\28b\\29\\2a\\5c"
    assert normalize_dn("CN=A, OU=B,DC=C") == "cn=a,ou=b,dc=c"


def test_fetch_users_maps_attributes_disabled_and_skips_invalid():
    conn = FakeConnection(
        [
            person(1),
            person(2, userAccountControl="514"),
            person(3, mail=[]),
            person(4, userPrincipalName=["user1@corp.example.com"]),  # duplicate userName
            person(5, givenName=None, sn=None, displayName=None),
        ],
        [],
        {},
    )
    directory, _ = make_dir(conn)
    users = {u.user_name: u for u in directory.fetch_users()}
    assert sorted(users) == [
        "user1@corp.example.com",
        "user2@corp.example.com",
        "user5@corp.example.com",
    ]
    u1 = users["user1@corp.example.com"]
    assert u1.external_id == str(uuid.UUID(int=1))
    assert u1.enabled and u1.role == "user"
    assert u1.dn == normalize_dn(f"CN=User 1,OU=People,{BASE_DN}")
    assert not users["user2@corp.example.com"].enabled
    u5 = users["user5@corp.example.com"]
    assert u5.display_name == u5.given_name == u5.family_name == "user5@corp.example.com"


def test_username_suffix_and_lowercase():
    conn = FakeConnection([person(1, sAMAccountName="JDoe")], [], {})
    directory, cfg = make_dir(conn)
    cfg.mapping.user_name = "sAMAccountName"
    cfg.mapping.user_name_suffix = "@Corp.Example.com"
    cfg.mapping.lowercase_user_name = True
    assert [u.user_name for u in directory.fetch_users()] == ["jdoe@corp.example.com"]


def test_role_mapping_first_match_wins_with_nested_rule():
    conn = FakeConnection([person(1), person(2)], [], {OWNERS_DN: [1], ENG_DN: [1, 2]})
    directory, cfg = make_dir(conn)
    cfg.roles.group_roles = [
        RoleRule(OWNERS_DN, "enterprise_owner"),
        RoleRule(ENG_DN, "billing_manager"),
    ]
    roles = {u.user_name: u.role for u in directory.fetch_users()}
    assert roles == {
        "user1@corp.example.com": "enterprise_owner",
        "user2@corp.example.com": "billing_manager",
    }
    assert any(":1.2.840.113556.1.4.1941:=" in f for f in conn.filters)
    assert any("\\28Core\\29" in f for f in conn.filters)


def test_fetch_groups_with_members():
    groups = [
        entry(ENG_DN, {"cn": "Eng (Core)"}, {"objectGUID": [guid_bytes(100)]}),
        entry(f"CN=NoGuid,{BASE_DN}", {"cn": "NoGuid"}),
    ]
    conn = FakeConnection([person(1), person(2)], groups, {ENG_DN: [2]})
    directory, cfg = make_dir(conn)
    cfg.groups.nested_membership = False
    result = directory.fetch_groups()
    assert len(result) == 1
    g = result[0]
    assert g.display_name == "Eng (Core)" and g.external_id == guid_str(100)
    assert g.member_dns == {normalize_dn(f"CN=User 2,OU=People,{BASE_DN}")}
    assert not any("1.2.840.113556.1.4.1941" in f for f in conn.filters)
