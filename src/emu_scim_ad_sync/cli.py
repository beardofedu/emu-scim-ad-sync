"""Command-line entry point: ``check``, ``sync`` (one-shot) and ``serve`` (long-running loop)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, List, Optional

from . import __version__
from .config import Config, ConfigError, load_config
from .ldap_source import LdapDirectory
from .logging_setup import setup_logging
from .reconcile import Reconciler, SafetyError, SyncResult
from .scim_client import ScimClient, ScimError

log = logging.getLogger("emu_scim_ad_sync")

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_SAFETY = 3


def make_directory(cfg: Config) -> LdapDirectory:
    return LdapDirectory(cfg.ldap, cfg.mapping, cfg.roles, cfg.groups)


def make_client(cfg: Config) -> ScimClient:
    return ScimClient(cfg.github)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="emu-scim-ad-sync",
        description="Provision Active Directory users/groups to GitHub EMU via SCIM.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "-c",
        "--config",
        default=os.environ.get("EMU_SCIM_CONFIG", "config.yaml"),
        help="path to YAML config (default: $EMU_SCIM_CONFIG or ./config.yaml)",
    )
    p.add_argument("--log-level", help="override logging.level")
    p.add_argument("--log-format", choices=["json", "text"], help="override logging.format")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="validate config and test LDAP + SCIM connectivity")

    for name, help_text in (
        ("sync", "run a single reconciliation (for cron / Task Scheduler / one-shot containers)"),
        ("serve", "run continuously, reconciling every sync.interval_seconds"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--dry-run", action="store_true", help="compute and print the plan only")
        sp.add_argument(
            "--allow-mass-deprovision",
            action="store_true",
            help="bypass the max_deprovisions / max_deprovision_percent safety guard",
        )
        sp.add_argument("--plan-json", help="write the computed plan as JSON to this path")
        if name == "serve":
            sp.add_argument("--interval", type=int, help="override sync.interval_seconds")
    return p


def _load(args: argparse.Namespace, require_secrets: bool = True) -> Config:
    path: Optional[str] = args.config
    if path and not os.path.exists(path) and path == "config.yaml":
        path = None
    cfg = load_config(path)
    setup_logging(args.log_level or cfg.logging.level, args.log_format or cfg.logging.format)
    cfg.validate(require_secrets=require_secrets)
    return cfg


def cmd_check(cfg: Config) -> int:
    ok = True
    directory = make_directory(cfg)
    try:
        directory.connect()
        users = directory.fetch_users()
        print(f"LDAP: OK ({len(users)} in-scope users)")
        if cfg.groups.enabled:
            print(f"LDAP groups: OK ({len(directory.fetch_groups())} in-scope groups)")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"LDAP: FAILED - {exc}")
    finally:
        directory.close()
    try:
        total = make_client(cfg).ping()
        print(f"GitHub SCIM: OK ({total} provisioned users in enterprise {cfg.github.enterprise})")
    except ScimError as exc:
        ok = False
        hint = ""
        if exc.status in (401, 403):
            hint = " (check the setup user PAT has scim:enterprise scope and open SCIM is enabled)"
        print(f"GitHub SCIM: FAILED - {exc}{hint}")
    return EXIT_OK if ok else EXIT_FAILURE


def run_once(cfg: Config, args: argparse.Namespace) -> int:
    directory = make_directory(cfg)
    try:
        result: SyncResult = Reconciler(directory, make_client(cfg), cfg).run(
            dry_run=args.dry_run, allow_mass_deprovision=args.allow_mass_deprovision
        )
    except SafetyError as exc:
        log.error("safety guard tripped; no changes applied", extra={"error": str(exc)})
        _write_status(cfg, ok=False, error=str(exc))
        return EXIT_SAFETY
    except (ScimError, Exception) as exc:  # noqa: BLE001
        log.exception("sync failed", extra={"error": str(exc)})
        _write_status(cfg, ok=False, error=str(exc))
        return EXIT_FAILURE
    finally:
        directory.close()

    if args.dry_run:
        print(result.plan.render())
    if args.plan_json:
        with open(args.plan_json, "w", encoding="utf-8") as fh:
            json.dump(result.plan.to_dict(), fh, indent=2)
    _write_status(cfg, ok=result.ok, counts=result.plan.counts(), failures=result.failures)
    return EXIT_OK if result.ok else EXIT_FAILURE


def _write_status(cfg: Config, **fields: Any) -> None:
    if not cfg.sync.status_file:
        return
    payload = {"time": datetime.now(timezone.utc).isoformat(), **fields}
    tmp = f"{cfg.sync.status_file}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, cfg.sync.status_file)
    except OSError as exc:
        log.warning("could not write status file", extra={"error": str(exc)})


def cmd_serve(cfg: Config, args: argparse.Namespace, stop: Optional[threading.Event] = None) -> int:
    interval = args.interval or cfg.sync.interval_seconds
    stop = stop or threading.Event()

    def _handle(signum: int, _frame: Any) -> None:
        log.info("received signal; stopping after current cycle", extra={"signal": signum})
        stop.set()

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, _handle)

    log.info("service mode started", extra={"interval_seconds": interval})
    last = EXIT_OK
    while not stop.is_set():
        started = time.monotonic()
        last = run_once(cfg, args)
        elapsed = time.monotonic() - started
        stop.wait(max(interval - elapsed, 1))
    log.info("service mode stopped")
    return last


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = _load(args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "check":
        return cmd_check(cfg)
    if args.command == "sync":
        return run_once(cfg, args)
    if args.command == "serve":
        return cmd_serve(cfg, args)
    return EXIT_CONFIG
