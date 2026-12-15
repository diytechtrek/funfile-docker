"""Settings, read from environment variables (and Docker secret files)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlparse

from .api import parse_public_ips

MODE_ADD = "add"
MODE_REPLACE = "replace"
TRUE_WORDS = {"1", "true", "yes", "on"}
FALSE_WORDS = {"0", "false", "no", "off"}


class ConfigError(Exception):
    """A setting is missing or invalid."""


def _get(env: dict, name: str, default: str | None = None) -> str | None:
    value = env.get(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _secret(env: dict, name: str) -> str:
    """Read NAME, or the file named by NAME_FILE (Docker/Compose secrets)."""
    file_path = _get(env, f"{name}_FILE")
    if file_path:
        try:
            value = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as err:
            raise ConfigError(f"Cannot read {name}_FILE ({file_path}): {err.strerror}") from err
    else:
        value = _get(env, name, "") or ""
    if not value:
        raise ConfigError(f"{name} (or {name}_FILE) is required")
    return value


def _bool(env: dict, name: str, default: bool) -> bool:
    value = _get(env, name)
    if value is None:
        return default
    if value.lower() in TRUE_WORDS:
        return True
    if value.lower() in FALSE_WORDS:
        return False
    raise ConfigError(f"{name} must be true or false, not {value!r}")


def _int(env: dict, name: str, default: int, low: int, high: int) -> int:
    value = _get(env, name)
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError as err:
        raise ConfigError(f"{name} must be a whole number, not {value!r}") from err
    if not low <= number <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, not {number}")
    return number


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    secret: str = field(repr=False)
    auto_update: bool = True
    update_mode: str = MODE_ADD
    remove_previous: bool = True
    keep_ips: tuple[str, ...] = ()
    include_ipv6: bool = False
    check_interval: int = 10          # minutes
    list_refresh: int = 6             # hours, 0 = never
    webhook_url: str | None = field(default=None, repr=False)
    run_once: bool = False
    data_dir: Path = Path("/data")
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        env = dict(os.environ if env is None else env)

        update_mode = (_get(env, "UPDATE_MODE", MODE_ADD) or MODE_ADD).lower()
        if update_mode not in (MODE_ADD, MODE_REPLACE):
            raise ConfigError(f"UPDATE_MODE must be add or replace, not {update_mode!r}")

        keep_ips, rejected = parse_public_ips(_get(env, "KEEP_IPS", ""))
        if rejected:
            raise ConfigError(
                "KEEP_IPS must hold public IP addresses separated by commas; "
                f"not valid: {', '.join(rejected)}"
            )

        webhook = _get(env, "WEBHOOK_URL")
        if webhook and urlparse(webhook).scheme not in ("http", "https"):
            raise ConfigError("WEBHOOK_URL must start with http:// or https://")

        log_level = (_get(env, "LOG_LEVEL", "INFO") or "INFO").upper()
        if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

        return cls(
            api_key=_secret(env, "FUNFILE_API_KEY"),
            secret=_secret(env, "FUNFILE_SECRET"),
            auto_update=_bool(env, "AUTO_UPDATE", True),
            update_mode=update_mode,
            remove_previous=_bool(env, "REMOVE_PREVIOUS", True),
            keep_ips=tuple(keep_ips),
            include_ipv6=_bool(env, "INCLUDE_IPV6", False),
            check_interval=_int(env, "CHECK_INTERVAL", 10, 1, 1440),
            list_refresh=_int(env, "LIST_REFRESH", 6, 0, 168),
            webhook_url=webhook,
            run_once=_bool(env, "RUN_ONCE", False),
            data_dir=Path(_get(env, "DATA_DIR", "/data") or "/data"),
            log_level=log_level,
        )

    def describe(self) -> str:
        """Settings summary for the log, without credentials."""
        refresh = "never" if self.list_refresh == 0 else f"every {self.list_refresh} h"
        return (
            f"auto_update={'on' if self.auto_update else 'off (check only)'}, "
            f"mode={self.update_mode}, remove_previous={self.remove_previous}, "
            f"keep_ips={', '.join(self.keep_ips) or 'none'}, ipv6={self.include_ipv6}, "
            f"check every {self.check_interval} min, re-read list {refresh}, "
            f"webhook={'set' if self.webhook_url else 'none'}"
        )
