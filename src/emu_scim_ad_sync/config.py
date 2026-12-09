"""Configuration loading: YAML file + environment variable overrides.

Secrets (LDAP bind password, GitHub token) are never read from the YAML file; the file only
names the environment variables that hold them.

Any setting can be overridden with an environment variable of the form
``EMU_SCIM__<SECTION>__<KEY>`` (double underscores), e.g. ``EMU_SCIM__GITHUB__ENTERPRISE=acme``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any, Dict, List, Mapping, Optional

import yaml

from .models import VALID_ROLES

ENV_PREFIX = "EMU_SCIM__"
DEPROVISION_MODES = ("suspend", "delete", "none")


class ConfigError(ValueError):
    pass


@dataclass
class LdapConfig:
    url: str = ""
    bind_dn: str = ""
    bind_password_env: str = "LDAP_BIND_PASSWORD"
    base_dn: str = ""
    user_filter: str = "(&(objectCategory=person)(objectClass=user))"
    ca_cert_file: Optional[str] = None
    validate_tls: bool = True
    start_tls: bool = False
    page_size: int = 500
    timeout: int = 30

    @property
    def bind_password(self) -> str:
        return os.environ.get(self.bind_password_env, "")


@dataclass
class MappingConfig:
    # Must produce the same value AD FS sends as the SAML NameID.
    user_name: str = "userPrincipalName"
    user_name_suffix: Optional[str] = None
    lowercase_user_name: bool = False
    external_id: str = "objectGUID"
    given_name: str = "givenName"
    family_name: str = "sn"
    display_name: str = "displayName"
    email: str = "mail"
    treat_disabled_as_inactive: bool = True


@dataclass
class RoleRule:
    group_dn: str
    role: str


@dataclass
class RolesConfig:
    default: str = "user"
    # Ordered; first matching group wins.
    group_roles: List[RoleRule] = field(default_factory=list)
    nested_membership: bool = True


@dataclass
class GroupsConfig:
    enabled: bool = False
    base_dn: Optional[str] = None
    filter: str = "(objectClass=group)"
    display_name_attribute: str = "cn"
    external_id: str = "objectGUID"
    nested_membership: bool = True
    delete_unmanaged: bool = False


@dataclass
class GitHubConfig:
    enterprise: str = ""
    base_url: str = "https://api.github.com"
    token_env: str = "GITHUB_SCIM_TOKEN"
    api_version: Optional[str] = None
    user_agent: str = "emu-scim-ad-sync"
    timeout: int = 30
    max_retries: int = 6
    page_size: int = 100
    max_user_provisions_per_hour: int = 900
    min_write_interval_seconds: float = 0.25

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")

    @property
    def scim_base(self) -> str:
        return f"{self.base_url.rstrip('/')}/scim/v2/enterprises/{self.enterprise}"


@dataclass
class SyncConfig:
    deprovision_mode: str = "suspend"
    protected_user_names: List[str] = field(default_factory=list)
    max_deprovisions: int = 25
    max_deprovision_percent: float = 10.0
    interval_seconds: int = 3600
    status_file: Optional[str] = None


@dataclass
class LoggingConfig:
    level: str = "INFO"
    format: str = "json"


@dataclass
class Config:
    ldap: LdapConfig = field(default_factory=LdapConfig)
    mapping: MappingConfig = field(default_factory=MappingConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)
    groups: GroupsConfig = field(default_factory=GroupsConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)

    def validate(self, require_secrets: bool = True) -> None:
        errors: List[str] = []
        if not self.ldap.url:
            errors.append("ldap.url is required")
        if not self.ldap.base_dn:
            errors.append("ldap.base_dn is required")
        if not self.github.enterprise:
            errors.append("github.enterprise is required")
        if not self.github.base_url.startswith("https://"):
            errors.append("github.base_url must use https://")
        if self.sync.deprovision_mode not in DEPROVISION_MODES:
            errors.append(f"sync.deprovision_mode must be one of {DEPROVISION_MODES}")
        for role in [self.roles.default] + [r.role for r in self.roles.group_roles]:
            if role not in VALID_ROLES:
                errors.append(f"invalid role {role!r}; must be one of {VALID_ROLES}")
        if self.ldap.url.lower().startswith("ldap://") and not self.ldap.start_tls:
            errors.append("ldap.url uses plain ldap://; use ldaps:// or set ldap.start_tls: true")
        if require_secrets:
            if self.ldap.bind_dn and not self.ldap.bind_password:
                errors.append(f"environment variable {self.ldap.bind_password_env} is not set")
            if not self.github.token:
                errors.append(f"environment variable {self.github.token_env} is not set")
        if errors:
            raise ConfigError("; ".join(errors))


def _coerce(value: Any, target_type: Any) -> Any:
    if isinstance(value, str):
        t = str(target_type)
        if "bool" in t:
            return value.strip().lower() in ("1", "true", "yes", "on")
        if "int" in t and "Optional" not in t:
            return int(value)
        if "float" in t:
            return float(value)
        if "List" in t:
            return [v.strip() for v in value.split(",") if v.strip()]
    return value


def _build(cls: Any, data: Mapping[str, Any], path: str) -> Any:
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise ConfigError(f"{path or 'config'} must be a mapping")
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ConfigError(f"unknown setting(s) in {path or 'config'}: {', '.join(sorted(unknown))}")
    kwargs: Dict[str, Any] = {}
    for name, f in known.items():
        if name not in data:
            continue
        value = data[name]
        type_name = str(f.type)
        nested = globals().get(type_name)
        child_path = f"{path}.{name}".lstrip(".")
        if nested is not None and is_dataclass(nested):
            kwargs[name] = _build(nested, value, child_path)
        elif type_name == "List[RoleRule]":
            if not isinstance(value, list):
                raise ConfigError(f"{child_path} must be a list")
            kwargs[name] = [_build(RoleRule, r, child_path) for r in value]
        else:
            kwargs[name] = _coerce(value, type_name)
    try:
        return cls(**kwargs)
    except TypeError as exc:
        raise ConfigError(f"{path or 'config'}: {exc}") from exc


def _apply_env_overrides(data: Dict[str, Any], environ: Mapping[str, str]) -> None:
    for key, value in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        parts = [p.lower() for p in key[len(ENV_PREFIX):].split("__") if p]
        if len(parts) != 2:
            continue
        section, setting = parts
        data.setdefault(section, {})
        if not isinstance(data[section], dict):
            continue
        data[section][setting] = value


def load_config(path: Optional[str], environ: Optional[Mapping[str, str]] = None) -> Config:
    environ = os.environ if environ is None else environ
    data: Dict[str, Any] = {}
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except FileNotFoundError as exc:
            raise ConfigError(f"config file not found: {path}") from exc
    if not isinstance(data, dict):
        raise ConfigError("config file must contain a mapping at the top level")
    _apply_env_overrides(data, environ)
    return _build(Config, data, "")
