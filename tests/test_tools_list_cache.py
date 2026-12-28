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

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_GEN", {}), ("_RUNNING", {})):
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

    # Simulate: a slow run started, then a newer run published, then the slow one finishes and tries to store.
    with tools_cfg._LOCK:
        tools_cfg._GEN[key] = 2                # generation 2 owns the key
    tools_cfg._store(key, ("x",), "FRESH", generation=1)
    assert key not in tools_cfg._CACHE, "a run of an older generation must not be published"
    tools_cfg._store(key, ("x",), "FRESH", generation=2)
    assert tools_cfg._CACHE[key][2] == "FRESH"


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

    for name, value in (("_CACHE", tools_cfg.OrderedDict()), ("_GEN", {}), ("_RUNNING", {})):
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
        tools_cfg._GEN[key] = 1
    threading.Timer(0.05, event.set).start()          # the run in flight finishes without publishing
    with pytest.raises(RuntimeError, match="CLI unavailable"):
        tools_cfg._listing("default", "cli", False)


def test_a_waiter_that_times_out_runs_for_itself(home, monkeypatch):
    calls = _fake(monkeypatch)
    monkeypatch.setattr(tools_cfg, "WAIT_S", 0.01)
    key = (str(tools_cfg.profile_home("default")), "cli")
    with tools_cfg._LOCK:
        tools_cfg._RUNNING[key] = threading.Event()    # never set
        tools_cfg._GEN[key] = 1
    text, _ = tools_cfg._listing("default", "cli", False)
    assert text.startswith("run ") and len(calls) == 1


def test_the_generation_bookkeeping_is_bounded(home, monkeypatch):
    _fake(monkeypatch)
    monkeypatch.setattr(tools_cfg, "MAX_CACHE", 4)
    for i in range(40):
        tools_cfg._listing("default", f"p{i}", False)
    assert len(tools_cfg._GEN) <= tools_cfg.MAX_CACHE * 4, f"_GEN grew to {len(tools_cfg._GEN)}"
    assert len(tools_cfg._RUNNING) == 0, "no run may stay registered after it finished"
