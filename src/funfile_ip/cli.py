"""Command line: the background loop plus manual commands for `docker exec`."""

from __future__ import annotations

import argparse
import dataclasses
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading

from . import __version__
from .api import (
    MAX_IPS_PER_ACTION,
    FunFileAuthError,
    FunFileError,
    parse_public_ips,
)
from .config import Config, ConfigError
from .updater import STATE_FILE, DetectError, Updater, _parse_time, utcnow

_LOGGER = logging.getLogger("funfile_ip")
AUTH_RETRY_MINUTES = 60  # wait at least this long after FunFile rejects the credentials
MAX_BACKOFF_MINUTES = 60  # longest wait between tries while FunFile keeps failing


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def run_loop(updater: Updater, stop: threading.Event) -> int:
    cfg = updater.config
    _LOGGER.info("FunFile Seedbox IP %s starting: %s", __version__, cfg.describe())
    funfile_failures = 0
    while True:
        wait = cfg.check_interval
        ok = False
        try:
            updater.check()
            ok = True
            funfile_failures = 0
            _LOGGER.info(
                "Checked: public IP %s, %s",
                ", ".join(updater.public_ips),
                "registered on FunFile" if updater.in_sync else "NOT on FunFile",
            )
        except FunFileAuthError as err:
            wait = max(wait, AUTH_RETRY_MINUTES)
            _LOGGER.error(
                "%s. Check FUNFILE_API_KEY and FUNFILE_SECRET; retrying in %s min", err, wait
            )
        except FunFileError as err:
            # Wait twice as long after each failure in a row, up to an hour,
            # so an outage at FunFile is not met with a steady stream of requests.
            funfile_failures += 1
            wait = max(wait, min(wait * 2 ** (funfile_failures - 1), MAX_BACKOFF_MINUTES))
            _LOGGER.error("%s; retrying in %s min", err, wait)
        except DetectError as err:
            _LOGGER.error("%s; retrying in %s min", err, wait)
        if cfg.run_once:
            return 0 if ok else 1
        if stop.wait(wait * 60):
            _LOGGER.info("Stopping")
            return 0


def healthcheck(env: dict | None = None) -> int:
    """Healthy when a check succeeded recently. Needs no credentials."""
    env = dict(os.environ if env is None else env)
    try:
        interval = int(env.get("CHECK_INTERVAL") or 10)
    except ValueError:
        interval = 10
    path = Path(env.get("DATA_DIR") or "/data") / STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("unhealthy: no successful check yet")
        return 1
    last = _parse_time(state.get("last_success"))
    if last is None or utcnow() - last > timedelta(minutes=2 * interval + 5):
        print(f"unhealthy: last successful check {last or 'never'}; {state.get('last_error')}")
        return 1
    if not state.get("in_sync"):
        print("unhealthy: public IP is not on the FunFile list")
        return 1
    print(f"healthy: {', '.join(state.get('public_ips') or [])} registered")
    return 0


def _print_list(title: str, ips: list[str]) -> None:
    print(f"{title} ({len(ips)}):")
    for ip in ips:
        print(f"  {ip}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="funfile-ip",
        description="Keep your FunFile seedbox IP list in step with your public IP.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="check on a schedule (the default)")
    sub.add_parser("once", help="check once, update FunFile if needed, then exit")
    sub.add_parser("update", help="detect the public IP and push it to FunFile now")
    sub.add_parser("list", help="read the seedbox list from FunFile (changes nothing)")
    sub.add_parser("status", help="show the last saved status")
    sub.add_parser("healthcheck", help="exit 0 if the last check succeeded recently")
    for action in ("add", "remove", "replace"):
        p = sub.add_parser(action, help=f"{action} seedbox IPs by hand")
        p.add_argument("ips", nargs="+", help="public IP addresses")
    args = parser.parse_args(argv)
    command = args.command or "run"

    if command == "healthcheck":
        return healthcheck()

    try:
        cfg = Config.from_env()
    except ConfigError as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 2
    _setup_logging(cfg.log_level)
    os.umask(0o077)
    if cfg.webhook_url and cfg.webhook_url.lower().startswith("http://"):
        _LOGGER.warning("WEBHOOK_URL uses plain http; your IPs are sent unencrypted")

    if command == "status":
        path = cfg.data_dir / STATE_FILE
        print(path.read_text(encoding="utf-8") if path.exists() else "No checks yet.")
        return 0

    updater = Updater(cfg)
    try:
        if command in ("run", "once"):
            if command == "once":
                updater.config = dataclasses.replace(cfg, run_once=True)
            stop = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
            return run_loop(updater, stop)
        if command == "update":
            updater.push_now()
            _print_list("FunFile seedbox IPs", updater.seedbox_ips or [])
            return 0
        if command == "list":
            _print_list("FunFile seedbox IPs", updater.refresh_now())
            return 0
        ips, rejected = parse_public_ips(args.ips)
        if rejected:
            print(f"Not public IP addresses: {', '.join(rejected)}", file=sys.stderr)
            return 2
        if not ips or len(ips) > MAX_IPS_PER_ACTION:
            print(f"Give 1 to {MAX_IPS_PER_ACTION} addresses", file=sys.stderr)
            return 2
        _print_list("FunFile seedbox IPs", updater.manual(command, ips))
        return 0
    except (DetectError, FunFileError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
