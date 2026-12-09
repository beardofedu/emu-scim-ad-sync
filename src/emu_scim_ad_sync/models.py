"""Plain data models shared by the directory reader, SCIM client and reconciler."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

VALID_ROLES = ("user", "guest_collaborator", "enterprise_owner", "billing_manager")


@dataclass
class DirectoryUser:
    """A user as read from Active Directory and mapped to SCIM attributes."""

    dn: str
    user_name: str
    external_id: str
    given_name: str
    family_name: str
    display_name: str
    email: str
    enabled: bool = True
    role: str = "user"

    def to_scim(self, active: Optional[bool] = None) -> Dict[str, Any]:
        is_active = self.enabled if active is None else active
        formatted = f"{self.given_name} {self.family_name}".strip() or self.display_name
        return {
            "schemas": [USER_SCHEMA],
            "externalId": self.external_id,
            "userName": self.user_name,
            "active": is_active,
            "name": {
                "givenName": self.given_name,
                "familyName": self.family_name,
                "formatted": formatted,
            },
            "displayName": self.display_name,
            "emails": [{"value": self.email, "type": "work", "primary": True}],
            "roles": [{"value": self.role, "primary": False}],
        }


@dataclass
class DirectoryGroup:
    """An AD group in scope for SCIM group provisioning."""

    dn: str
    external_id: str
    display_name: str
    member_dns: Set[str] = field(default_factory=set)


@dataclass
class ScimUser:
    id: str
    user_name: str
    external_id: Optional[str]
    active: bool
    given_name: str = ""
    family_name: str = ""
    display_name: str = ""
    email: str = ""
    roles: List[str] = field(default_factory=list)

    @classmethod
    def from_resource(cls, res: Dict[str, Any]) -> ScimUser:
        name = res.get("name") or {}
        emails = res.get("emails") or []
        primary = next((e for e in emails if e.get("primary")), emails[0] if emails else {})
        roles = [normalize_role(r.get("value", "")) for r in (res.get("roles") or [])]
        return cls(
            id=res["id"],
            user_name=res.get("userName") or "",
            external_id=res.get("externalId"),
            active=bool(res.get("active", True)),
            given_name=name.get("givenName") or "",
            family_name=name.get("familyName") or "",
            display_name=res.get("displayName") or "",
            email=(primary or {}).get("value") or "",
            roles=[r for r in roles if r],
        )


@dataclass
class ScimGroup:
    id: str
    display_name: str
    external_id: Optional[str]
    member_ids: Set[str] = field(default_factory=set)

    @classmethod
    def from_resource(cls, res: Dict[str, Any]) -> ScimGroup:
        return cls(
            id=res["id"],
            display_name=res.get("displayName") or "",
            external_id=res.get("externalId"),
            member_ids={m["value"] for m in (res.get("members") or []) if m.get("value")},
        )


def normalize_role(value: str) -> str:
    """Normalize role display values such as ``"Enterprise Owner"`` to ``enterprise_owner``."""
    return value.strip().lower().replace(" ", "_")
