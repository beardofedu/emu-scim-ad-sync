from __future__ import annotations

import json

from helpers import FakeDirectory, FakeScim, ad_user, scim_user_for

from emu_scim_ad_sync import cli

CONFIG = """
ldap:
  url: ldaps://dc.example.com
  base_dn: DC=corp,DC=example,DC=com
github:
  enterprise: acme
sync:
  max_deprovisions: 0
  status_file: {status}
logging:
  format: text
"""


def setup(monkeypatch, tmp_path, users, scim):
    monkeypatch.setenv("GITHUB_SCIM_TOKEN", "t")
    status = tmp_path / "status.json"
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.format(status=status))
    client = FakeScim(scim)
    directory = FakeDirectory(users)
    monkeypatch.setattr(cli, "make_client", lambda cfg: client)
    monkeypatch.setattr(cli, "make_directory", lambda cfg: directory)
    return str(path), client, directory, status


def test_sync_dry_run_prints_plan_and_writes_json(monkeypatch, tmp_path, capsys):
    path, client, directory, status = setup(monkeypatch, tmp_path, [ad_user(1)], [])
    plan_path = tmp_path / "plan.json"
    rc = cli.main(["-c", path, "sync", "--dry-run", "--plan-json", str(plan_path)])
    assert rc == cli.EXIT_OK
    assert "user_create=1" in capsys.readouterr().out
    assert json.loads(plan_path.read_text())["counts"] == {"user_create": 1}
    assert client.calls == [] and directory.closed
    assert json.loads(status.read_text())["ok"] is True


def test_sync_safety_exit_code(monkeypatch, tmp_path):
    path, client, _, status = setup(
        monkeypatch, tmp_path, [ad_user(1)], [scim_user_for(ad_user(2))]
    )
    assert cli.main(["-c", path, "sync"]) == cli.EXIT_SAFETY
    assert client.calls == []
    assert json.loads(status.read_text())["ok"] is False
    assert cli.main(["-c", path, "sync", "--allow-mass-deprovision"]) == cli.EXIT_OK
    assert client.calls


def test_config_error_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_SCIM_TOKEN", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("github:\n  enterprise: a\n")
    assert cli.main(["-c", str(path), "sync"]) == cli.EXIT_CONFIG
    assert "configuration error" in capsys.readouterr().err


def test_serve_runs_until_stopped(monkeypatch, tmp_path):
    import argparse
    import threading

    path, client, _, _ = setup(monkeypatch, tmp_path, [ad_user(1)], [])
    cfg = cli.load_config(path)
    stop = threading.Event()
    runs = []

    def fake_run_once(c, a):
        runs.append(1)
        stop.set()
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run_once", fake_run_once)
    args = argparse.Namespace(interval=5)
    assert cli.cmd_serve(cfg, args, stop=stop) == cli.EXIT_OK
    assert runs == [1]
