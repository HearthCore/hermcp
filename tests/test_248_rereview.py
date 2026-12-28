"""Corrections from the #248 re-review: the crash signal beside (not inside) health, the append race on the
tail read, the enforced window, the one canonical cron predicate, and the workboard's missing-source and
scope behaviour. One test per numbered finding, named after it."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

import pytest

from hermcp.adapters import plugin_hosts
from hermcp.adapters.overview import cron_currently_failing, cron_will_run_again

from test_approval_requests import make  # noqa: F401 - fixture

EXIT = "exited (the plugin host for this profile exited (code 1); Hermes restarts it)"
DIED = "died 4 times in 600s; not restarting it again (plugins: x)"


def _line(where, seconds_ago, what=EXIT):
    at = datetime.fromtimestamp(time.time() - seconds_ago).strftime("%Y-%m-%d %H:%M:%S")
    return f"{at},123 WARNING hermes_cli.plugins: Plugin host for {where} {what}\n"


def _home(home, *profiles):
    for p in profiles:
        (home / "profiles" / p).mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(exist_ok=True)
    return home / "logs" / "errors.log"


# -- #248-3: a line written during the read is not lost and never half-parsed ---------------------------

def test_f3_a_line_appended_during_the_read_is_picked_up(home, monkeypatch):
    """The open file sets the snapshot boundary, including writes that precede that boundary."""
    log = _home(home, "developer")
    dev = home / "profiles" / "developer"
    log.write_text(_line(dev, 5) + _line(dev, 5))

    real_open = open
    calls = {"n": 0}

    def growing_open(path, *a, **k):
        fh = real_open(path, *a, **k)
        if str(path) == str(log) and calls["n"] == 0:
            calls["n"] += 1
            # a writer appends the third exit while the reader is working
            with real_open(log, "a") as add:
                add.write(_line(dev, 4))
        return fh

    monkeypatch.setattr("builtins.open", growing_open)
    got = plugin_hosts.crashing(["developer"])
    monkeypatch.undo()
    assert got == ["developer"], "the line appended during the read must count (3 exits total)"


def test_f3_a_torn_trailing_line_is_never_half_parsed(home):
    """A writer's unfinished line has no newline yet; parsing it would either miss it or read a partial text."""
    log = _home(home, "developer")
    dev = home / "profiles" / "developer"
    log.write_text(_line(dev, 5) + _line(dev, 5) + _line(dev, 5)[:25])      # third line cut mid-way
    assert plugin_hosts.observe(["developer"]) == {"crashing": [], "evidence": "partial"}


def test_tail_has_a_fixed_read_budget_and_discards_torn_first_line(home, monkeypatch):
    log = _home(home, "developer")
    dev = home / "profiles" / "developer"
    false_positive = _line(dev, 4, DIED)
    remainder = false_positive + _line(dev, 3) * 2
    # At the read boundary a matching message is actually the suffix of an unrelated long line.
    log.write_text("x" * plugin_hosts.TAIL_BYTES + remainder + "z" * (plugin_hosts.TAIL_BYTES - len(remainder)))
    real_open = open
    reads = []

    class Growing:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def fileno(self):
            return self.fh.fileno()

        def seek(self, offset):
            return self.fh.seek(offset)

        def read(self, size=-1):
            reads.append(size)
            assert 0 <= size <= plugin_hosts.TAIL_BYTES
            with real_open(log, "ab") as writer:
                writer.write(b"\n" + _line(dev, 1, DIED).encode())
            return self.fh.read(size)

    monkeypatch.setattr("builtins.open", lambda path, *a, **kw: Growing(real_open(path, *a, **kw)))
    assert plugin_hosts.observe(["developer"]) == {"crashing": [], "evidence": "partial"}
    assert reads == [512 * 1024]


def test_f3_a_truncated_log_does_not_mix_two_generations(home):
    log = _home(home, "developer")
    dev = home / "profiles" / "developer"
    log.write_text("".join(_line(dev, 5) for _ in range(3)))
    plugin_hosts.crashing(["developer"])                      # warm any state
    log.write_text(_line(dev, 5))                             # rotated/truncated: only one exit now
    assert plugin_hosts.crashing(["developer"]) == []


# -- #248-4: the window is [now-600, now], both bounds enforced -----------------------------------------

def test_f4_the_window_has_a_both_ended_bound(home):
    log = _home(home, "developer")
    dev = home / "profiles" / "developer"
    log.write_text("".join(_line(dev, 601) for _ in range(5)))
    assert plugin_hosts.crashing(["developer"]) == [], "older than the window: never counted"
    log.write_text("".join(_line(dev, 599) for _ in range(3)))
    assert plugin_hosts.crashing(["developer"]) == ["developer"], "inside the window: counted"
    log.write_text("".join(_line(dev, -120) for _ in range(5)))   # two minutes in the future
    assert plugin_hosts.crashing(["developer"]) == [], "the upper bound is enforced too"


# -- #248-5: the regression cases stay intact -----------------------------------------------------------

def test_f5_down_ignored_and_foreign_scope(make, home):  # noqa: F811
    """`down` stays down, an ignored profile is never named, and a foreign profile never leaks to a key."""
    _home(home, "other")
    (home / "gateway_state.json").write_text(json.dumps(
        {"gateway_state": "stopped", "pid": None, "platforms": {}, "served_profiles": ["default", "other"]}))
    (home / "logs" / "errors.log").write_text("".join(_line(home / "profiles" / "other", 2) for _ in range(3)))
    app = make()
    _, admin = app.key("boss", access="admin")
    assert app.mcp(admin, "ledger", {})["result"]["verdict"] == "down", "a worse state stays worse"

    _, mine = app.key("mine", access="read", profiles=["default"])
    gw = app.mcp(mine, "gateway", {})["result"]
    assert "plugin_hosts" not in gw, "a foreign profile must not appear in the key's answer"


def test_f5_an_ignored_profile_is_not_reported(make, home, monkeypatch):  # noqa: F811
    """An ignored profile never reaches `plugin_hosts`, and the ignore list is applied by the caller: the
    gateway answer for a key that could see every profile must not name it."""
    _home(home, "ignored-one", "kept")
    monkeypatch.setenv("HERMCP_PROFILES_IGNORE", "ignored-one")
    (home / "gateway_state.json").write_text(json.dumps(
        {"gateway_state": "running", "pid": os.getpid(), "platforms": {},
         "served_profiles": ["default", "ignored-one", "kept"]}))
    (home / "logs" / "errors.log").write_text(
        "".join(_line(home / "profiles" / "ignored-one", 2) for _ in range(5))
        + "".join(_line(home / "profiles" / "kept", 2) for _ in range(5)))
    app = make()
    _, admin = app.key("boss", access="admin")
    gw = app.mcp(admin, "gateway", {})["result"]
    assert gw["plugin_hosts"]["crashing"] == ["kept"], "the ignored profile must be filtered out, the other kept"


# -- #248-6: one canonical predicate, consistent everywhere --------------------------------------------

@pytest.mark.parametrize("job,will_run,failing", [
    ({"enabled": True, "state": "scheduled", "last_status": "error"}, True, True),
    ({"enabled": True, "state": "paused", "last_status": "error"}, False, False),
    ({"enabled": False, "state": "paused", "last_status": "error"}, False, False),
    ({"enabled": False, "state": "completed", "last_status": "error"}, False, False),
    ({"enabled": True, "state": "completed", "last_status": "error"}, False, False),
    ({"enabled": False, "state": "running", "last_status": "error"}, False, False),   # drift
    ({"enabled": True, "last_status": "error"}, True, True),
    ({"enabled": False, "last_status": "error"}, False, False),
    ({"enabled": True, "state": "scheduled", "last_status": "ok"}, True, False),
])
def test_f6_the_canonical_predicate(job, will_run, failing):
    assert cron_will_run_again(job) is will_run
    assert cron_currently_failing(job) is failing


def test_f6_the_same_predicate_drives_ledger_workboard_and_cron_list(make, home):  # noqa: F811
    """The three surfaces must agree. One scheduled+failed job is a failure everywhere; the paused, completed and
    disabled ones are not failures anywhere — but they still appear with `include=all` (history stays visible)."""
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
        {"id": "a", "name": "live-failed", "state": "scheduled", "enabled": True, "last_status": "error", "last_error": "boom"},
        {"id": "b", "name": "paused-failed", "state": "paused", "enabled": False, "last_status": "error"},
        {"id": "c", "name": "completed-failed", "state": "completed", "enabled": False, "last_status": "error"},
        {"id": "d", "name": "drift-failed", "state": "scheduled", "enabled": False, "last_status": "error"},
        {"id": "e", "name": "running", "state": "running", "enabled": True, "last_status": "ok"},
    ]}))
    app = make()
    _, token = app.key(access="read")

    assert {"kind": "failed_cron", "count": 1} in app.mcp(token, "ledger", {})["result"]["attention"]
    board = app.mcp(token, "workboard", {})["result"]
    assert [j["name"] for j in board["failed_cron"]] == ["live-failed"]

    summary = app.mcp(token, "cron_list", {"view": "summary"})["result"]
    assert [j["name"] for j in summary["failing"]] == ["live-failed"]
    overview = app.mcp(token, "orchestration_overview", {})["result"]["cron"]["default"]
    assert overview["active"] == 2 and overview["failing_historical"] == 4
    # history is still visible when asked for it
    every = app.mcp(token, "cron_list", {"include": "all", "view": "list"})["result"]
    names = {r["name"] for r in every.get("jobs", every.get("entries", []))}
    assert {"paused-failed", "completed-failed", "drift-failed"} <= names


# -- #248-7: the real states, not only the two that were convenient ------------------------------------

def test_f7_real_active_paused_disabled_completed(make, home):  # noqa: F811
    """Four jobs in the four real states, asserting the counter and the list in one go."""
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
        {"id": "1", "name": "active", "state": "scheduled", "enabled": True, "last_status": "ok"},
        {"id": "2", "name": "paused", "state": "paused", "enabled": False, "last_status": "ok"},
        {"id": "3", "name": "disabled", "enabled": False, "last_status": "ok"},
        {"id": "4", "name": "completed", "state": "completed", "enabled": False, "last_status": "ok"},
    ]}))
    app = make()
    _, token = app.key(access="read")
    summary = app.mcp(token, "cron_list", {"view": "summary"})["result"]
    assert summary["active"] == 1
    assert summary["failing"] == []


# -- #248-8: workboard scopes, deny_tools, ignored profiles, missing source ----------------------------

def test_f8_deny_tools_removes_the_section_instead_of_leaking(make, home):  # noqa: F811
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
        {"id": "a", "name": "boom", "state": "scheduled", "enabled": True, "last_status": "error", "last_error": "x"}]}))
    app = make()
    _, token = app.key(access="read", deny_tools=["cron_list"])
    board = app.mcp(token, "workboard", {})["result"]
    assert "failed_cron" not in board and "failed_cron" in board["hidden"]


def test_f8_a_failed_cron_summary_is_a_missing_source_not_a_silent_null(make, home, monkeypatch):  # noqa: F811
    from hermcp.adapters import overview as OV
    (home / "cron").mkdir(exist_ok=True)

    def boom(profile):
        raise OSError("jobs.json unreadable")

    monkeypatch.setattr(OV, "cron_summary", boom)
    app = make()
    _, token = app.key(access="read")
    board = app.mcp(token, "workboard", {})["result"]
    # A source that could not be read is named in `errors`, never presented as an empty successful section.
    assert board.get("errors", {}).get("failed_cron") == "_cron_failures" or "failed_cron" in board.get("errors", {}), \
        f"a failed read must be named, not silently null: errors={board.get('errors')}"
    assert board.get("failed_cron") in (None, [])


def test_workboard_reports_returned_errors_and_distinguishes_empty_sources(make, home):  # noqa: F811
    (home / "cron").mkdir()
    store = home / "cron" / "jobs.json"
    app = make()
    _, token = app.key(access="read")
    for text in ("not JSON", '{"jobs": {}}', '{"jobs": [null]}', '{"jobs": [{"state": []}]}'):
        store.write_text(text)
        failed = app.mcp(token, "workboard", {})["result"]
        assert failed["failed_cron"] == [] and failed["errors"]["failed_cron"] == "source_error"

    store.unlink()
    missing = app.mcp(token, "workboard", {})["result"]
    assert missing["failed_cron"] == [] and "failed_cron" not in missing.get("errors", {})
    store.write_text('{"jobs": []}')
    empty = app.mcp(token, "workboard", {})["result"]
    assert empty["failed_cron"] == [] and "failed_cron" not in empty.get("errors", {})


@pytest.mark.parametrize("failure", ["stat", "read", "nonregular"])
def test_workboard_reports_unreadable_cron_store(make, home, monkeypatch, failure):  # noqa: F811
    from pathlib import Path
    (home / "cron").mkdir()
    store = home / "cron" / "jobs.json"
    app = make()
    _, token = app.key(access="read")
    if failure == "nonregular":
        store.mkdir()
    else:
        store.write_text('{"jobs": []}')
        operation = "stat" if failure == "stat" else "read_text"
        original = getattr(Path, operation)

        def unavailable(path, *args, **kwargs):
            if path == store:
                raise PermissionError("test store is inaccessible")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, operation, unavailable)
    out = app.mcp(token, "workboard", {})["result"]
    assert out["failed_cron"] == [] and out["errors"]["failed_cron"] == "source_error"


def test_f8_a_profile_restricted_key_never_sees_another_profiles_cron(make, home):  # noqa: F811
    for p in ("mine", "other"):
        (home / "profiles" / p / "cron").mkdir(parents=True, exist_ok=True)
        (home / "profiles" / p / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": p, "name": f"{p}-job", "state": "scheduled", "enabled": True, "last_status": "error"}]}))
    app = make()
    _, token = app.key(access="read", profiles=["mine"])
    board = app.mcp(token, "workboard", {})["result"]
    assert [j["profile"] for j in board.get("failed_cron", [])] == ["mine"]


# -- #248-9: the per-key `last_used` survives a fresh KeyStore -----------------------------------------

def test_f9_last_used_is_persisted_per_key(tmp_path):
    from hermcp.keys import KeyStore
    from hermcp.scopes import Scopes
    store = KeyStore(tmp_path / "keys.json")
    a, ta = store.create("a", Scopes(access="read"))
    b, tb = store.create("b", Scopes(access="read"))
    store.authenticate(ta)
    store.touch(b.id)                     # the OAuth path
    fresh = KeyStore(tmp_path / "keys.json")
    assert fresh.get(a.id).last_used and fresh.get(b.id).last_used, "both survive a fresh store"
