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


def _setup(tmp_path, *, post=None, profiles=None):
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    rec, token = keys.create("events", Scopes(toolsets=["inbox"], profiles=profiles or ["default"]))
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
    assert len(calls) == 1 and calls[0][2]["webhook-id"] == "verification"
    assert rpc("events/subscribe", _params())["result"] == sub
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
