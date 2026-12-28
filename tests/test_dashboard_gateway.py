"""The gateway-served dashboard branch of `dashboard_status` (#249-10).

Detection order is exercised in test_dashboard.py; this file is only about the gateway stage's *evidence*: a
configured Webapp counts as detected only when the gateway pid is the one really running, really is the gateway,
and the kernel says it holds the LISTEN socket on the configured port. Everything else is `configured_unverified`.

The env here subclasses `D.Env` (the real one) and scripts only the three verification hooks, so the detection
code runs unmodified.
"""
from __future__ import annotations

import pytest

from hermcp.adapters import dashboard as D

WEB = {"pid": 48464, "host": "127.0.0.1", "port": 9120, "start_time": 99, "state": "running"}


class GatewayEnv(D.Env):
    """A host where a gateway runs and its Webapp is configured. Only the verification hooks are scripted."""

    def __init__(self, *, web=WEB, alive=True, start_time=99, argv=None, owners="auto", listening=True, units=None):
        self._web = dict(web) if web else None
        self._alive = alive
        self._start = start_time
        self._argv = argv or ["/usr/local/lib/hermes-agent/hermes_cli/main.py", "gateway", "run"]
        self._owners = owners
        self._listening = listening
        self._units = dict(units or {})

    # -- what the config says
    def gateway_webapp(self):
        return dict(self._web) if self._web else None

    # -- what /proc says about the pid
    def pid_alive(self, pid):
        return self._alive and pid == (self._web or {}).get("pid")

    def proc_argv(self, pid):
        return list(self._argv)

    def proc_start_time(self, pid):
        return self._start

    # -- what the socket tables say about the port
    def listener_owner(self, port):
        if self._owners == "auto":
            return {(self._web or {}).get("pid")} if (self._web and self._listening) else None
        return self._owners

    def listening(self, host, port):
        return self._listening

    # -- everything else is inert
    def run(self, argv, timeout=15.0):
        return 0, "", ""

    def hermes_bin(self):
        return "/usr/local/bin/hermes"

    def systemctl(self, *a, **k):
        return {"state": "inactive"}

    def log_path(self):
        return None


def test_a_verified_gateway_webapp_is_a_gateway_dashboard():
    det = D.detect(GatewayEnv())
    assert det["mode"] == "gateway" and det["detected"] is True
    assert det["verified"] is True and det["listener_pids"] == [48464]


def test_a_stopped_unit_left_behind_does_not_hide_a_verified_gateway():
    det = D.detect(GatewayEnv(units={("system", "hermes-dashboard.service"): {"state": "inactive"}}))
    assert det["mode"] == "gateway"


def test_a_stale_gateway_pid_is_configured_unverified_not_none_and_not_gateway():
    det = D.detect(GatewayEnv(alive=False))
    assert det["mode"] == "configured_unverified" and det["detected"] is False
    assert "stale" in det["note"] or "not running" in det["note"]


def test_a_recycled_pid_is_caught_by_start_time():
    det = D.detect(GatewayEnv(start_time=1234))           # /proc says 1234, the config block recorded 99
    assert det["mode"] == "configured_unverified" and det["detected"] is False
    assert "reuse" in det["note"] or "start time" in det["note"]


def test_an_unrelated_listener_fails_verification():
    det = D.detect(GatewayEnv(owners={9999}))
    assert det["detected"] is False and "9999" in det["note"]


def test_a_process_that_is_not_the_gateway_fails_verification():
    det = D.detect(GatewayEnv(argv=["/usr/bin/python3", "-m", "http.server"]))
    assert det["detected"] is False


def test_nothing_listening_is_configured_unverified():
    det = D.detect(GatewayEnv(listening=False))
    assert det["mode"] == "configured_unverified"
    assert "LISTEN" in det["note"] or "nothing" in det["note"].lower()


def test_status_and_plan_treat_a_gateway_dashboard_as_not_restartable():
    env = GatewayEnv()
    st = D.status(env)
    assert st["mode"] == "gateway"
    pl = D.plan(env, D.detect(env))
    assert not pl["executable"] and "gateway_restart" in pl["blocked"]
    assert D.restart(env, D.detect(env))["applied"] is False


# -- config parsing: accepted shapes, refused ones ------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("webapp:\n  enabled: true\n", {"host": "127.0.0.1", "port": 9120}),
    ("webapp:\n  enabled: true\n  port: 9300\n", {"host": "127.0.0.1", "port": 9300}),
    ("webapp:\n  enabled: false\n", None),
    ("model: {}\n", None),
    ("webapp:\n  enabled: true\n  port: 0\n", None),
    ("webapp:\n  enabled: true\n  port: 65536\n", None),
    ("webapp:\n  enabled: true\n  port: nope\n", None),
    ("webapp:\n  enabled: true\n  host: 203.0.113.10\n", None),   # never probed off-host (TEST-NET-3, RFC 5737)
])
def test_gateway_webapp_reads_config(tmp_path, monkeypatch, text, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(text)
    monkeypatch.setattr(D.meta, "gateway_head", lambda: {
        "gateway_pid": 7, "gateway_alive": True, "gateway_state": "running", "gateway_start_time": None})
    got = D.Env().gateway_webapp()
    if expected is None:
        assert got is None
    else:
        assert got == {"pid": 7, "start_time": None, "state": "running", **expected}
