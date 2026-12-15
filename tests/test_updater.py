"""Tests for settings, the update logic, the API client's safety checks and the CLI."""

from __future__ import annotations

from datetime import timedelta
import json
import threading
import urllib.request

import pytest

from funfile_ip import api, cli, updater as updater_mod
from funfile_ip.api import (
    IPV4_SERVICES,
    FunFileAuthError,
    FunFileClient,
    FunFileRateLimitError,
    detect_public_ip,
    parse_public_ips,
)
from funfile_ip.config import Config, ConfigError
from funfile_ip.updater import DetectError, Updater

HOME_IP = "81.2.69.10"
NEW_IP = "81.2.69.20"
OWN_IP = "94.142.241.1"   # added on the website by the user
KEEP_IP = "94.142.241.2"


class FakeFunFile:
    """Stands in for FunFileClient and records what was sent."""

    def __init__(self, ips=None):
        self.ips = list(ips or [])
        self.calls: list[tuple[str, list[str] | None]] = []
        self.auth_fails = False

    def _log(self, name, ips=None):
        if self.auth_fails:
            raise FunFileAuthError("FunFile rejected the credentials (HTTP 401)")
        self.calls.append((name, ips))

    def list(self):
        self._log("list")
        return list(self.ips)

    def add(self, ips):
        self._log("add", ips)
        self.ips += [ip for ip in ips if ip not in self.ips]
        return {}

    def remove(self, ips):
        self._log("remove", ips)
        self.ips = [ip for ip in self.ips if ip not in ips]
        return {}

    def replace(self, ips):
        self._log("replace", ips)
        self.ips = list(ips)
        return {}

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != "list"]


class FakeNet:
    def __init__(self, v4=HOME_IP, v6=None):
        self.v4, self.v6 = v4, v6

    def __call__(self, services, version):
        return self.v4 if version == 4 else self.v6


def make_config(tmp_path, **kw):
    env = {"FUNFILE_API_KEY": "key", "FUNFILE_SECRET": "secret", "DATA_DIR": str(tmp_path)}
    env.update({k.upper(): str(v) for k, v in kw.items()})
    return Config.from_env(env)


@pytest.fixture
def funfile():
    return FakeFunFile([OWN_IP])


@pytest.fixture
def net():
    return FakeNet()


def make_updater(tmp_path, funfile, net, **kw):
    return Updater(make_config(tmp_path, **kw), client=funfile, detect=net)


# ---------- settings ----------

def test_defaults(tmp_path):
    cfg = make_config(tmp_path)
    assert cfg.auto_update and cfg.remove_previous and not cfg.include_ipv6
    assert (cfg.update_mode, cfg.check_interval, cfg.list_refresh) == ("add", 10, 6)
    assert "secret" not in repr(cfg) and "key" not in cfg.describe()


@pytest.mark.parametrize(
    "env",
    [
        {"UPDATE_MODE": "sideways"},
        {"KEEP_IPS": "10.0.0.1"},
        {"CHECK_INTERVAL": "0"},
        {"LIST_REFRESH": "abc"},
        {"AUTO_UPDATE": "maybe"},
        {"WEBHOOK_URL": "ftp://x"},
        {"FUNFILE_SECRET": ""},
    ],
)
def test_bad_settings_rejected(tmp_path, env):
    base = {"FUNFILE_API_KEY": "key", "FUNFILE_SECRET": "secret", "DATA_DIR": str(tmp_path)}
    with pytest.raises(ConfigError):
        Config.from_env({**base, **env})


def test_secrets_from_files(tmp_path):
    (tmp_path / "k").write_text("file-key\n")
    (tmp_path / "s").write_text("file-secret\n")
    cfg = Config.from_env(
        {"FUNFILE_API_KEY_FILE": str(tmp_path / "k"), "FUNFILE_SECRET_FILE": str(tmp_path / "s")}
    )
    assert (cfg.api_key, cfg.secret) == ("file-key", "file-secret")


# ---------- update logic ----------

def test_first_run_adds_ip_and_keeps_users_own(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net).check()
    assert funfile.ips == [OWN_IP, HOME_IP]
    assert funfile.writes == [("add", [HOME_IP])]
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["in_sync"] and state["managed_ips"] == [HOME_IP]


def test_unchanged_ip_sends_nothing(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net).check()
    funfile.calls.clear()
    make_updater(tmp_path, funfile, net).check()  # a restart: list remembered
    assert funfile.calls == []


def test_ip_change_adds_new_removes_previous_only(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net).check()
    net.v4 = NEW_IP
    make_updater(tmp_path, funfile, net).check()
    assert funfile.ips == [OWN_IP, NEW_IP]
    assert ("remove", [HOME_IP]) in funfile.writes


def test_remove_previous_off(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net, remove_previous="false").check()
    net.v4 = NEW_IP
    make_updater(tmp_path, funfile, net, remove_previous="false").check()
    assert funfile.ips == [OWN_IP, HOME_IP, NEW_IP]


def test_keep_ips_never_removed(tmp_path, funfile, net):
    net.v4 = KEEP_IP
    make_updater(tmp_path, funfile, net, keep_ips=KEEP_IP).check()
    net.v4 = NEW_IP
    make_updater(tmp_path, funfile, net, keep_ips=KEEP_IP).check()
    assert KEEP_IP in funfile.ips and NEW_IP in funfile.ips


def test_replace_mode(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net, update_mode="replace", keep_ips=KEEP_IP).check()
    assert funfile.ips == [HOME_IP, KEEP_IP]


def test_check_only_mode_writes_nothing(tmp_path, funfile, net):
    up = make_updater(tmp_path, funfile, net, auto_update="false")
    up.check()
    assert funfile.writes == [] and not up.in_sync
    up.push_now()
    assert HOME_IP in funfile.ips


def test_ip_removed_on_website_is_added_back(tmp_path, funfile, net):
    make_updater(tmp_path, funfile, net, list_refresh="1").check()
    funfile.ips.remove(HOME_IP)
    # Pretend the re-read period has passed.
    st = json.loads((tmp_path / "state.json").read_text())
    st["listed_at"] = st["last_change"] = "2000-01-01T00:00:00+00:00"
    (tmp_path / "state.json").write_text(json.dumps(st))
    make_updater(tmp_path, funfile, net, list_refresh="1").check()
    assert HOME_IP in funfile.ips


def test_ip_funfile_wont_keep_is_not_re_added_every_check(tmp_path, funfile, net):
    """If FunFile drops our IP right after we add it, don't add it again every check."""
    real_add = funfile.add
    funfile.add = lambda ips: (real_add(ips), funfile.ips.remove(ips[0]))[0]
    up = make_updater(tmp_path, funfile, net, list_refresh="1")
    up.check()
    adds = len([c for c in funfile.calls if c[0] == "add"])
    for _ in range(3):
        st = json.loads((tmp_path / "state.json").read_text())
        st["listed_at"] = "2000-01-01T00:00:00+00:00"   # force a re-read each time
        (tmp_path / "state.json").write_text(json.dumps(st))
        up.check()
    assert len([c for c in funfile.calls if c[0] == "add"]) == adds  # no more adds
    assert not up.in_sync


def test_tampered_state_file_is_not_trusted(tmp_path, funfile, net):
    (tmp_path / "state.json").write_text(json.dumps({
        "managed_ips": ["10.0.0.1", OWN_IP, 5],
        "seedbox_ips": ["\x1b[31mred", OWN_IP],
        "public_ips": "not-a-list",
        "last_change": 12,
    }))
    up = make_updater(tmp_path, funfile, net)
    assert up.managed_ips == [OWN_IP]
    assert up.seedbox_ips == ["[31mred", OWN_IP]
    assert up.public_ips == [] and up.last_change is None


def test_backoff_while_funfile_fails(tmp_path, funfile, net, monkeypatch):
    from funfile_ip.api import FunFileError
    up = make_updater(tmp_path, funfile, net)
    monkeypatch.setattr(up, "check", lambda: (_ for _ in ()).throw(FunFileError("HTTP 500")))
    waits = []

    class Stop:
        def wait(self, seconds):
            waits.append(seconds / 60)
            return len(waits) >= 5
    cli.run_loop(up, Stop())
    assert waits == [10, 20, 40, 60, 60]


def test_ipv6_kept_when_lookup_fails(tmp_path, funfile):
    net = FakeNet(v6="2a00:1450:4009::1")
    make_updater(tmp_path, funfile, net, include_ipv6="true").check()
    net.v6 = None
    make_updater(tmp_path, funfile, net, include_ipv6="true").check()
    assert "2a00:1450:4009::1" in funfile.ips


def test_no_ip_detected_changes_nothing(tmp_path, funfile):
    up = make_updater(tmp_path, funfile, FakeNet(v4=None))
    with pytest.raises(DetectError):
        up.check()
    assert funfile.calls == []
    assert "detect" in json.loads((tmp_path / "state.json").read_text())["last_error"]


def test_manual_commands(tmp_path, funfile, net):
    up = make_updater(tmp_path, funfile, net)
    up.check()
    assert up.manual("add", [KEEP_IP]) == [OWN_IP, HOME_IP, KEEP_IP]
    assert HOME_IP not in up.manual("remove", [HOME_IP])
    assert up.managed_ips == []


def test_webhook_sent_on_change(tmp_path, funfile, net, monkeypatch):
    sent = []
    monkeypatch.setattr(
        updater_mod, "http_open", lambda req, t, n: (sent.append(json.loads(req.data)), (200, b""))[1]
    )
    make_updater(tmp_path, funfile, net, webhook_url="https://hooks.example.com/x").check()
    assert sent[0]["new_ips"] == [HOME_IP] and HOME_IP in sent[0]["content"]


# ---------- loop, CLI and health ----------

def test_run_once_exit_codes(tmp_path, funfile, net):
    up = make_updater(tmp_path, funfile, net, run_once="true")
    assert cli.run_loop(up, threading.Event()) == 0
    funfile.auth_fails = True
    up.seedbox_ips = None
    up.save()
    assert cli.run_loop(up, threading.Event()) == 1


def test_healthcheck(tmp_path, funfile, net):
    env = {"DATA_DIR": str(tmp_path), "CHECK_INTERVAL": "10"}
    assert cli.healthcheck(env) == 1  # no check yet
    make_updater(tmp_path, funfile, net).check()
    assert cli.healthcheck(env) == 0
    st = json.loads((tmp_path / "state.json").read_text())
    old = updater_mod.utcnow() - timedelta(hours=2)
    st["last_success"] = old.isoformat()
    (tmp_path / "state.json").write_text(json.dumps(st))
    assert cli.healthcheck(env) == 1


def test_cli_rejects_private_ips(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FUNFILE_API_KEY", "key")
    monkeypatch.setenv("FUNFILE_SECRET", "secret")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert cli.main(["add", "192.168.1.5"]) == 2
    assert "192.168.1.5" in capsys.readouterr().err


def test_cli_config_error(monkeypatch, capsys):
    monkeypatch.delenv("FUNFILE_API_KEY", raising=False)
    monkeypatch.delenv("FUNFILE_API_KEY_FILE", raising=False)
    assert cli.main(["list"]) == 2


# ---------- security ----------

def test_only_public_ips_accepted():
    ips, rejected = parse_public_ips(
        "81.2.69.10, 10.0.0.1, 192.168.1.1, 127.0.0.1, 100.64.1.1, 169.254.1.1, "
        "203.0.113.5, 224.0.0.1, 0.0.0.0, ::1, fe80::1, ::ffff:10.0.0.1, fd00::1, "
        "not-an-ip, 2a00:1450:4009::1"
    )
    assert ips == ["81.2.69.10", "2a00:1450:4009::1"]
    assert len(rejected) == 13


def test_one_lying_lookup_service_is_outvoted():
    answers = {IPV4_SERVICES[0]: "94.142.241.66"}
    ip = detect_public_ip(IPV4_SERVICES, 4, lookup_fn=lambda url, v: answers.get(url, HOME_IP))
    assert ip == HOME_IP


def test_lookup_services_that_disagree_give_nothing():
    answers = {url: f"81.2.69.{100 + n}" for n, url in enumerate(IPV4_SERVICES)}
    assert detect_public_ip(IPV4_SERVICES, 4, lookup_fn=lambda url, v: answers[url]) is None


def test_client_refuses_other_hosts():
    for url in ("http://www.funfile.org/api", "https://evil.example.com/api"):
        with pytest.raises(ValueError):
            FunFileClient("k", "s", url)
    assert "topsecret" not in repr(FunFileClient("k", "topsecret"))


def test_client_signs_requests_and_never_redirects(monkeypatch):
    seen = []

    def fake_open(req, timeout, limit):
        seen.append(req)
        return 200, b'{"seedbox_ips": ["81.2.69.10"]}'

    monkeypatch.setattr(api, "http_open", fake_open)
    client = FunFileClient("key", "secret")
    assert client.list() == ["81.2.69.10"]
    monkeypatch.setattr(api, "http_open", lambda r, t, n: (200, b'{"seedbox_ips": ["1.2.3.4\\u001b[2J"]}'))
    assert client.list() == ["1.2.3.4[2J"]  # control characters stripped
    monkeypatch.setattr(api, "http_open", fake_open)
    client.add([NEW_IP])
    req = seen[-1]
    ts = req.get_header("X-timestamp")
    assert req.get_header("X-signature") == client.sign(ts, req.data.decode())
    assert req.full_url == "https://www.funfile.org/api/v1/seedbox-ips/add"
    handler = api._NoRedirect()
    assert handler.redirect_request(urllib.request.Request("https://x"), None, 302, "", {}, "https://y") is None


def test_client_auth_error_and_rate_limit(monkeypatch):
    monkeypatch.setattr(api, "http_open", lambda req, t, n: (401, b"{}"))
    client = FunFileClient("key", "secret")
    with pytest.raises(FunFileAuthError):
        client.list()
    monkeypatch.setattr(api, "http_open", lambda req, t, n: (200, b"{}"))
    with pytest.raises(FunFileRateLimitError):
        for _ in range(api.RATE_LIMIT_REQUESTS + 1):
            client.list()
