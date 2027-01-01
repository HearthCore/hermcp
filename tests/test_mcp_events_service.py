import base64
import json

import pytest
from starlette.testclient import TestClient

from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.inbox_store import Inbox
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes


SECRET = "whsec_" + base64.b64encode(b"synthetic-key-for-callback-challenge").decode()


def _setup(tmp_path, *, post=None, profiles=None, approvals=False):
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    rec, token = keys.create("events", Scopes(toolsets=["inbox"], profiles=profiles or ["default"], approvals=approvals))
    box.add_watch(run_id="run_owned", profile="default", session_id="session", key_id=rec.id, key_name=rec.name)
    calls = []

    def callback(url, body, headers, **kwargs):
        calls.append((url, body, headers, kwargs))
        return post(url, body, headers, **kwargs) if post else (200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode())

    service = EventsService(box, keys, post=callback, clock=lambda: 1760000000)
    principal = Principal(rec.id, rec.name, rec.scopes)
    return box, keys, rec, token, calls, service, principal


def _params(**over):
    value = {"name": "hermes.run.settled", "arguments": {"run_id": "run_owned", "profile": "default"},
             "delivery": {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}}
    value.update(over)
    return value


def test_authenticated_rpc_list_subscribe_refresh_unsubscribe(happ, tmp_path, monkeypatch):
    box, _keys, rec, token, calls, service, _principal = _setup(tmp_path)
    happ.keystore = _keys
    happ.events_service = service
    client = TestClient(happ.app)
    def rpc(method, params=None):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                          headers={"Authorization": f"Bearer {token}"}).json()
    listed = rpc("events/list")["result"]["events"][0]
    assert listed["name"] == "hermes.run.settled"
    sub_response = rpc("events/subscribe", _params())
    assert "result" in sub_response, sub_response
    sub = sub_response["result"]
    assert sub["id"].startswith("sub_") and sub["refreshBefore"].endswith("Z")
    assert len(calls) == 1 and calls[0][2]["webhook-id"].startswith("msg_verification_")
    assert set(json.loads(calls[0][1])) == {"type", "challenge"}
    refreshed = rpc("events/subscribe", _params())["result"]
    assert refreshed.pop("deliveryStatus") == {"active": True, "lastDeliveryAt": None, "lastError": None}
    assert refreshed == sub
    assert len(calls) == 1
    assert rpc("events/unsubscribe", {"name": "hermes.run.settled", "arguments": _params()["arguments"],
                                       "delivery": {"mode": "webhook", "url": "https://callback.example/events"}})["result"] == {}
    assert box.get_subscription(sub["id"], owner_key_id=rec.id) is None


def test_bad_challenge_maps_to_callback_endpoint_error(happ, tmp_path):
    def wrong(_url, _body, _headers, **_kwargs):
        return 200, b'{"challenge":"wrong"}'
    _box, _keys, _rec, token, _calls, service, _principal = _setup(tmp_path, post=wrong)
    happ.keystore = _keys
    happ.events_service = service
    response = TestClient(happ.app).post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "events/subscribe",
        "params": _params()}, headers={"Authorization": f"Bearer {token}"}).json()
    assert response["error"]["code"] == -32015
    assert response["error"]["data"]["reason"] == "challenge_failed"


def test_foreign_profile_and_non_owned_run_are_denied(tmp_path):
    box, _keys, _rec, _token, calls, service, principal = _setup(tmp_path, profiles=["default", "other"])
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params(arguments={"run_id": "run_owned", "profile": "other"}))
    assert not calls
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params(arguments={"run_id": "run_foreign", "profile": "default"}))
    assert not calls

def test_flat_approval_selector_errors_are_actionable_without_changing_auth(happ, tmp_path):
    from hermcp.adapters import approval_events, mcp_events_diag

    box, keys, _rec, token, calls, service, _principal = _setup(tmp_path, approvals=True)
    happ.keystore = keys
    happ.events_service = service
    client = TestClient(happ.app)

    def subscribe(params):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "events/subscribe",
                                        "params": params}, headers={"Authorization": f"Bearer {token}"}).json()

    for name in approval_events.EVENT_NAMES:
        for arguments in (
            {"profile": "synthetic-private"},
            {"profile": "default", "run_id": "synthetic-private"},
            {"profile": "default", "session_key": "synthetic-private"},
            {"profile": "default", "session_id": "synthetic-private*"},
            {"approval_id": "", "include_context": False},
            None,
        ):
            error = subscribe(_params(name=name, arguments=arguments))["error"]
            assert error["code"] == -32602
            assert "profile + session_id or approval_id" in error["message"]
            assert "synthetic-private" not in error["message"]
            assert mcp_events_diag.categorise(error["message"]) in {"unsupported_shape", "selector_invalid"}

    requested = approval_events.REQUESTED
    # Neither a foreign profile nor an unknown exact approval becomes authorized by the hint.
    for arguments in ({"profile": "other", "session_id": "session"}, {"approval_id": "missing"}):
        assert subscribe(_params(name=requested, arguments=arguments))["error"]["code"] == -32003
    # Known but unrelated events, unknown approval events and invalid legacy typed input retain their errors.
    for name in ("hermes.run.settled", "hermes.approval.not_registered"):
        error = subscribe(_params(name=name, arguments={"profile": "default"}))["error"]
        assert error["code"] == -32602 and error["message"] == "unsupported event or arguments"
    delivery = _params()["delivery"]
    typed = {"selector": {"kind": "approval_session", "keys": {"profile": "default"}},
             "eventTypes": [requested], "delivery": delivery}
    error = subscribe(typed)["error"]
    assert error["code"] == -32602 and error["message"] == "unsupported selector or event types"
    assert not calls
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 0

    # Valid flat/typed requests still map to the same subscription; the legacy run selector is distinct.
    arguments = {"profile": "default", "session_id": "session"}
    result = subscribe(_params(name=requested, arguments=arguments))["result"]
    typed["selector"]["keys"] = arguments
    assert subscribe(typed)["result"]["id"] == result["id"]
    box.open_approval(approval_key="synthetic-key", summary="synthetic", profile="default",
                      origin="hook", session_id="session", approval_id="approval_example")
    assert subscribe(_params(name=requested, arguments={"approval_id": "approval_example"}))["result"]["id"].startswith("sub_")
    assert subscribe(_params())["result"]["id"] != result["id"]


def test_refresh_secret_change_reverifies(tmp_path):
    _box, _keys, _rec, _token, calls, service, principal = _setup(tmp_path)
    original = service.subscribe(principal, _params())
    secret = "whsec_" + base64.b64encode(b"new-synthetic-key-for-callback-challenge").decode()
    params = _params()
    params["delivery"]["secret"] = secret
    assert service.subscribe(principal, params)["id"] == original["id"]
    assert len(calls) == 2
    assert calls[0][2]["webhook-id"] != calls[1][2]["webhook-id"]


def test_bad_url_and_revocation_during_verification(tmp_path):
    box, keys, rec, _token, calls, service, principal = _setup(tmp_path)
    params = _params()
    params["delivery"]["url"] = "http://callback.example"
    with pytest.raises(ValueError):
        service.subscribe(principal, params)
    assert not calls

    def revoke(_url, body, _headers, **kw):
        keys.revoke(rec.id)
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    service.post = revoke
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params())
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 0


def test_create_app_opt_in_and_synthetic_http_delivery(home):
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    env = {"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"}
    disabled = create_app(load_settings(env))
    assert disabled.events_service is None and disabled.delivery_worker is None
    blocked = create_app(load_settings({**env, "HERMCP_MCP_EVENTS": "1", "HERMCP_INBOX_WATCHER": "0"}))
    assert blocked.events_service is None and blocked.delivery_worker is None
    enabled = create_app(load_settings({**env, "HERMCP_MCP_EVENTS": "1"}))
    key, token = enabled.keystore.create("event-test", Scopes(toolsets=["inbox"], profiles=["default"]))
    _other, other_token = enabled.keystore.create("non-event-test", Scopes(toolsets=["status"]))
    box = enabled.events_service.inbox
    box.add_watch(run_id="run_owned", profile="default", session_id="session", key_id=key.id, key_name=key.name)
    sent = []

    def post(url, body, headers, **options):
        sent.append((url, json.loads(body), headers))
        msg = json.loads(body)
        return (200, json.dumps({"challenge": msg["challenge"]}).encode()) if msg.get("type") == "verification" else (204, b"")

    enabled.events_service.post = enabled.delivery_worker.post = post
    client = TestClient(enabled.app)

    def rpc(method, params=None, bearer=token):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                           headers={"Authorization": f"Bearer {bearer}"}).json()

    assert rpc("initialize")["result"]["capabilities"]["events"] == {}
    assert "events" not in rpc("initialize", bearer=other_token)["result"]["capabilities"]
    assert rpc("events/list", bearer=other_token)["error"]["code"] == -32003
    assert rpc("events/subscribe", _params())["result"]["id"].startswith("sub_")
    box.push_system(kind="run_finished", summary="private", run_id="run_owned", profile="default",
                    requester=key.name, dedupe_key="done")
    box.update_watch("run_owned", done=True, last_status="completed")
    assert enabled.delivery_worker.tick()
    assert len(sent) == 2 and sent[-1][1]["data"]["status"] == "completed"
    assert not enabled.delivery_worker.tick()

def test_authenticated_key_generation_cannot_change_before_subscribe(tmp_path):
    from hermcp.adapters.subscriptions import owner_fingerprint

    _box, keys, rec, _token, calls, service, _principal = _setup(tmp_path)
    principal = Principal(rec.id, rec.name, rec.scopes, key_fingerprint=owner_fingerprint(rec.hash))
    with keys._write_lock():
        keys._keys[rec.id].hash = "f" * 64
        keys._save()
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params())
    assert not calls


def test_replay_cursor_rejected(tmp_path):
    _box, _keys, _rec, _token, calls, service, principal = _setup(tmp_path)
    with pytest.raises(ValueError):
        service.subscribe(principal, _params(cursor="unsupported"))
    assert not calls
