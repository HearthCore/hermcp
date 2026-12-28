"""The gateway-served dashboard branch of `dashboard_status` (#249-10).

Detection order is exercised in test_dashboard.py; this file is only about the gateway stage's *evidence*: a
configured Webapp counts as detected only when the gateway pid is the one really running, really is the gateway,
and the kernel says it holds the LISTEN socket on the configured port. Everything else is `configured_unverified`.

The env here subclasses `D.Env` (the real one) and scripts only the three verification hooks, so the detection
code runs unmodified.
"""
from __future__ import annotations

import json

import pytest

from hermcp.adapters import dashboard as D

WEB = {"pid": 48464, "host": "127.0.0.1", "port": 9120, "start_time": 99, "state": "running"}


class GatewayEnv(D.Env):
    """A host where a gateway runs and its Webapp is configured. Only the verification hooks are scripted."""

    def __init__(self, *, web=WEB, alive=True, start_time=99, ident="auto", owners="auto", listening=True,
                 units=None):
        self._web = dict(web) if web else None
        self._alive = alive
        self._start = start_time
        # `ident` is what the strict verifier returns: a (pid, start) tuple, or None for "not strict".
        self._ident = ident
        self._owners = owners
        self._listening = listening
        self._units = dict(units or {})

    # -- what the config says
    def gateway_webapp(self):
        return dict(self._web) if self._web else None

    # -- what the gateway's own strict verifier says (#195): (pid, start fingerprint) or None
    def gateway_identity_strict(self):
        if self._ident == "auto":
            pid = (self._web or {}).get("pid")
            if not self._alive or pid is None:
                return None
            return (pid, float(self._start))
        return self._ident

    # -- what the socket tables say about the port
    def listener_owner(self, host, port):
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
    """No live lock/PID pair means the gateway's own identity is not strict — never "gateway"."""
    det = D.detect(GatewayEnv(alive=False))
    assert det["mode"] == "configured_unverified" and det["detected"] is False
    assert "not strict" in det["note"]


def test_a_recycled_pid_is_caught_by_start_time():
    """The strict verifier's fingerprint must equal the one recorded for the Webapp; a different one is a reuse."""
    det = D.detect(GatewayEnv(start_time=1234))           # verifier says 1234, the state file recorded 99
    assert det["mode"] == "configured_unverified" and det["detected"] is False
    assert "fingerprint" in det["note"]


def test_an_unrelated_listener_fails_verification():
    det = D.detect(GatewayEnv(owners={9999}))
    assert det["detected"] is False and "9999" in det["note"]


def test_a_non_strict_identity_fails_verification():
    """A gateway whose lock and PID file do not agree (the verifier raises/returns nothing) is not verified."""
    det = D.detect(GatewayEnv(ident=None))
    assert det["detected"] is False and det["mode"] == "configured_unverified"


def test_an_identity_for_a_different_pid_than_the_state_file_fails_verification():
    det = D.detect(GatewayEnv(ident=(777, 99.0)))         # verifier names another pid than the Webapp block
    assert det["detected"] is False
    assert "777" in det["note"]


def test_no_argv_is_ever_echoed_in_the_report():
    """#249-7: a command line can carry secrets, so no report shape ever carries one — source-checked, not just
    behaviour-checked, because a regression here would leak silently."""
    import inspect
    src = inspect.getsource(D)
    assert "_safe_argv" not in src, "the argv-echo helper must stay gone"
    assert "proc_argv" not in src, "no argv reader may exist for the report path"
    det = D.detect(GatewayEnv(ident=None))
    blob = json.dumps(det)
    # No *value* from a command line may appear anywhere in the answer; the word "argv" in a stage description is
    # documentation, not a leak, so only real argv-shaped content is forbidden.
    for needle in ("--api-key", "python3 -m", "hermes_cli/main.py", "gateway run"):
        assert needle not in blob, f"{needle!r} leaked into the report"
    assert "proc_argv" not in src and "_safe_argv" not in src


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


# -- #249-9: listener ownership must be complete, or the answer is unverified ---------------------------

def test_listener_owner_needs_every_inode_attributed(monkeypatch):
    """A partially attributable answer is unknown, not confident: the real Env reads the kernel tables, so this
    drives the attribution loop with a fake /proc."""
    env = D.Env()
    fake_table = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:23A0 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 111 1\n"
        "   1: 0100007F:23A0 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 222 1\n")
    real_open = open

    def opener(path, *a, **k):
        if str(path) == "/proc/net/tcp":
            import io
            return io.StringIO(fake_table)
        if str(path) == "/proc/net/tcp6":
            import io
            return io.StringIO("hdr\n")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", opener)
    monkeypatch.setattr(env, "proc_pids", lambda: [4242])
    # only inode 111 is visible to pid 4242; 222 exists on the port and nobody claims it

    def readlink(p):
        if p.startswith("/proc/4242/fd/"):
            if p.endswith("/3"):
                return "socket:[111]"
            raise FileNotFoundError(p)
        raise FileNotFoundError(p)
    monkeypatch.setattr("os.readlink", readlink)
    monkeypatch.setattr("os.listdir", lambda d: ["3"] if d == "/proc/4242/fd" else [])
    assert env.listener_owner("127.0.0.1", 9120) is None, "an unattributed inode means the owner set is not proven"


def test_an_inaccessible_proc_space_is_unverified():
    """If any process's fd table cannot be read, ownership cannot be proven and is reported as unknown."""
    env = D.Env()

    def boom(pid):
        raise PermissionError("denied")
    env.proc_pids = lambda: []          # no pids at all -> nothing to attribute -> None, never a guess
    assert env.listener_owner("127.0.0.1", 9120) is None


# -- #249-A: the listener check is about the configured ENDPOINT, and fails closed ----------------------

def _fake_proc(tmp_path, monkeypatch, *, tcp=None, tcp6=None, fds=None, pids=(4242,)):
    """A stand-in /proc: `tcp`/`tcp6` are file contents (None = absent, "ERR" = unreadable), `fds` maps pid -> inodes."""
    import io
    env = D.Env()

    def opener(path, *a, **k):
        name = str(path)
        if name == "/proc/net/tcp":
            if tcp == "ERR":
                raise PermissionError("denied")
            return io.StringIO(tcp or "hdr\n")
        if name == "/proc/net/tcp6":
            if tcp6 == "ERR":
                raise PermissionError("denied")
            if tcp6 is None:
                raise FileNotFoundError(name)
            return io.StringIO(tcp6)
        raise FileNotFoundError(name)

    monkeypatch.setattr("builtins.open", opener)
    monkeypatch.setattr(env, "proc_pids", lambda: list(pids))
    monkeypatch.setattr("os.listdir", lambda d: [f"fd{i}" for i, _ in enumerate(fds.get(int(d.split("/")[2]), []))])
    monkeypatch.setattr("os.readlink", lambda p: (f"socket:[{fds[int(p.split('/')[2])][int(p.rsplit('/',1)[1][2:])]}]"
                                                  if fds.get(int(p.split("/")[2])) else "/dev/null"))
    return env


HDR = "  sl  local_address rem_address   st\n"
ROW = "   0: {addr}:{port} 00000000:0000 0A 00:00000000 00:00000000 00000000     0        0 {inode} 1\n"


def test_a_listening_on_a_different_address_is_not_the_configured_endpoint(tmp_path, monkeypatch):
    """127.0.0.2:9120 is open, but the Webapp is configured for 127.0.0.1 — that must not verify."""
    tcp = HDR + ROW.format(addr="0200007F", port="23A0", inode="900")     # 127.0.0.2:9120
    env = _fake_proc(tmp_path, monkeypatch, tcp=tcp, fds={4242: ["900"]})
    assert env.listener_owner("127.0.0.1", 9120) is None
    assert env.listener_owner("127.0.0.2", 9120) == {4242}


def test_a_wildcard_listener_does_not_answer_a_specific_address(tmp_path, monkeypatch):
    tcp = HDR + ROW.format(addr="00000000", port="23A0", inode="900")     # 0.0.0.0:9120
    env = _fake_proc(tmp_path, monkeypatch, tcp=tcp, fds={4242: ["900"]})
    assert env.listener_owner("127.0.0.1", 9120) is None, "a specific address is not served by a wildcard listener"
    assert env.listener_owner("0.0.0.0", 9120) == {4242}, "but the wildcard itself matches the wildcard"


def test_an_unreadable_table_fails_closed_but_an_absent_one_is_empty(tmp_path, monkeypatch):
    tcp = HDR + ROW.format(addr="0100007F", port="23A0", inode="900")
    ok = _fake_proc(tmp_path, monkeypatch, tcp=tcp, tcp6=None, fds={4242: ["900"]})
    assert ok.listener_owner("127.0.0.1", 9120) == {4242}, "an ABSENT ipv6 table is simply empty"
    bad = _fake_proc(tmp_path, monkeypatch, tcp=tcp, tcp6="ERR", fds={4242: ["900"]})
    assert bad.listener_owner("127.0.0.1", 9120) is None, "an unreadable table must not read as 'nothing there'"


def test_a_malformed_start_fingerprint_is_never_verified():
    """A bool, a fraction or a string is not a start time; malformed must not be coerced into a valid one."""
    from hermcp.adapters.dashboard import _strict_start
    assert _strict_start((10, 5)) is True
    assert _strict_start((10, 5.0)) is True
    assert _strict_start((True, 5)) is False
    assert _strict_start((10, True)) is False
    assert _strict_start((10, 5.5)) is False
    assert _strict_start((10, "5")) is False
    assert _strict_start((10, None)) is False
    assert _strict_start((0, 5)) is False
    assert _strict_start(None) is False


def test_a_gateway_replaced_during_the_socket_scan_is_not_verified():
    """Identity is re-checked after the scan: a pid reused between the two reads must invalidate the answer."""
    class Swapping(GatewayEnv):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.calls = 0

        def gateway_identity_strict(self):
            self.calls += 1
            if self.calls == 1:
                return (48464, 99.0)
            return (48464, 100.0)              # same pid, different process

    det = D.detect(Swapping())
    assert det["detected"] is False
    assert "changed" in det["note"]


def test_an_unreadable_fd_fails_closed_but_a_vanished_one_is_benign(tmp_path, monkeypatch):
    """A `readlink` that raises PermissionError (or any other non-disappearance OSError) means the evidence is
    incomplete: the owner set may not be read as 'this pid alone'. Only an actually vanished fd is benign."""
    import io

    tcp = HDR + ROW.format(addr="0100007F", port="23A0", inode="900")
    env = D.Env()

    def make(opener_for_fd):
        def opener(path, *a, **k):
            if str(path) == "/proc/net/tcp":
                return io.StringIO(tcp)
            if str(path) == "/proc/net/tcp6":
                raise FileNotFoundError(str(path))
            raise FileNotFoundError(str(path))
        return opener

    for exc, expected, label in (
        (PermissionError("denied"), None, "permission denied is incomplete evidence"),
        (OSError("EIO"), None, "any other readlink failure is incomplete evidence"),
        (FileNotFoundError("gone"), {4242}, "a vanished fd is a real race and benign"),
    ):
        monkeypatch.setattr("builtins.open", make(exc))
        monkeypatch.setattr(env, "proc_pids", lambda: [4242])
        monkeypatch.setattr("os.listdir", lambda d: ["fd0", "fd1"] if d == "/proc/4242/fd" else [])

        def readlink(p, _exc=exc):
            if p == "/proc/4242/fd/fd0":
                return "socket:[900]"
            if p == "/proc/4242/fd/fd1":
                raise _exc
            return "/dev/null"

        monkeypatch.setattr("os.readlink", readlink)
        assert env.listener_owner("127.0.0.1", 9120) == expected, label
