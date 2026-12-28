"""`tools_list` keeps a listing until the profile's config or plugins change (the CLI cold start is slow), with one
run in flight per key, a generation guard so a slow stale run cannot clobber a newer answer, and a bounded cache."""
from __future__ import annotations

import os
import threading
import time

import pytest

from hermcp.tools import tools_cfg


def _fake(monkeypatch, delay=0.0):
    calls: list[list[str]] = []

    def cli_text(argv, prof, timeout):
        calls.append(argv)
        if delay:
            time.sleep(delay)
        return f"run {len(calls)}"

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_FLIGHT", {}), ("_RUNNING", {})):
        monkeypatch.setattr(tools_cfg, name, value)
    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)
    return calls


def test_repeat_is_cached_until_config_changes(home, monkeypatch):
    calls = _fake(monkeypatch)
    assert tools_cfg._listing("default", "cli", False) == ("run 1", 0.0)
    assert tools_cfg._listing("default", "cli", False)[0] == "run 1" and len(calls) == 1
    assert tools_cfg._listing("default", "api_server", False)[0] == "run 2"
    cfg = home / "config.yaml"
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 1_000_000_000))
    assert tools_cfg._listing("default", "cli", False)[0] == "run 3"


def test_refresh_and_expiry_ask_again(home, monkeypatch):
    calls = _fake(monkeypatch)
    tools_cfg._listing("default", "cli", False)
    tools_cfg._listing("default", "cli", True)
    assert len(calls) == 2
    monkeypatch.setattr(tools_cfg, "LISTING_TTL", -1.0)
    tools_cfg._listing("default", "cli", False)
    assert len(calls) == 3


# -- #249-11: single flight, generation guard, stamp-before-and-after, bounded cache -------------------

def test_concurrent_callers_share_one_cli_run(home, monkeypatch):
    """Ten threads asking at once must not start ten cold CLI runs: one runs, the rest wait and read its result."""
    calls = _fake(monkeypatch, delay=0.25)
    out: list[str] = []
    start = threading.Barrier(10)

    def ask():
        start.wait()
        out.append(tools_cfg._listing("default", "cli", False)[0])

    threads = [threading.Thread(target=ask) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1, f"single flight expected, got {len(calls)} CLI runs"
    assert set(out) == {"run 1"}


def test_a_late_stale_run_cannot_overwrite_a_newer_answer(home, monkeypatch):
    """A slow run started before a newer one must be discarded, not published over it (generation guard)."""
    order: list[str] = []

    def cli_text(argv, prof, timeout):
        order.append("slow")
        time.sleep(0.30)                       # the slow, stale run
        return "STALE"

    _fake(monkeypatch)
    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)
    key = (str(tools_cfg.profile_home("default")), "cli")

    # Simulate: a slow flight started, then a newer flight took the key, then the slow one finishes and tries to
    # publish. Tokens are monotonic, so "older" is a plain comparison and can never collide with a later flight.
    with tools_cfg._LOCK:
        old_token, _old_ev = tools_cfg._begin(key)
        new_token, _new_ev = tools_cfg._begin(key)
    assert new_token > old_token
    tools_cfg._store(key, ("x",), "STALE", old_token)
    assert key not in tools_cfg._CACHE, "a superseded flight must not be published"
    tools_cfg._store(key, ("x",), "FRESH", new_token)
    assert tools_cfg._CACHE[key][2] == "FRESH", "the current flight publishes"


def test_a_config_change_during_the_run_is_not_cached(home, monkeypatch):
    """The stamp is taken before AND after: an answer produced while config changed must not be cached under the
    new stamp, or it would look fresh until the next change."""
    state = {"n": 0}
    cfg = home / "config.yaml"

    def cli_text(argv, prof, timeout):
        state["n"] += 1
        # a config write lands while the CLI runs
        os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 5_000_000_000))
        return f"run {state['n']}"

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_FLIGHT", {}), ("_RUNNING", {})):
        monkeypatch.setattr(tools_cfg, name, value)
    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)
    tools_cfg._listing("default", "cli", False)
    key = (str(tools_cfg.profile_home("default")), "cli")
    assert key not in tools_cfg._CACHE, "a run whose stamp moved must not be cached"


def test_the_cache_is_bounded_and_evicts_least_recently_used(home, monkeypatch):
    _fake(monkeypatch)
    monkeypatch.setattr(tools_cfg, "MAX_CACHE", 3)
    for i in range(5):
        tools_cfg._listing("default", f"p{i}", False)
    keys = [k[1] for k in tools_cfg._CACHE]
    assert len(keys) == 3, f"bounded to MAX_CACHE: {keys}"
    assert keys == ["p2", "p3", "p4"], f"the two oldest were evicted, in LRU order: {keys}"


def test_nested_change_is_documented_as_bounded_not_immediate(home, monkeypatch):
    """A change *inside* the watched plugins directory is not claimed to be seen instantly: it is caught when that
    directory's mtime moves (add/remove a plugin) and no later than the TTL — which is what the docstring says."""
    calls = _fake(monkeypatch)
    plugins = tools_cfg.profile_home("default") / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    nested = plugins / "some-plugin" / "manifest.yaml"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_text("a: 1\n")
    tools_cfg._listing("default", "cli", False)
    assert len(calls) == 1
    nested.write_text("a: 2\n")                        # nested content change
    tools_cfg._listing("default", "cli", False)
    assert len(calls) == 1, "a nested write is NOT claimed to invalidate immediately"
    os.utime(plugins, ns=(plugins.stat().st_atime_ns, plugins.stat().st_mtime_ns + 1_000_000_000))
    tools_cfg._listing("default", "cli", False)
    assert len(calls) == 2, "moving the watched directory does invalidate"


# -- #249-5: a waiter revalidates, and never substitutes cache for a failure ----------------------------------

def test_a_waiter_never_returns_a_stale_hit_after_a_config_change(home, monkeypatch):
    """A cache entry exists but its stamp is old. The waiter must run instead of handing the stale entry back."""
    calls = _fake(monkeypatch)
    key = (str(tools_cfg.profile_home("default")), "cli")
    with tools_cfg._LOCK:
        tools_cfg._CACHE[key] = (("OLD", 1), time.monotonic() - 5, "STALE")     # wrong stamp: not fresh
    text, _age = tools_cfg._listing("default", "cli", False)
    assert text.startswith("run "), f"a stale entry must not be returned: {text!r}"
    assert len(calls) == 1


def test_a_waiter_does_not_swallow_the_runner_error(home, monkeypatch):
    """If the run in flight fails to publish, the waiter runs for itself — and its own error propagates."""
    _fake(monkeypatch)

    def boom(argv, prof, timeout):
        raise RuntimeError("hermes CLI unavailable")

    monkeypatch.setattr(tools_cfg, "cli_text", boom)
    key = (str(tools_cfg.profile_home("default")), "cli")
    event = threading.Event()
    with tools_cfg._LOCK:
        tools_cfg._RUNNING[key] = event
        tools_cfg._FLIGHT[key] = 1
    threading.Timer(0.05, event.set).start()          # the run in flight finishes without publishing
    with pytest.raises(RuntimeError, match="CLI unavailable"):
        tools_cfg._listing("default", "cli", False)


def test_a_waiter_that_times_out_runs_for_itself(home, monkeypatch):
    calls = _fake(monkeypatch)
    monkeypatch.setattr(tools_cfg, "WAIT_S", 0.01)
    key = (str(tools_cfg.profile_home("default")), "cli")
    with tools_cfg._LOCK:
        tools_cfg._RUNNING[key] = threading.Event()    # never set
        tools_cfg._FLIGHT[key] = 1
    text, _ = tools_cfg._listing("default", "cli", False)
    assert text.startswith("run ") and len(calls) == 1


def test_the_flight_bookkeeping_is_fully_released(home, monkeypatch):
    """Bookkeeping is removed on completion: no key may stay registered, and tokens are never recycled (no ABA)."""
    _fake(monkeypatch)
    for i in range(40):
        tools_cfg._listing("default", f"p{i}", False)
    assert tools_cfg._FLIGHT == {}, f"flight rights left behind: {tools_cfg._FLIGHT}"
    assert tools_cfg._RUNNING == {}, f"waiters left registered: {tools_cfg._RUNNING}"
    tokens = [tools_cfg._begin(("k", "cli"))[0] for _ in range(3)]
    assert tokens == sorted(set(tokens)) and len(set(tokens)) == 3, f"tokens must be unique and monotonic: {tokens}"


def test_a_token_is_never_reissued_after_pruning(home, monkeypatch):
    """The ABA case: a flight that lost years ago must not be able to publish because its number came back."""
    _fake(monkeypatch)
    key = ("k", "cli")
    with tools_cfg._LOCK:
        first, ev = tools_cfg._begin(key)
        tools_cfg._RUNNING.pop(key, None)          # the flight died
        tools_cfg._release(key)                    # and its right was dropped
        later, ev2 = tools_cfg._begin(key)
    assert later > first, "a fresh flight must get a strictly higher token"
    tools_cfg._store(key, ("x",), "ZOMBIE", first)
    assert key not in tools_cfg._CACHE, "the dead flight's token must not publish"
    tools_cfg._store(key, ("x",), "CURRENT", later)
    assert tools_cfg._CACHE[key][2] == "CURRENT"


# -- #249-B: the CLI is never called while the lock is held --------------------------------------------

def test_the_cli_never_runs_while_the_lock_is_held(home, monkeypatch):
    """A 60 s cold start under the global lock would stall every other profile. The lock must be free while the CLI
    runs, from the first caller *and* from a waiter that takes over."""
    held_during_cli = []

    def cli_text(argv, prof, timeout):
        # Non-blocking acquire: if the lock is held right now, someone is calling the CLI under it.
        got = tools_cfg._LOCK.acquire(blocking=False)
        held_during_cli.append(not got)
        if got:
            tools_cfg._LOCK.release()
        return "listing"

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_FLIGHT", {}), ("_RUNNING", {})):
        monkeypatch.setattr(tools_cfg, name, value)
    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)
    tools_cfg._listing("default", "cli", False)          # first caller
    tools_cfg._listing("default", "api", False)          # another key
    assert held_during_cli == [False, False], f"the CLI ran under the lock: {held_during_cli}"


def test_a_waiter_taking_over_also_runs_the_cli_unlocked(home, monkeypatch):
    held = []

    def cli_text(argv, prof, timeout):
        got = tools_cfg._LOCK.acquire(blocking=False)
        held.append(not got)
        if got:
            tools_cfg._LOCK.release()
        return "listing"

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_FLIGHT", {}), ("_RUNNING", {})):
        monkeypatch.setattr(tools_cfg, name, value)
    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)
    monkeypatch.setattr(tools_cfg, "WAIT_S", 0.01)
    key = (str(tools_cfg.profile_home("default")), "cli")
    with tools_cfg._LOCK:
        tools_cfg._RUNNING[key] = threading.Event()      # dies without publishing
        tools_cfg._FLIGHT[key] = 1
    tools_cfg._listing("default", "cli", False)           # becomes a waiter, times out, takes over
    assert held == [False], f"the take-over ran the CLI under the lock: {held}"


def test_an_error_building_the_stamp_does_not_strand_a_waiter(home, monkeypatch):
    """If the initial stamp cannot be read, no flight is registered, so nobody can be left waiting on it."""
    _fake(monkeypatch)

    def boom(profile):
        raise OSError("profile unreadable")

    monkeypatch.setattr(tools_cfg, "_stamp", boom)
    text, age = tools_cfg._listing("default", "cli", False)
    assert text == "run 1" and age == 0.0, "the call still runs instead of waiting on a flight that never started"
    assert tools_cfg._RUNNING == {}, "no flight may be left registered"


def test_a_failing_flight_wakes_its_waiters(home, monkeypatch):
    """A flight that raises must still release its key and wake everyone waiting on it."""
    _fake(monkeypatch)
    started = threading.Event()

    def slow_boom(argv, prof, timeout):
        started.set()
        time.sleep(0.15)
        raise RuntimeError("cli died")

    monkeypatch.setattr(tools_cfg, "cli_text", slow_boom)
    errs = []

    def waiter():
        started.wait(2)
        try:
            tools_cfg._listing("default", "cli", False)
        except RuntimeError as exc:
            errs.append(str(exc))

    t = threading.Thread(target=waiter)
    t.start()
    with pytest.raises(RuntimeError):
        tools_cfg._listing("default", "cli", False)
    t.join(timeout=5)
    assert not t.is_alive(), "the waiter was stranded by a failing flight"
    assert errs and "cli died" in errs[0], "the waiter saw the failure, not a hang"


# -- #249 round 3 A: a superseded flight's cleanup must not touch the flight that replaced it -------------

def test_a_superseded_flight_cannot_pop_or_signal_the_one_that_replaced_it(home, monkeypatch):
    """A finishes LATE, after B took the key (what a refresh does to a slow run). A goes through its REAL cleanup.
    It must not remove B's registration, must not signal B's event, must not cancel B's flight — and must still
    wake its own waiters. Before the fix it popped and signalled B's event, stranded B's waiters for the whole
    timeout and let a third caller start while B was still live."""
    _fake(monkeypatch)
    key = (str(tools_cfg.profile_home("default")), "cli")
    a_started, release_a = threading.Event(), threading.Event()
    b_started, release_b = threading.Event(), threading.Event()
    ran = []

    def cli_text(argv, prof, timeout):
        ran.append(time.monotonic())
        if not a_started.is_set():
            a_started.set()
            release_a.wait(5)                       # A is the slow, superseded flight
            return "from a"
        b_started.set()
        release_b.wait(5)
        return "from b"

    monkeypatch.setattr(tools_cfg, "cli_text", cli_text)

    a = threading.Thread(target=lambda: tools_cfg._listing("default", "cli", True), daemon=True)
    a.start()
    assert a_started.wait(2)

    # B takes the key from A, exactly as a non-refresh caller does when it finds no fresh entry.
    with tools_cfg._LOCK:
        tok_a = tools_cfg._FLIGHT[key]
        ev_a = tools_cfg._RUNNING[key]
        tok_b, ev_b = tools_cfg._begin(key)
    assert tok_b > tok_a

    waiter = threading.Thread(target=lambda: ev_a.wait(5), daemon=True)
    waiter.start()

    release_a.set()                                 # A finishes last, into its real `finally`
    a.join(3)
    assert not a.is_alive(), "A never finished"

    assert tools_cfg._RUNNING[key] is ev_b, "A removed B's registration: a third caller could now start its own run"
    assert tools_cfg._FLIGHT[key] == tok_b, "A dropped B's publishing right"
    assert not ev_b.is_set(), "A signalled B's event: B's waiters would think B is done"
    waiter.join(2)
    assert not waiter.is_alive(), "A's own waiters were not released"

    release_b.set()                                 # B runs to completion
    with tools_cfg._LOCK:
        mine_b = tools_cfg._RUNNING.get(key) is ev_b
        if mine_b:
            tools_cfg._RUNNING.pop(key, None)
        if tools_cfg._FLIGHT.get(key) == tok_b:
            tools_cfg._release(key)
    if mine_b:
        ev_b.set()
    assert ev_b.is_set() and tools_cfg._RUNNING == {}
