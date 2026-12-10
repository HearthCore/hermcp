"""The Ledger page's reads are charged to the key that asked (follow-up to #109, finding F1).

Before this, the page's builders called the registry without a limiter: one page load made about ten
free reads, so a key that looped on ``/ledger`` could spend any number of calls per minute without its
window noticing. These tests hold down the five properties of the fix:

- a page load spends the asking key's budget, once per read it makes;
- a payload from the 8 s page cache costs nothing, because nothing runs;
- over the ceiling the page answers one clear ``429`` notice instead of a half-filled payload, and the
  browser script renders it as the budget notice (``tests/test_ledger_js.mjs`` holds the wording);
- ``/ledger`` and ``/mcp`` draw from the *same* window for the same key;
- with ``HERMCP_LEDGER_VIEW_KEY`` set, the caller pays — never the view key.
"""
from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from hermcp.app import create_app
from hermcp.keys import Scopes
from hermcp.ratelimit import RETRY_AFTER_CAP_S
from hermcp.settings import load_settings


class Clock:
    """A monotonic clock the test moves by hand: the window is a minute, sleeping through it is not."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def make(home, **env):
    """A page-serving app, a read key and a hand-driven clock in front of its limiter."""
    base = {"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1",
            "HERMCP_LEDGER": "1", "HERMCP_LEDGER_AUTH": "key"}
    base.update(env)
    app = create_app(load_settings(base))
    clock = Clock()
    app.ratelimit.clock = clock            # the limiter reads `self.clock()` on every check
    client = TestClient(app.app)
    rec, token = app.keystore.create("page", Scopes(access="read", profiles=["*"]))
    return app, client, rec, token, clock


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def overview(client, token):
    return client.get("/ledger/overview", headers=auth(token))


def tools_call(client, token, tool, /, **args):
    """One ``tools/call`` through the real dispatch, like a client would make it."""
    r = client.post("/mcp", headers=auth(token),
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": args}})
    res = r.json()["result"]
    return r, res, json.loads(res["content"][0]["text"])


# --------------------------------------------------------------------------- the page pays
def test_a_page_load_spends_the_asking_keys_budget(home):
    app, c, rec, token, _clock = make(home, HERMCP_LEDGER_CACHE_TTL="0")
    assert app.ratelimit.spent(rec.id) == 0

    r = overview(c, token)
    assert r.status_code == 200 and "sections" in r.json()
    first = app.ratelimit.spent(rec.id)
    assert first >= 5                       # one page is several reads, and each of them is billed
    assert app.ratelimit.spent("some-other-key") == 0     # … on this key only

    assert overview(c, token).status_code == 200
    assert app.ratelimit.spent(rec.id) > first            # no second load is free


def test_a_cached_payload_costs_nothing(home):
    app, c, rec, token, _clock = make(home)                # the 8 s page cache is on by default
    assert overview(c, token).status_code == 200
    after_first = app.ratelimit.spent(rec.id)
    assert after_first >= 5

    assert overview(c, token).status_code == 200           # served from the cache
    assert app.ratelimit.spent(rec.id) == after_first      # nothing ran, so nothing is charged


def test_the_page_shell_itself_is_free(home):
    """The HTML shell only resolves cookies and the view key; it reads no tool, so it costs nothing."""
    app, c, rec, token, _clock = make(home, HERMCP_LEDGER_CACHE_TTL="0")
    assert c.get("/ledger", headers=auth(token)).status_code == 200
    assert app.ratelimit.spent(rec.id) == 0


def test_the_list_and_peek_endpoints_are_charged_too(home):
    app, c, rec, token, _clock = make(home, HERMCP_LEDGER_CACHE_TTL="0")
    before = app.ratelimit.spent(rec.id)
    r = c.get("/ledger/api/list", params={"kind": "cron"}, headers=auth(token))
    assert r.status_code == 200
    assert app.ratelimit.spent(rec.id) > before


# --------------------------------------------------------------------------- over the ceiling
def test_over_the_budget_the_page_answers_one_clear_notice(home):
    app, c, rec, token, _clock = make(home, HERMCP_RATE_PER_MIN="3", HERMCP_RATE_READ_PER_MIN="0",
                                      HERMCP_LEDGER_CACHE_TTL="0")
    r = overview(c, token)
    assert r.status_code == 429
    body = r.json()
    assert body["error"] == "rate_limited"
    assert "limit reached" in body["message"]
    assert 1 <= body["retry_after"] <= RETRY_AFTER_CAP_S
    assert int(r.headers["Retry-After"]) == body["retry_after"]
    # Nothing of the half-built payload leaks out: an incomplete page would look like a complete one.
    assert "sections" not in body and "gateway" not in body and "errors" in body
    assert body["errors"] == {}


def test_a_refused_page_spends_no_further_budget(home):
    """The refusal is not billed again: after the 429 the key sits at its ceiling, not above it."""
    app, c, rec, token, _clock = make(home, HERMCP_RATE_PER_MIN="3", HERMCP_RATE_READ_PER_MIN="0",
                                      HERMCP_LEDGER_CACHE_TTL="0")
    assert overview(c, token).status_code == 429
    assert app.ratelimit.spent(rec.id) == 3
    assert overview(c, token).status_code == 429           # still refused, still not billed
    assert app.ratelimit.spent(rec.id) == 3


def test_the_page_and_mcp_share_one_window(home):
    app, c, rec, token, clock = make(home, HERMCP_RATE_PER_MIN="2", HERMCP_RATE_READ_PER_MIN="0",
                                     HERMCP_RATE_WRITE_PER_MIN="0", HERMCP_RATE_ADMIN_PER_MIN="0",
                                     HERMCP_LEDGER_CACHE_TTL="0")
    _r, res, body = tools_call(c, token, "status_version")
    assert not res["isError"] and body["ok"]
    assert app.ratelimit.spent(rec.id) == 1

    # the page's first read fills the window that /mcp just used, the second is refused
    assert overview(c, token).status_code == 429

    _r, res, body = tools_call(c, token, "status_version")   # … and the key's own tools see it too
    assert body["ok"] is False and body["error"]["code"] == "rate_limited"

    clock.tick(61.0)                                        # one window later the slots are back
    _r, res, body = tools_call(c, token, "status_version")
    assert not res["isError"] and body["ok"]


# --------------------------------------------------------------------------- who pays
def test_the_view_key_is_never_billed(home):
    """The page shows the view key's scope; the key that asked pays for it."""
    app, c, rec, token, _clock = make(home, HERMCP_LEDGER_CACHE_TTL="0")
    view, _ = app.keystore.create("viewer", Scopes(access="read", profiles=["*"]))
    app.settings.ledger_view_key = view.id

    assert overview(c, token).status_code == 200
    assert app.ratelimit.spent(rec.id) > 0
    assert app.ratelimit.spent(view.id) == 0


def test_the_page_principal_of_an_open_page_has_its_own_window(home):
    """``HERMCP_LEDGER_AUTH=none`` has no key: the page's own principal carries the window."""
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1",
                                    "HERMCP_LEDGER": "1", "HERMCP_LEDGER_AUTH": "none",
                                    "HERMCP_RATE_PER_MIN": "2", "HERMCP_RATE_READ_PER_MIN": "0",
                                    "HERMCP_LEDGER_CACHE_TTL": "0"}))
    app.ratelimit.clock = Clock()
    c = TestClient(app.app, client=("127.0.0.1", 51000))
    assert c.get("/ledger/overview").status_code == 429
    assert app.ratelimit.spent("ledger-page") == 2


@pytest.mark.parametrize("path", ["/ledger/overview", "/ledger/jobs", "/ledger/api/list",
                                 "/ledger/api/peek", "/ledger/api/gateway"])
def test_every_ledger_payload_route_is_charged(home, path):
    app, c, rec, token, _clock = make(home, HERMCP_LEDGER_CACHE_TTL="0")
    before = app.ratelimit.spent(rec.id)
    r = c.get(path, params={"kind": "sessions", "id": "local-abc"}, headers=auth(token))
    assert r.status_code in (200, 404)          # the payload may be empty; the reads still happened
    assert app.ratelimit.spent(rec.id) > before
