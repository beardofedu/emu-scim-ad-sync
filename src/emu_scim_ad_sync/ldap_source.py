"""Read users and groups from Active Directory over LDAP(S).

AD FS has no provisioning API, so the authoritative source for user lifecycle is Active
Directory itself. AD FS continues to handle SAML authentication to GitHub.
"""

from __future__ import annotations

import logging
import ssl
import uuid
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from .config import GroupsConfig, LdapConfig, MappingConfig, RolesConfig
from .models import DirectoryGroup, DirectoryUser

log = logging.getLogger(__name__)

UAC_ACCOUNTDISABLE = 0x2
MATCHING_RULE_IN_CHAIN = "1.2.840.113556.1.4.1941"


def normalize_dn(dn: str) -> str:
    return ",".join(part.strip() for part in dn.split(",")).lower()


def escape_filter_value(value: str) -> str:
    out = []
    for ch in value:
        if ch in "\\*()\x00":
            out.append("\\%02x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def _first(attrs: Dict[str, Any], name: str) -> Any:
    for key, value in attrs.items():
        if key.lower() == name.lower():
            if isinstance(value, (list, tuple)):
                return value[0] if value else None
            return value
    return None


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def format_guid(raw: Any) -> str:
    """Convert an AD ``objectGUID`` (little-endian bytes) to its canonical string form."""
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 16:
        return str(uuid.UUID(bytes_le=bytes(raw)))
    return str(uuid.UUID(_as_str(raw).strip("{}")))


def format_sid(raw: Any) -> str:
    if not isinstance(raw, (bytes, bytearray)):
        return _as_str(raw)
    revision = raw[0]
    sub_count = raw[1]
    authority = int.from_bytes(raw[2:8], "big")
    subs = [int.from_bytes(raw[8 + 4 * i : 12 + 4 * i], "little") for i in range(sub_count)]
    return "S-" + "-".join(str(x) for x in [revision, authority] + subs)


def extract_identifier(attr_name: str, attrs: Dict[str, Any], raw_attrs: Dict[str, Any]) -> str:
    lname = attr_name.lower()
    if lname in ("objectguid", "objectsid"):
        raw = _first(raw_attrs, attr_name)
        if raw is None:
            raw = _first(attrs, attr_name)
        if raw is None:
            return ""
        return format_guid(raw) if lname == "objectguid" else format_sid(raw)
    return _as_str(_first(attrs, attr_name))


class LdapDirectory:
    """Active Directory reader. Pass ``connection`` to inject an ldap3 connection (tests)."""

    def __init__(
        self,
        ldap_cfg: LdapConfig,
        mapping: MappingConfig,
        roles: RolesConfig,
        groups: GroupsConfig,
        connection: Any = None,
    ) -> None:
        self.ldap_cfg = ldap_cfg
        self.mapping = mapping
        self.roles = roles
        self.groups_cfg = groups
        self._conn = connection

    # -- connection -------------------------------------------------------------------------

    def connect(self) -> Any:
        if self._conn is not None:
            return self._conn
        import ldap3

        tls = ldap3.Tls(
            validate=ssl.CERT_REQUIRED if self.ldap_cfg.validate_tls else ssl.CERT_NONE,
            ca_certs_file=self.ldap_cfg.ca_cert_file,
        )
        server = ldap3.Server(
            self.ldap_cfg.url,
            use_ssl=self.ldap_cfg.url.lower().startswith("ldaps://"),
            tls=tls,
            get_info=ldap3.NONE,
            connect_timeout=self.ldap_cfg.timeout,
        )
        auto_bind = (
            ldap3.AUTO_BIND_TLS_BEFORE_BIND if self.ldap_cfg.start_tls else ldap3.AUTO_BIND_NO_TLS
        )
        self._conn = ldap3.Connection(
            server,
            user=self.ldap_cfg.bind_dn or None,
            password=self.ldap_cfg.bind_password or None,
            auto_bind=auto_bind,
            read_only=True,
            raise_exceptions=True,
            receive_timeout=self.ldap_cfg.timeout,
        )
        log.info("connected to LDAP", extra={"ldap_url": self.ldap_cfg.url})
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.unbind()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def _search(
        self, base: str, search_filter: str, attributes: List[str]
    ) -> Iterator[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        import ldap3

        conn = self.connect()
        results = conn.extend.standard.paged_search(
            search_base=base,
            search_filter=search_filter,
            search_scope=ldap3.SUBTREE,
            attributes=attributes,
            paged_size=self.ldap_cfg.page_size,
            generator=True,
        )
        for entry in results:
            if entry.get("type") not in (None, "searchResEntry"):
                continue
            dn = entry.get("dn")
            if not dn:
                continue
            yield dn, entry.get("attributes") or {}, entry.get("raw_attributes") or {}

    # -- membership -------------------------------------------------------------------------

    def member_dns(self, group_dn: str, nested: bool) -> Set[str]:
        """Return normalized DNs of in-scope users who are members of ``group_dn``."""
        rule = f":{MATCHING_RULE_IN_CHAIN}:" if nested else ""
        flt = f"(&{self.ldap_cfg.user_filter}(memberOf{rule}={escape_filter_value(group_dn)}))"
        return {normalize_dn(dn) for dn, _, _ in self._search(self.ldap_cfg.base_dn, flt, ["1.1"])}

    # -- users ------------------------------------------------------------------------------

    def _user_attributes(self) -> List[str]:
        m = self.mapping
        names = {
            m.user_name,
            m.external_id,
            m.given_name,
            m.family_name,
            m.display_name,
            m.email,
            "userAccountControl",
        }
        return sorted(names)

    def _map_user(
        self, dn: str, attrs: Dict[str, Any], raw: Dict[str, Any]
    ) -> Optional[DirectoryUser]:
        m = self.mapping
        user_name = _as_str(_first(attrs, m.user_name))
        if user_name and m.user_name_suffix and "@" not in user_name:
            user_name = f"{user_name}{m.user_name_suffix}"
        if m.lowercase_user_name:
            user_name = user_name.lower()
        try:
            external_id = extract_identifier(m.external_id, attrs, raw)
        except (ValueError, TypeError):
            external_id = ""
        email = _as_str(_first(attrs, m.email))
        if not user_name or not external_id:
            log.warning("skipping AD user without userName/externalId", extra={"dn": dn})
            return None
        if not email:
            log.warning("skipping AD user without email", extra={"dn": dn})
            return None
        given = _as_str(_first(attrs, m.given_name))
        family = _as_str(_first(attrs, m.family_name))
        display = _as_str(_first(attrs, m.display_name)) or f"{given} {family}".strip() or user_name
        given = given or display
        family = family or given
        uac_raw = _first(attrs, "userAccountControl")
        try:
            uac = int(uac_raw) if uac_raw is not None else 0
        except (TypeError, ValueError):
            uac = 0
        enabled = not (uac & UAC_ACCOUNTDISABLE) if m.treat_disabled_as_inactive else True
        return DirectoryUser(
            dn=normalize_dn(dn),
            user_name=user_name,
            external_id=external_id,
            given_name=given,
            family_name=family,
            display_name=display,
            email=email,
            enabled=enabled,
            role=self.roles.default,
        )

    def fetch_users(self) -> List[DirectoryUser]:
        users: List[DirectoryUser] = []
        seen_names: Dict[str, str] = {}
        seen_ids: Set[str] = set()
        for dn, attrs, raw in self._search(
            self.ldap_cfg.base_dn, self.ldap_cfg.user_filter, self._user_attributes()
        ):
            user = self._map_user(dn, attrs, raw)
            if user is None:
                continue
            key = user.user_name.lower()
            if key in seen_names or user.external_id in seen_ids:
                log.error(
                    "duplicate userName/externalId in AD scope; skipping",
                    extra={"dn": dn, "user_name": user.user_name, "other_dn": seen_names.get(key)},
                )
                continue
            seen_names[key] = dn
            seen_ids.add(user.external_id)
            users.append(user)

        if self.roles.group_roles:
            by_dn = {u.dn: u for u in users}
            assigned: Set[str] = set()
            for rule in self.roles.group_roles:
                for member_dn in self.member_dns(rule.group_dn, self.roles.nested_membership):
                    if member_dn in by_dn and member_dn not in assigned:
                        by_dn[member_dn].role = rule.role
                        assigned.add(member_dn)
        log.info("read users from AD", extra={"count": len(users)})
        return users

    # -- groups -----------------------------------------------------------------------------

    def fetch_groups(self) -> List[DirectoryGroup]:
        g = self.groups_cfg
        groups: List[DirectoryGroup] = []
        base = g.base_dn or self.ldap_cfg.base_dn
        attrs_wanted = sorted({g.display_name_attribute, g.external_id})
        for dn, attrs, raw in self._search(base, g.filter, attrs_wanted):
            try:
                external_id = extract_identifier(g.external_id, attrs, raw)
            except (ValueError, TypeError):
                external_id = ""
            name = _as_str(_first(attrs, g.display_name_attribute))
            if not external_id or not name:
                log.warning("skipping AD group without name/externalId", extra={"dn": dn})
                continue
            groups.append(
                DirectoryGroup(
                    dn=normalize_dn(dn),
                    external_id=external_id,
                    display_name=name,
                    member_dns=self.member_dns(dn, g.nested_membership),
                )
            )
        log.info("read groups from AD", extra={"count": len(groups)})
        return groups
