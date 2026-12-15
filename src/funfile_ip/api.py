"""FunFile API client and public IP helpers (standard library only).

The request signing follows the FunFile API CLI
(https://github.com/FunFile-FF/funfile_api), licensed GPL-3.0.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from . import __version__

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://www.funfile.org/api"
ALLOWED_HOSTS = {"www.funfile.org"}
USER_AGENT = f"funfile-docker/{__version__}"

# Independent lookup services. Two of them must agree before an address is
# trusted, so one wrong or compromised service cannot put a stranger's IP on
# your FunFile list.
IPV4_SERVICES = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
    "https://v4.ident.me",
)
IPV6_SERVICES = (
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
    "https://v6.ident.me",
)
LOOKUPS_THAT_MUST_AGREE = 2

# Safety limits.
MAX_IPS_PER_ACTION = 20     # IPs accepted by one add/remove/replace command
RATE_LIMIT_REQUESTS = 20    # FunFile requests allowed ...
RATE_LIMIT_WINDOW = 60      # ... per this many seconds
REQUEST_TIMEOUT = 15
LOOKUP_TIMEOUT = 10
MAX_LOOKUP_BYTES = 64          # an IP address is never longer than this
MAX_RESPONSE_BYTES = 256_000   # FunFile replies are small JSON documents


class FunFileError(Exception):
    """A FunFile request failed."""


class FunFileAuthError(FunFileError):
    """FunFile rejected the API key or secret."""


class FunFileRateLimitError(FunFileError):
    """Too many FunFile requests in a short time; refused locally."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: signed headers must only ever reach FunFile."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_open(req: urllib.request.Request, timeout: float, limit: int) -> tuple[int, bytes]:
    """Send a request without following redirects; return (status, body up to limit+1)."""
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(limit + 1)
    except urllib.error.HTTPError as err:
        try:
            body = err.read(limit + 1)
        finally:
            err.close()
        return err.code, body


def clean_text(value, limit: int = 64) -> str:
    """Text from a server, cut short and without control characters (log safety)."""
    return "".join(ch for ch in str(value) if ch.isprintable())[:limit]


def validate_public_ip(value: str) -> str:
    """Return the normalised address, or raise ValueError if it is not public."""
    ip = ipaddress.ip_address(str(value).strip())
    # is_global also rejects private, loopback, link-local, reserved, carrier-grade
    # NAT and documentation ranges, including IPv4 addresses wrapped in IPv6.
    if not ip.is_global or ip.is_multicast:
        raise ValueError(f"{value} is not a public IP address")
    return str(ip)


def split_ips(value: str | list[str] | None) -> list[str]:
    """Split a comma/space separated string (or a list) into stripped parts."""
    if not value:
        return []
    parts = value if isinstance(value, list) else re.split(r"[,\s]+", str(value))
    return [str(part).strip() for part in parts if str(part).strip()]


def parse_public_ips(value: str | list[str] | None) -> tuple[list[str], list[str]]:
    """Return (valid public IPs without duplicates, rejected entries)."""
    valid: list[str] = []
    rejected: list[str] = []
    for part in split_ips(value):
        try:
            ip = validate_public_ip(part)
        except ValueError:
            rejected.append(part)
            continue
        if ip not in valid:
            valid.append(ip)
    return valid, rejected


def lookup(url: str, version: int) -> str | None:
    """Ask one lookup service for our public IP; None if it fails or looks wrong."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        status, raw = http_open(req, LOOKUP_TIMEOUT, MAX_LOOKUP_BYTES)
        if not 200 <= status < 300:
            raise ValueError(f"HTTP {status}")
        if len(raw) > MAX_LOOKUP_BYTES:
            raise ValueError("reply too long")
        ip = validate_public_ip(raw.decode("ascii").strip())
        if ipaddress.ip_address(ip).version != version:
            raise ValueError(f"expected IPv{version}, got {ip}")
        return ip
    except (OSError, ValueError, UnicodeDecodeError) as err:
        _LOGGER.debug("IPv%s lookup via %s failed: %s", version, url, err)
        return None


def detect_public_ip(
    services: tuple[str, ...],
    version: int,
    must_agree: int = LOOKUPS_THAT_MUST_AGREE,
    lookup_fn=None,
) -> str | None:
    """Return this network's public IP once enough lookup services agree on it."""
    lookup_fn = lookup_fn or lookup
    votes: dict[str, int] = {}
    for url in services:
        if (ip := lookup_fn(url, version)) is None:
            continue
        votes[ip] = votes.get(ip, 0) + 1
        if votes[ip] >= must_agree:
            return ip
    if votes:
        _LOGGER.warning(
            "IPv%s lookup services did not agree on your public IP (%s); not using it",
            version,
            ", ".join(f"{ip} x{n}" for ip, n in votes.items()),
        )
    return None


class FunFileClient:
    """Signed client for the FunFile seedbox IP API."""

    def __init__(self, api_key: str, secret: str, base_url: str = BASE_URL) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"Refusing unapproved API URL: {base_url}")
        self._api_key = api_key
        self._secret = secret
        self._endpoint = base_url.rstrip("/") + "/v1/seedbox-ips"
        self._recent: list[float] = []

    def __repr__(self) -> str:  # never show credentials
        return "FunFileClient(<credentials hidden>)"

    def _check_rate_limit(self) -> None:
        now = time.monotonic()
        self._recent = [t for t in self._recent if now - t < RATE_LIMIT_WINDOW]
        if len(self._recent) >= RATE_LIMIT_REQUESTS:
            raise FunFileRateLimitError(
                f"More than {RATE_LIMIT_REQUESTS} FunFile requests in "
                f"{RATE_LIMIT_WINDOW} seconds; try again shortly"
            )
        self._recent.append(now)

    def sign(self, timestamp: str, body: str | None = None) -> str:
        """HMAC-SHA256 of timestamp (+ body for POST)."""
        payload = str(timestamp) + (body or "")
        return hmac.new(self._secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def _request(self, method: str, path: str = "", body: dict | None = None) -> dict:
        self._check_rate_limit()
        timestamp = str(int(time.time()))
        body_str = json.dumps(body) if body is not None else None  # sign what is sent
        req = urllib.request.Request(
            self._endpoint + path,
            method=method,
            data=body_str.encode() if body_str is not None else None,
            headers={
                "X-API-Key": self._api_key,
                "X-Timestamp": timestamp,
                "X-Signature": self.sign(timestamp, body_str),
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            status, raw = http_open(req, REQUEST_TIMEOUT, MAX_RESPONSE_BYTES)
        except OSError as err:
            raise FunFileError(f"Could not reach FunFile: {err}") from err

        if len(raw) > MAX_RESPONSE_BYTES:
            raise FunFileError("FunFile reply was unexpectedly large")
        text = raw.decode("utf-8", errors="replace")
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = {"response_text": text[:300]}
        if status in (401, 403):
            raise FunFileAuthError(f"FunFile rejected the credentials (HTTP {status})")
        if not 200 <= status < 300:
            raise FunFileError(f"FunFile returned HTTP {status}: {json.dumps(data)[:300]}")
        _LOGGER.debug("%s %s -> %s %s", method, path or "/", status, data)
        return data if isinstance(data, dict) else {"response": data}

    def list(self) -> list[str]:
        """Return the seedbox IPs on the account."""
        data = self._request("GET")
        ips = data.get("seedbox_ips", [])
        if not isinstance(ips, list):
            raise FunFileError("FunFile returned an unexpected seedbox list")
        return [clean_text(ip) for ip in ips]

    def add(self, ips: list[str]) -> dict:
        return self._request("POST", "/add", {"seedbox_ips": ips})

    def remove(self, ips: list[str]) -> dict:
        return self._request("POST", "/remove", {"seedbox_ips": ips})

    def replace(self, ips: list[str]) -> dict:
        return self._request("POST", "/replace", {"seedbox_ips": ips})
