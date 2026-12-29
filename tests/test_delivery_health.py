"""Delivery health and bounded recovery (#267), against a synthetic signed callback."""
from __future__ import annotations

import json
import ssl
import time

import pytest

from hermcp.adapters import delivery_health, mcp_events_transport, session_return as route
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_worker import DeliveryWorker, RETRY_DELAYS_S

from hermcp.tests.test_mcp_events_worker import setup_delivery
from hermcp.tests.test_session_return import env, subscription, turn  # noqa: F401 - `env` is a fixture

HOUR = 3600


def _worker(box, keys, now, answer):
    def post(*_args, **_kwargs):
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0], b""
    return DeliveryWorker(box, keys, post=post, clock=lambda: now[0])


def test_registration_alone_is_no_delivery(tmp_path):
    box, _keys, _key, _now = setup_delivery(tmp_path)
    health = box.delivery_health("sub_test")
    assert health["lastDeliveryAt"] is None and health["lastError"] is None
    assert health["counts"]["pending"] == 1 and health["counts"]["delivered"] == 0


@pytest.mark.parametrize("answer,category", [
    (503, "http_5xx"), (429, "http_4xx"),
    (mcp_events_transport.TransportError("Callback request timed out"), "timeout"),
    (mcp_events_transport.TransportError("Callback TLS failed"), "tls_error"),
    (ConnectionError("https://callback.invalid/hook?token=secret"), "connection_refused"),
])
def test_transient_failure_is_categorised_and_cleared_by_success(tmp_path, answer, category):
    box, keys, _key, now = setup_delivery(tmp_path)
    reply = [answer]
    worker = _worker(box, keys, now, reply)
    assert worker.tick()
    failed_at = now[0]
    health = box.delivery_health("sub_test")
    assert health["lastError"] == category and health["counts"]["retrying"] == 1
    assert health["failedSince"] == delivery_health.utc(failed_at) and health["lastDeliveryAt"] is None
    assert "token" not in json.dumps(health) and "callback.invalid" not in json.dumps(health)
    # A restart keeps what was seen.
    assert Inbox(box.path).delivery_health("sub_test") == health
    now[0] += HOUR / 10
    reply[0] = 204
    assert worker.tick()
    health = box.delivery_health("sub_test")
    assert health["lastError"] is None and health["failedSince"] is None
    assert health["lastDeliveryAt"] == delivery_health.utc(now[0]) and health["counts"]["delivered"] == 1


def test_exhausted_retries_are_abandoned_and_a_gap(tmp_path):
    box, keys, _key, now = setup_delivery(tmp_path)
    start = now[0]
    worker = _worker(box, keys, now, [500])
    for wait in (*RETRY_DELAYS_S, 0):        # bounded: five attempts, inside the subscription's TTL
        assert worker.tick()
        now[0] += wait + 1
    health = box.delivery_health("sub_test")
    assert health["counts"]["abandoned"] == 1 and health["counts"]["retrying"] == 0
    assert health["lastError"] == "http_5xx" and health["failedSince"] == delivery_health.utc(start)
    assert box.delivery_gap("sub_test", since=start - 1, now=now[0])
    assert not box.delivery_gap("sub_test", since=now[0], now=now[0])


def test_410_rejects_that_delivery_only(tmp_path):
    """MCP Events: 410 is not retried, the subscription stays, and the receiver asked for it: no gap."""
    box, keys, key, now = setup_delivery(tmp_path)
    assert _worker(box, keys, now, [410]).tick()
    health = box.delivery_health("sub_test")
    assert health["counts"]["rejected_410"] == 1 and health["counts"]["abandoned"] == 0
    assert health["counts"]["retrying"] == 0
    assert not box.delivery_gap("sub_test", since=0, now=now[0])
    assert box.get_subscription("sub_test", owner_key_id=key.id) is not None


def test_revocation_between_registration_and_dispatch_sends_nothing(tmp_path):
    box, keys, key, now = setup_delivery(tmp_path)
    keys.revoke(key.id)
    sent = []
    assert DeliveryWorker(box, keys, post=lambda *a, **k: sent.append(a), clock=lambda: now[0]).tick()
    assert not sent and box.delivery_health("sub_test")["counts"]["cancelled"] == 1
    assert box.delivery_health("sub_test")["lastDeliveryAt"] is None


def test_transport_reports_tls_without_details(monkeypatch):
    class Context:
        def wrap_socket(self, *_args, **_kwargs):
            raise ssl.SSLCertVerificationError("certificate of secret.internal")

    class Sock:
        def settimeout(self, _value):
            pass

        connect = settimeout

        def close(self):
            pass

    monkeypatch.setattr(mcp_events_transport, "_resolve", lambda *_: [(2, 1, 6, ("192.0.2.1", 443))])
    monkeypatch.setattr(mcp_events_transport.ssl, "create_default_context", Context)
    monkeypatch.setattr(mcp_events_transport.socket, "socket", lambda *_: Sock())
    with pytest.raises(mcp_events_transport.TransportError) as caught:
        mcp_events_transport.post("https://callback.invalid/hook", b"{}", {})
    assert str(caught.value) == "Callback TLS failed"


def test_refresh_reports_status_and_gap(env):  # noqa: F811
    rpc, insert, box, keys, _key, _sent, drain = env
    insert("A")
    params = subscription("A")
    first = rpc("events/subscribe", params)["result"]
    assert first["truncated"] is False and "deliveryStatus" not in first
    idle = rpc("events/subscribe", params)["result"]
    assert idle["deliveryStatus"] == {"active": True, "lastDeliveryAt": None, "lastError": None}
    turn(box, "A", "delivered")
    drain()
    healthy = rpc("events/subscribe", params)["result"]
    assert healthy["deliveryStatus"]["lastDeliveryAt"] and healthy["truncated"] is False
    turn(box, "A", "abandoned")
    clock = [time.time() + 1]
    worker = _worker(box, keys, clock, [400])
    assert worker.tick()
    failing = rpc("events/subscribe", params)["result"]
    assert failing["truncated"] is True and failing["deliveryStatus"]["lastError"] == "http_4xx"
    assert failing["deliveryStatus"]["failedSince"]
    assert "callback.example" not in json.dumps(failing)


def test_catchup_beyond_the_bound_is_signalled_once(env, monkeypatch):  # noqa: F811
    rpc, insert, box, _keys, _key, _sent, drain = env
    monkeypatch.setattr(route, "CATCHUP", 2)
    insert("A")
    for tid in ("old", "newer", "latest"):
        turn(box, "A", tid)
    params = subscription("A")
    assert rpc("events/subscribe", params)["result"]["truncated"] is True
    drain()
    assert rpc("events/subscribe", params)["result"]["truncated"] is False
    assert rpc("events/subscribe", subscription("A", url="at-bound", workflow=True))["result"]["truncated"] is True
    monkeypatch.setattr(route, "CATCHUP", 3)
    assert rpc("events/subscribe", subscription("A", url="all"))["result"]["truncated"] is False


def test_events_a_reason_filter_drops_are_no_gap(env, monkeypatch):  # noqa: F811
    rpc, insert, box, _keys, _key, _sent, _drain = env
    monkeypatch.setattr(route, "CATCHUP", 1)
    insert("A")
    turn(box, "A", "ok-1")
    turn(box, "A", "ok-2")
    turn(box, "A", "broken", status="failed")
    params = subscription("A")
    params["arguments"]["reasons"] = ["failed"]
    assert rpc("events/subscribe", params)["result"]["truncated"] is False
    assert rpc("events/subscribe", subscription("A", url="all"))["result"]["truncated"] is True


def test_status_tool_is_owner_scoped_and_leaks_nothing(env):  # noqa: F811
    from hermcp.registry import Principal
    from hermcp.scopes import Scopes
    from hermcp.tools.inbox import events_delivery_status

    rpc, insert, box, keys, key, _sent, drain = env
    insert("A")
    sub = rpc("events/subscribe", subscription("A"))["result"]
    turn(box, "A", "one")
    drain()

    class Ctx:
        settings = box.settings

        def __init__(self, record):
            self.principal = Principal(record.id, record.name, record.scopes)

    def ask(record, **args):
        ctx = Ctx(record)
        (box.settings.data / "keys.json").parent.mkdir(parents=True, exist_ok=True)
        (box.settings.data / "keys.json").write_bytes(keys.path.read_bytes())
        return events_delivery_status(ctx, **args)

    seen = ask(keys.get(key.id))
    (row,) = seen["subscriptions"]
    assert row["id"] == sub["id"] and row["state"] == "active" and row["refresh_before"] == sub["refreshBefore"]
    assert row["delivery"]["counts"]["delivered"] == 1 and row["delivery"]["lastDeliveryAt"]
    text = json.dumps(seen)
    assert "callback.example" not in text and "whsec_" not in text
    other, _ = keys.create("other", Scopes(toolsets=["inbox"], profiles=["default"]))
    assert ask(other)["subscriptions"] == []
    assert ask(other, subscription_id=sub["id"])["subscriptions"] == []
    assert "reasons" not in row
    narrowed = subscription("A", url="filtered")
    narrowed["arguments"]["reasons"] = ["failed", "attention"]
    filtered = rpc("events/subscribe", narrowed)["result"]["id"]
    # A filter is a likely reason a subscription stays silent, so its health shows it (#267 with #268).
    assert ask(keys.get(key.id), subscription_id=filtered)["subscriptions"][0]["reasons"] == ["attention", "failed"]
    box.unsubscribe(sub["id"], owner_key_id=key.id)
    assert ask(keys.get(key.id), subscription_id=sub["id"])["subscriptions"][0]["state"] == "unsubscribed"


def test_status_tool_reports_a_permission_the_selector_lost(env):  # noqa: F811
    from dataclasses import replace

    from hermcp.registry import Principal
    from hermcp.tools.inbox import events_delivery_status

    rpc, insert, box, keys, key, _sent, _drain = env
    insert("A")
    sub = rpc("events/subscribe", subscription("A"))["result"]["id"]
    (box.settings.data / "keys.json").parent.mkdir(parents=True, exist_ok=True)

    class Ctx:
        settings = box.settings

        def __init__(self, scopes):
            self.principal = Principal(key.id, key.name, scopes)

    def ask(scopes):
        keys.update_scopes(key.id, scopes)
        (box.settings.data / "keys.json").write_bytes(keys.path.read_bytes())
        return events_delivery_status(Ctx(scopes))

    before = ask(keys.get(key.id).scopes)["subscriptions"][0]
    assert before["id"] == sub and before["state"] == "active"
    no_sessions = replace(keys.get(key.id).scopes, toolsets=["inbox"])
    assert ask(no_sessions)["subscriptions"][0]["state"] == "not_authorized"
    elsewhere = replace(keys.get(key.id).scopes, profiles=["researcher"])
    out = ask(elsewhere)
    assert out["subscriptions"] == [] and out["hidden_subscriptions"] == 1
