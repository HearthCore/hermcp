"""#249-10: the gateway-served dashboard counts only with verified, coherent identity and listener ownership.
A port that accepts connections and *some* live pid are not enough — that was the finding."""
from __future__ import annotations


import pytest

from hermcp.adapters import dashboard as D


class FakeEnv(D.Env):
    """A host described by canned facts. Nothing touches the real machine."""

    def __init__(self, *, web, pid_alive=True, start_time=None, argv=None, owners=None, listening=True,
                 state="running"):
        self._web = web
        self._pid_alive = pid_alive
        self._start_time = start_time
        self._argv = argv if argv is not None else ["/usr/local/lib/hermes-agent/hermes_cli/main.py", "gateway", "run"]
        self._owners = owners
        self._listening = listening
        self._state = state

    def gateway_webapp(self):
        return self._web

    def pid_alive(self, pid):
        return self._pid_alive

    def proc_start_time(self, pid):
        return self._start_time

    def proc_argv(self, pid):
        return list(self._argv)

    def pid_is_gateway(self, pid, head=None):
        return D.Env.pid_is_gateway(self, pid, head)

    def listener_owner(self, port):
        return self._owners

    def listening(self, host, port):
        return self._listening

    def hermes_bin(self):
        return "hermes"

    def run(self, argv, timeout=15.0):
        return 0, "", ""

    def systemctl(self, *a, **k):
        return {"state": "inactive"}

    def log_path(self):
        return None


WEB = {"pid": 4242, "host": "127.0.0.1", "port": 9120, "start_time": 100, "state": "running"}


def _patch_head(monkeypatch, state="running"):
    """The verify step reads the gateway state file through `meta.gateway_head`; give the test its own."""
    fake = type("M", (), {"gateway_head": staticmethod(lambda: {
        "gateway_pid": 4242, "gateway_alive": True, "gateway_state": state, "gateway_start_time": 100})})()
    monkeypatch.setattr(D, "meta", fake)


@pytest.fixture(autouse=True)
def _head(monkeypatch):
    """Every test runs against a running gateway head; the tests vary what /proc and the socket tables say."""
    _patch_head(monkeypatch)


def _det(env):
    return D.detect(env)


def test_verified_only_when_the_gateway_pid_holds_the_listener():
    env = FakeEnv(web=dict(WEB), owners={4242}, start_time=100)
    det = _det(env)
    assert det["mode"] == "gateway" and det["detected"] is True and det["verified"] is True
    assert det["listener_pids"] == [4242]


def test_a_stale_pid_is_not_a_dashboard():
    env = FakeEnv(web=dict(WEB), pid_alive=False)
    det = _det(env)
    assert det["detected"] is False
    assert det["mode"] == "configured_unverified"
    assert "stale" in det["note"] or "not running" in det["note"]


def test_a_recycled_pid_is_caught_by_its_start_time():
    """The state file records a start time; a different process that inherited the pid must not pass."""
    env = FakeEnv(web=dict(WEB), start_time=999)          # /proc says 999, the file recorded 100
    det = _det(env)
    assert det["detected"] is False
    assert "reused" in det["note"] or "start time" in det["note"]


def test_an_unrelated_listener_is_not_the_gateway():
    """The port is open, the gateway pid is alive — but another process holds the socket."""
    env = FakeEnv(web=dict(WEB), owners={7777}, start_time=100, listening=True)
    det = _det(env)
    assert det["detected"] is False, "an open port plus a live pid must not be reported as the gateway's dashboard"
    assert det["mode"] == "configured_unverified"
    assert "7777" in det["note"]


def test_a_port_that_answers_but_has_no_attributable_owner_is_unverified():
    env = FakeEnv(web=dict(WEB), owners=None, start_time=100, listening=True)
    det = _det(env)
    assert det["detected"] is False and det["mode"] == "configured_unverified"


def test_the_listener_shared_by_another_pid_is_unverified():
    env = FakeEnv(web=dict(WEB), owners={4242, 5555}, start_time=100)
    det = _det(env)
    assert det["detected"] is False and "5555" in det["note"]


def test_a_non_gateway_process_is_not_a_gateway():
    env = FakeEnv(web=dict(WEB), owners={4242}, start_time=100, argv=["/usr/bin/python3", "-m", "http.server"])
    det = _det(env)
    assert det["detected"] is False


# -- config parsing: accepted shapes and refused ones ----------------------------------------------------

@pytest.mark.parametrize("enabled", [True, "true", "yes", "on", 1, "1"])
def test_any_truthy_enabled_value_is_accepted(monkeypatch, tmp_path, enabled):
    from hermcp.adapters import dashboard as DD
    (tmp_path / "config.yaml").write_text(f"webapp:\n  enabled: {enabled!r}\n  port: 9120\n" if isinstance(enabled, str)
                                          else f"webapp:\n  enabled: {enabled}\n  port: 9120\n")
    monkeypatch.setattr(DD, "meta", type("M", (), {"gateway_head": staticmethod(lambda: {
        "gateway_pid": 11, "gateway_alive": True, "gateway_state": "running", "gateway_start_time": 5})})())
    monkeypatch.setattr("hermcp.settings.hermes_home", lambda: tmp_path)
    web = DD.Env().gateway_webapp()
    assert web == {"pid": 11, "host": "127.0.0.1", "port": 9120, "start_time": 5, "state": "running"}


@pytest.mark.parametrize("port", [1, 65535, 9120, "9120"])
def test_a_valid_port_range_is_accepted(monkeypatch, tmp_path, port):
    from hermcp.adapters import dashboard as DD
    (tmp_path / "config.yaml").write_text(f"webapp:\n  enabled: true\n  port: {port}\n")
    monkeypatch.setattr(DD, "meta", type("M", (), {"gateway_head": staticmethod(lambda: {
        "gateway_pid": 11, "gateway_alive": True, "gateway_state": "running", "gateway_start_time": 5})})())
    monkeypatch.setattr("hermcp.settings.hermes_home", lambda: tmp_path)
    assert DD.Env().gateway_webapp()["port"] == int(port)


@pytest.mark.parametrize("port", [0, 65536, -1, "not-a-port", ""])
def test_an_out_of_range_port_is_not_configured(monkeypatch, tmp_path, port):
    from hermcp.adapters import dashboard as DD
    raw = '""' if port == "" else port
    (tmp_path / "config.yaml").write_text(f"webapp:\n  enabled: true\n  port: {raw}\n")
    monkeypatch.setattr(DD, "meta", type("M", (), {"gateway_head": staticmethod(lambda: {
        "gateway_pid": 11, "gateway_alive": True, "gateway_state": "running", "gateway_start_time": 5})})())
    monkeypatch.setattr("hermcp.settings.hermes_home", lambda: tmp_path)
    assert DD.Env().gateway_webapp() is None


def test_a_non_local_host_is_never_probed(monkeypatch, tmp_path):
    """A Webapp bound elsewhere is not something this process may connect to; it is reported as not known."""
    from hermcp.adapters import dashboard as DD
    (tmp_path / "config.yaml").write_text("webapp:\n  enabled: true\n  host: 203.0.113.10\n  port: 9120\n")
    monkeypatch.setattr(DD, "meta", type("M", (), {"gateway_head": staticmethod(lambda: {
        "gateway_pid": 11, "gateway_alive": True, "gateway_state": "running", "gateway_start_time": 5})})())
    monkeypatch.setattr("hermcp.settings.hermes_home", lambda: tmp_path)
    assert DD.Env().gateway_webapp() is None
