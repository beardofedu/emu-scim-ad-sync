from __future__ import annotations

from pathlib import Path

import pytest

from emu_scim_ad_sync.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"


def test_example_config_loads_and_validates():
    env = {"LDAP_BIND_PASSWORD": "pw", "GITHUB_SCIM_TOKEN": "tok"}
    cfg = load_config(str(EXAMPLE), environ=env)
    assert cfg.roles.group_roles[0].role == "enterprise_owner"
    assert "1.2.840.113556.1.4.1941" in cfg.ldap.user_filter
    assert cfg.github.scim_base == "https://api.github.com/scim/v2/enterprises/my-enterprise"


def test_env_overrides_with_type_coercion(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("ldap:\n  url: ldaps://x\n  base_dn: DC=x\ngithub:\n  enterprise: a\n")
    cfg = load_config(
        str(path),
        environ={
            "EMU_SCIM__GITHUB__ENTERPRISE": "b",
            "EMU_SCIM__GROUPS__ENABLED": "true",
            "EMU_SCIM__SYNC__MAX_DEPROVISIONS": "3",
            "EMU_SCIM__SYNC__MAX_DEPROVISION_PERCENT": "2.5",
            "EMU_SCIM__SYNC__PROTECTED_USER_NAMES": "a@x, b@x",
        },
    )
    assert cfg.github.enterprise == "b"
    assert cfg.groups.enabled is True
    assert cfg.sync.max_deprovisions == 3
    assert cfg.sync.max_deprovision_percent == 2.5
    assert cfg.sync.protected_user_names == ["a@x", "b@x"]


def test_unknown_keys_rejected(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("github:\n  enterprize: a\n")
    with pytest.raises(ConfigError, match="enterprize"):
        load_config(str(path), environ={})


def test_validation_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_SCIM_TOKEN", raising=False)
    path = tmp_path / "c.yaml"
    path.write_text(
        "ldap:\n  url: ldap://dc\n  base_dn: DC=x\n"
        "github:\n  enterprise: a\n  base_url: http://insecure\n"
        "sync:\n  deprovision_mode: nuke\n"
        "roles:\n  default: admin\n"
    )
    cfg = load_config(str(path), environ={})
    with pytest.raises(ConfigError) as err:
        cfg.validate()
    msg = str(err.value)
    for expected in ("https://", "deprovision_mode", "'admin'", "ldaps://", "GITHUB_SCIM_TOKEN"):
        assert expected in msg
