"""Keeps the FunFile seedbox list in step with the public IP."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import urllib.request

from .api import (
    IPV4_SERVICES,
    IPV6_SERVICES,
    USER_AGENT,
    FunFileClient,
    FunFileError,
    clean_text,
    detect_public_ip,
    http_open,
    parse_public_ips,
)
from .config import MODE_REPLACE, Config

_LOGGER = logging.getLogger(__name__)
STATE_FILE = "state.json"
# If FunFile still lacks our IP right after we added it (a full list, say),
# wait this long before trying again instead of adding it on every check.
RETRY_MISSING = timedelta(minutes=60)
LOCK_FILE = ".lock"


class DetectError(Exception):
    """The public IP could not be detected."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ips(value) -> list[str]:
    return parse_public_ips(value if isinstance(value, list) else None)[0]


def _parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


@contextmanager
def file_lock(data_dir: Path):
    """Stop `docker exec` commands and the background loop changing the list at once."""
    try:
        import fcntl
    except ImportError:  # not Linux (tests on Windows): no locking needed
        yield
        return
    with open(data_dir / LOCK_FILE, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class Updater:
    """Checks the public IP and updates FunFile when it changes."""

    def __init__(self, config: Config, client: FunFileClient | None = None, detect=None) -> None:
        self.config = config
        self.client = client or FunFileClient(config.api_key, config.secret)
        self._detect_fn = detect or detect_public_ip
        self._path = config.data_dir / STATE_FILE
        self.managed_ips: list[str] = []
        self.seedbox_ips: list[str] | None = None
        self.public_ips: list[str] = []
        self.listed_at: datetime | None = None
        self.last_change: datetime | None = None
        self.last_check: datetime | None = None
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self.load()

    # ---- state on disk (/data/state.json) ----
    def load(self) -> None:
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.warning("Ignoring unreadable %s: %s", self._path, err)
            return
        # Only public IPs are trusted from disk, so an edited state file
        # cannot make the container remove or add anything strange.
        self.managed_ips = _ips(stored.get("managed_ips"))
        # The last list read from FunFile, so a restart need not read it again.
        if isinstance(stored.get("seedbox_ips"), list):
            self.seedbox_ips = [clean_text(ip) for ip in stored["seedbox_ips"]]
        self.public_ips = _ips(stored.get("public_ips"))
        self.listed_at = _parse_time(stored.get("listed_at"))
        self.last_change = _parse_time(stored.get("last_change"))
        self.last_check = _parse_time(stored.get("last_check"))
        self.last_success = _parse_time(stored.get("last_success"))
        self.last_error = stored.get("last_error")

    def save(self) -> None:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        data = {
            "managed_ips": self.managed_ips,
            "seedbox_ips": self.seedbox_ips,
            "public_ips": self.public_ips,
            "in_sync": self.in_sync,
            "keep_ips": list(self.config.keep_ips),
            "listed_at": iso(self.listed_at),
            "last_change": iso(self.last_change),
            "last_check": iso(self.last_check),
            "last_success": iso(self.last_success),
            "last_error": self.last_error,
        }
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)  # atomic: never leaves a half-written file

    @property
    def in_sync(self) -> bool:
        """True when every current public IP is on the FunFile list."""
        return bool(self.public_ips) and all(ip in (self.seedbox_ips or []) for ip in self.public_ips)

    # ---- detection ----
    def detect(self) -> list[str]:
        ips: list[str] = []
        if v4 := self._detect_fn(IPV4_SERVICES, 4):
            ips.append(v4)
        if self.config.include_ipv6:
            if v6 := self._detect_fn(IPV6_SERVICES, 6):
                ips.append(v6)
            else:
                # Keep the last known IPv6 address rather than dropping it from FunFile.
                ips.extend(ip for ip in self.managed_ips if ":" in ip)
        if not ips:
            raise DetectError("Could not detect the public IP address")
        return ips

    # ---- FunFile ----
    def refresh_list(self) -> list[str]:
        self.seedbox_ips = self.client.list()
        self.listed_at = utcnow()
        self.save()
        return self.seedbox_ips

    def list_is_due(self) -> bool:
        """Read the list only if never read, or the chosen refresh time has passed."""
        if self.seedbox_ips is None:
            return True
        if self.config.list_refresh == 0:
            return False
        return self.listed_at is None or utcnow() - self.listed_at > timedelta(
            hours=self.config.list_refresh
        )

    def push(self, ips: list[str]) -> None:
        old = list(self.managed_ips)
        keep = list(self.config.keep_ips)
        if self.config.update_mode == MODE_REPLACE:
            target = list(dict.fromkeys(ips + keep))
            _LOGGER.info("Replacing FunFile seedbox IPs with %s", ", ".join(target))
            self.client.replace(target)
        else:
            listed = self.refresh_list()
            to_add = [ip for ip in ips if ip not in listed]
            to_remove: list[str] = []
            if self.config.remove_previous:
                to_remove = [ip for ip in old if ip not in ips and ip not in keep and ip in listed]
            if to_add:
                _LOGGER.info("Adding %s to FunFile", ", ".join(to_add))
                self.client.add(to_add)
            if to_remove:
                _LOGGER.info("Removing previous %s from FunFile", ", ".join(to_remove))
                self.client.remove(to_remove)

        self.managed_ips = ips
        self.last_change = utcnow()
        self.save()
        self.refresh_list()
        _LOGGER.info("FunFile seedbox list is now: %s", ", ".join(self.seedbox_ips or []) or "empty")
        self.notify(old, ips)

    def notify(self, old: list[str], new: list[str]) -> None:
        """POST a JSON message to WEBHOOK_URL, if set. Failures are only logged."""
        if not self.config.webhook_url:
            return
        message = f"FunFile seedbox IP is now {', '.join(new)}"
        body = json.dumps(
            {
                "event": "funfile_ip_updated",
                "message": message,
                "old_ips": old,
                "new_ips": new,
                "seedbox_ips": list(self.seedbox_ips or []),
                # Discord, Slack and many chat tools show one of these fields.
                "content": message,
                "text": message,
            }
        ).encode()
        req = urllib.request.Request(
            self.config.webhook_url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            status, _ = http_open(req, 10, 4096)
            if not 200 <= status < 300:
                _LOGGER.warning("Webhook returned HTTP %s", status)
        except OSError as err:
            _LOGGER.warning("Webhook failed: %s", err)

    # ---- one scheduled check ----
    def check(self) -> None:
        """Detect the IP and, if it changed or is missing, update FunFile.

        Raises DetectError or FunFileError; the state file records the outcome.
        """
        with file_lock(self.config.data_dir):
            self.load()
            self.last_check = utcnow()
            try:
                ips = self.detect()
                self.public_ips = ips
                if self.list_is_due():
                    self.refresh_list()
                changed = set(ips) != set(self.managed_ips)
                missing = [ip for ip in ips if ip not in (self.seedbox_ips or [])]
                retried_recently = (
                    not changed
                    and self.last_change is not None
                    and utcnow() - self.last_change < RETRY_MISSING
                )
                if missing and retried_recently and self.config.auto_update:
                    _LOGGER.warning(
                        "Public IP %s is still not on your FunFile list after it was added; "
                        "trying again within %s min",
                        ", ".join(missing),
                        int(RETRY_MISSING.total_seconds() // 60),
                    )
                elif changed or missing:
                    if self.config.auto_update:
                        _LOGGER.info(
                            "Public IP %s needs updating on FunFile (managed: %s)",
                            ", ".join(ips),
                            ", ".join(self.managed_ips) or "none",
                        )
                        self.push(ips)
                    elif missing:
                        _LOGGER.warning(
                            "Public IP %s is not on your FunFile list (AUTO_UPDATE is off; "
                            "run `funfile-ip update` to add it)",
                            ", ".join(missing),
                        )
                else:
                    _LOGGER.debug("Public IP %s unchanged and registered", ", ".join(ips))
                self.last_success = utcnow()
                self.last_error = None
            except (DetectError, FunFileError) as err:
                self.last_error = str(err)
                raise
            finally:
                self.save()

    # ---- manual commands (docker exec ... funfile-ip <command>) ----
    def push_now(self) -> None:
        """Detect the public IP and push it to FunFile, even if unchanged."""
        with file_lock(self.config.data_dir):
            self.load()
            ips = self.detect()
            self.public_ips = ips
            self.push(ips)
            self.last_check = self.last_success = utcnow()
            self.last_error = None
            self.save()

    def refresh_now(self) -> list[str]:
        """Read the seedbox list from FunFile now. Never writes anything to FunFile."""
        with file_lock(self.config.data_dir):
            self.load()
            return self.refresh_list()

    def manual(self, action: str, ips: list[str]) -> list[str]:
        """Add, remove or replace IPs by hand."""
        if action not in ("add", "remove", "replace"):
            raise ValueError(action)
        with file_lock(self.config.data_dir):
            self.load()
            getattr(self.client, action)(ips)
            if action == "remove":
                self.managed_ips = [ip for ip in self.managed_ips if ip not in ips]
            self.save()
            return self.refresh_list()
