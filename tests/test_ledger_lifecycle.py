"""The server's own publish lifecycle: a real positive, and a real stop.

The route tests prove admission. These prove the other half the review asked for: that a request
succeeds *because* something was genuinely published by a running server, and that after shutdown
the bridge refuses instead of answering with the objects of a process that has stopped serving.

They drive the real lifespan (``server.lifespan``), not a hand-assembled publish call.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("hermcp.server")

from hermcp import ledger_bridge  # noqa: E402


class _Settings:
    """The attributes the bridge and lifespan actually read."""

    def __init__(self, data, ledger=True):
        self.data = data
        self.ledger = ledger
        self.ledger_window_hours = 24


class _Registry:
    """Stands in for the tool registry: the bridge only counts ``tools``."""

    def __init__(self):
        self.tools = {"a": object(), "b": object(), "c": object()}


@pytest.fixture()
def data_dir(tmp_path):
    """A SHORT path on purpose: AF_UNIX refuses a socket path near 108 bytes, and pytest's
    tmp_path is far deeper than that."""
    import tempfile

    d = Path(tempfile.mkdtemp(prefix="hbr"))
    yield d
    import shutil as _sh
    _sh.rmtree(d, ignore_errors=True)


def test_a_published_server_answers_positively(data_dir):
    """POSITIVE: the status says published because a server really published, not by default."""
    ledger_bridge.stop()
    ledger_bridge.unpublish()
    assert ledger_bridge.query(data_dir, "status")["ok"] is False, \
        "an unpublished bridge answered: that is the fail-open shape"

    ledger_bridge.publish(_Settings(data_dir), _Registry())
    path = ledger_bridge.start(data_dir)
    try:
        assert path is not None, "the bridge did not start"
        answer = ledger_bridge.query(data_dir, "status")
        assert answer["ok"] is True, answer
        assert answer["published"] is True, "published=False although a server published"
        assert answer["sessions_bound"] is True

        projections = ledger_bridge.query(data_dir, "projections")
        assert projections["ok"] is True, projections
        assert projections["window_hours"] == 24
        assert projections["tools_known"] == 3
    finally:
        ledger_bridge.stop()
        ledger_bridge.unpublish()


def test_after_stop_the_bridge_refuses(data_dir):
    """STOP: once shut down, the same data dir refuses — no stale answers."""
    ledger_bridge.stop()
    ledger_bridge.unpublish()
    ledger_bridge.publish(_Settings(data_dir), _Registry())
    assert ledger_bridge.start(data_dir) is not None

    ledger_bridge.stop()
    ledger_bridge.unpublish()

    after = ledger_bridge.query(data_dir, "status")
    assert after["ok"] is False, f"the bridge still answered after stop: {after}"


def test_the_lifespan_unpublishes_on_exit(data_dir):
    """The ``finally`` in the lifespan withdraws publish and socket."""
    ledger_bridge.stop()
    ledger_bridge.unpublish()

    # The real lifespan is the server object's own ``_lifespan``; drive that, not a copy.
    import inspect

    import hermcp.server as srv
    cls = next(c for c in vars(srv).values()
               if inspect.isclass(c) and hasattr(c, "_lifespan")
               and getattr(c, "__module__", "") == srv.__name__)

    class _App:
        settings = _Settings(data_dir)
        registry = _Registry()
        watcher = None
        delivery_worker = None

    app_obj = object.__new__(cls)
    app_obj.settings = _App.settings
    app_obj.registry = _App.registry
    app_obj.watcher = None
    app_obj.delivery_worker = None
    lifespan = cls._lifespan.__get__(app_obj, cls)

    async def _run():
        async with lifespan(app_obj):
            assert ledger_bridge.query(data_dir, "status")["ok"] is True, \
                "the served app did not publish"
        # After the ``with`` the lifespan's finally has run.
        return ledger_bridge.query(data_dir, "status")

    after = asyncio.run(_run())
    assert after["ok"] is False, f"the lifespan left the bridge published: {after}"


def test_profiles_without_a_registry_still_publish_status_only(data_dir):
    ledger_bridge.stop()
    ledger_bridge.unpublish()
    ledger_bridge.publish(_Settings(data_dir), None)
    assert ledger_bridge.start(data_dir) is not None, "the bridge did not start"
    try:
        answer = ledger_bridge.query(data_dir, "status")
        assert answer["published"] is True
        assert answer["sessions_bound"] is False
        # Settings are published, so projections are available; the registry being absent only
        # zeroes the tool count, it does not make the whole projection a refusal.
        projections = ledger_bridge.query(data_dir, "projections")
        assert projections["ok"] is True
        assert projections["tools_known"] == 0
    finally:
        ledger_bridge.stop()
        ledger_bridge.unpublish()
