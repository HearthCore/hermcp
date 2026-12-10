"""Per-key call budget (#108): a sliding 60 s window per key, plus one window per access class.

The unit tests drive `RateLimiter` with a controllable clock — the window is a minute, so sleeping
through it is not an option. The HTTP tests go through the real dispatch (`tools/call`, `POST
/inbox`, `hermes_call`) and assert the two things a client sees: the `rate_limited` error with a
short `retry_after` on `tools/call` (HTTP 200, `isError`, the existing convention), and `429` with a
`Retry-After` header on the `/inbox` route.
"""
import json

import pytest
from starlette.testclient import TestClient

from hermcp.app import create_app
from hermcp.keys import Scopes
from hermcp.ratelimit import RETRY_AFTER_CAP_S, RateLimiter, RateLimited
from hermcp.settings import load_settings


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += seconds


def limiter(clock, **kw):
    """A limiter whose class layers are off unless the test asks for them."""
    kw.setdefault("read_per_min", 0)
    kw.setdefault("write_per_min", 0)
    kw.setdefault("admin_per_min", 0)
    return RateLimiter(clock=clock, **kw)


# --------------------------------------------------------------------------- the limiter itself
def test_under_the_limit_passes_and_over_it_is_refused():
    c = Clock()
    rl = limiter(c, per_min=2)
    rl.check("k1", "read", "inbox_list")
    rl.check("k1", "read", "inbox_list")
    with pytest.raises(RateLimited) as exc:
        rl.check("k1", "read", "inbox_list")
    assert "inbox_list limit reached (2/min per key)" in exc.value.message
    assert exc.value.retry_after >= 1


def test_the_window_refills_after_a_minute():
    c = Clock()
    rl = limiter(c, per_min=1)
    rl.check("k1", "read", "inbox_list")
    with pytest.raises(RateLimited):
        rl.check("k1", "read", "inbox_list")
    c.tick(1.0)
    with pytest.raises(RateLimited):        # 59 s later the first hit is still inside the window
        rl.check("k1", "read", "inbox_list")
    c.tick(60.0)
    rl.check("k1", "read", "inbox_list")    # and now the slot is free again


def test_the_budget_is_isolated_per_key():
    c = Clock()
    rl = limiter(c, per_min=1)
    rl.check("k1", "read", "inbox_list")
    with pytest.raises(RateLimited):
        rl.check("k1", "read", "inbox_list")
    rl.check("k2", "read", "inbox_list")    # a second key has its own window
    assert rl.limits() == {"all": 1, "read": 0, "write": 0, "admin": 0}


def test_class_windows_are_separate_from_the_overall_one():
    c = Clock()
    rl = RateLimiter(per_min=100, read_per_min=2, write_per_min=1, admin_per_min=1, clock=c)
    rl.check("k1", "read", "inbox_poll")
    rl.check("k1", "read", "inbox_poll")
    with pytest.raises(RateLimited) as exc:
        rl.check("k1", "read", "inbox_poll")
    assert "read limit reached (2/min per key)" in exc.value.message
    rl.check("k1", "write", "config_set")   # the write window is untouched by two reads
    with pytest.raises(RateLimited):
        rl.check("k1", "write", "config_set")


def test_a_class_ceiling_is_never_looser_than_the_overall_one():
    rl = RateLimiter(per_min=2, read_per_min=50, write_per_min=50, admin_per_min=50)
    assert rl.limits() == {"all": 2, "read": 2, "write": 2, "admin": 2}


def test_zero_turns_every_layer_off():
    c = Clock()
    rl = RateLimiter(0, 0, 0, 0, clock=c)
    assert rl.enabled is False
    for _ in range(500):
        rl.check("k1", "read", "inbox_poll")     # no window, no cost


def test_a_refused_call_spends_no_budget():
    c = Clock()
    rl = RateLimiter(per_min=2, read_per_min=1, write_per_min=0, admin_per_min=0, clock=c)
    rl.check("k1", "read", "inbox_poll")
    with pytest.raises(RateLimited):
        rl.check("k1", "read", "inbox_poll")     # refused by the read window
    rl.check("k1", "write", "config_set")        # the overall window still had room: not filled by the refusal
    with pytest.raises(RateLimited) as exc:
        rl.check("k1", "write", "config_set")    # overall ceiling 2 reached after exactly two billed calls
    assert "limit reached (2/min per key)" in exc.value.message


def test_retry_after_is_short_and_computed_from_the_oldest_hit():
    c = Clock()
    rl = limiter(c, per_min=1)
    rl.check("k1", "read", "inbox_poll")
    c.tick(58.0)
    with pytest.raises(RateLimited) as exc:
        rl.check("k1", "read", "inbox_poll")
    assert exc.value.retry_after == 2          # ~2 s until the only hit leaves the 60 s window
    c2 = Clock()
    rl2 = limiter(c2, per_min=1)
    rl2.check("k1", "read", "inbox_poll")
    with pytest.raises(RateLimited) as exc2:
        rl2.check("k1", "read", "inbox_poll")
    assert exc2.value.retry_after == RETRY_AFTER_CAP_S   # 60 s would be honest, 5 s is the cap


# --------------------------------------------------------------------------- settings
def test_settings_defaults_and_clamping():
    s = load_settings()
    assert (s.rate_per_min, s.rate_read_per_min, s.rate_write_per_min, s.rate_admin_per_min) == (120, 60, 20, 5)
    s = load_settings({"HERMCP_RATE_PER_MIN": "30", "HERMCP_RATE_READ_PER_MIN": "500"})
    assert (s.rate_per_min, s.rate_read_per_min) == (30, 30)
    s = load_settings({"HERMCP_RATE_PER_MIN": "0", "HERMCP_RATE_READ_PER_MIN": "0"})
    assert (s.rate_per_min, s.rate_read_per_min) == (0, 0)


def test_a_bad_rate_setting_falls_back_to_the_default(caplog):
    s = load_settings({"HERMCP_RATE_PER_MIN": "many", "HERMCP_RATE_ADMIN_PER_MIN": "-3"})
    assert (s.rate_per_min, s.rate_admin_per_min) == (120, 5)
    assert "HERMCP_RATE_PER_MIN" in caplog.text and "HERMCP_RATE_ADMIN_PER_MIN" in caplog.text


# --------------------------------------------------------------------------- through the server
def make(home, **env):
    """An app, a client and one read / one write key against it — the shape tests/test_inbox.py uses."""
    base = {"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1", **env}
    app = create_app(load_settings(base))
    client = TestClient(app.app)
    tok = {name: app.keystore.create(name, sc)[1] for name, sc in
           {"reader": Scopes(access="read"), "writer": Scopes(access="write", inbox_push=True),
            "other": Scopes(access="read")}.items()}

    def call(who, tool, /, **args):
        r = client.post("/mcp", headers={"Authorization": f"Bearer {tok[who]}"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": tool, "arguments": args}})
        res = r.json()["result"]
        body = json.loads(res["content"][0]["text"])
        return r, res, body

    call.client, call.tok, call.app = client, tok, app

    def inbox(who, payload):
        return client.post("/inbox", headers={"Authorization": f"Bearer {tok[who]}"}, json=payload)

    call.inbox = inbox
    return call


def test_the_app_wires_the_budget_from_settings(home):
    """The defaults reach the app: 120/min overall, read 60 / write 20 / admin 5 (issue #108)."""
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"}))
    assert app.ratelimit.limits() == {"all": 120, "read": 60, "write": 20, "admin": 5}


def test_tools_call_over_the_limit_returns_rate_limited(home):
    b = make(home, HERMCP_RATE_PER_MIN="2", HERMCP_RATE_READ_PER_MIN="0")
    for _ in range(2):
        r, res, body = b("reader", "status_version")
        assert not res["isError"] and body["ok"] and "version" in body["result"]
    r, res, body = b("reader", "status_version")
    assert r.status_code == 200                    # tools/call keeps HTTP 200 + isError
    assert res["isError"] and body["ok"] is False
    assert body["error"]["code"] == "rate_limited"
    assert "retry in" in body["error"]["message"] and 1 <= body["error"]["retry_after"] <= RETRY_AFTER_CAP_S
    log = (b.app.settings.data / "audit.jsonl").read_text()
    refused = [json.loads(line) for line in log.splitlines()
               if json.loads(line).get("status") == "rate_limited"]
    assert len(refused) == 1 and refused[0]["tool"] == "status_version"    # the log tells the truth
    assert b("reader", "status_version")[2]["error"]["code"] == "rate_limited"   # a refused call costs nothing


def test_the_budget_is_per_key_through_the_server(home):
    b = make(home, HERMCP_RATE_PER_MIN="1", HERMCP_RATE_READ_PER_MIN="0")
    assert not b("reader", "status_version")[1]["isError"]
    assert b("reader", "status_version")[2]["error"]["code"] == "rate_limited"
    r, res, body = b("other", "status_version")    # a different key still has its own window
    assert not res["isError"] and body["ok"]


def test_inbox_route_answers_429_with_retry_after(home):
    b = make(home, HERMCP_RATE_PER_MIN="1", HERMCP_RATE_READ_PER_MIN="0")
    p = {"source": "cron", "kind": "info", "summary": "nightly done"}
    assert b.inbox("writer", p).status_code == 201
    r = b.inbox("writer", p)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= RETRY_AFTER_CAP_S
    assert r.json()["error"]["code"] == "rate_limited"


def test_a_forbidden_call_does_not_spend_budget(home):
    b = make(home, HERMCP_RATE_PER_MIN="1", HERMCP_RATE_READ_PER_MIN="0")
    _, res, body = b("reader", "config_set", key="model.default", value="x")   # write tool, read key
    assert res["isError"] and body["error"]["code"] == "forbidden"
    assert not b("reader", "status_version")[1]["isError"]                     # the one slot is still free


def test_hermes_call_is_billed_once(home):
    b = make(home, HERMCP_RATE_PER_MIN="2", HERMCP_RATE_READ_PER_MIN="0")
    for _ in range(2):
        _, res, body = b("reader", "hermes_call", name="status_version")
        assert not res["isError"] and body["ok"]
    assert b("reader", "hermes_call", name="status_version")[2]["error"]["code"] == "rate_limited"


def test_a_meta_tool_does_not_spend_the_budget_of_its_own_call(home):
    """`hermes_whoami` is meta: the call itself is not billed, so it stays reachable."""
    b = make(home, HERMCP_RATE_PER_MIN="1", HERMCP_RATE_READ_PER_MIN="0")
    assert not b("reader", "status_version")[1]["isError"]
    for _ in range(3):
        _, res, body = b("reader", "hermes_whoami")
        assert not res["isError"] and body["result"]["key_name"] == "reader"


def test_the_write_class_can_be_reached_through_the_server(home):
    b = make(home, HERMCP_RATE_PER_MIN="100", HERMCP_RATE_WRITE_PER_MIN="1", HERMCP_RATE_READ_PER_MIN="0")
    assert not b("writer", "config_set", key="model.default", value="x", dry_run=True)[1]["isError"]
    assert b("writer", "config_set", key="model.default", value="x", dry_run=True)[2]["error"]["code"] == "rate_limited"
    assert not b("writer", "status_version")[1]["isError"]     # reads are a different window
