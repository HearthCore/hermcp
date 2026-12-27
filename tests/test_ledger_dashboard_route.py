"""The dashboard route is a relay, and a refusing bridge must produce a refusal.

These tests pin the fail-closed contract: no bridge, a refusing bridge, or a bridge answering
garbage all end in 503 with no data. A route that returned 200 with an empty page would be the
"fails open" shape the contract forbids.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermcp.dashboard import plugin_api


@pytest.fixture()
def client(monkeypatch, tmp_path):
    """An app with only this router, pointed at an empty data dir (no socket there)."""
    data = tmp_path / "plugin-data" / "hermcp"
    data.mkdir(parents=True)
    monkeypatch.setattr(plugin_api, "_data_dir", lambda: data)
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/hermcp")
    return TestClient(app), data


def test_no_bridge_is_a_503_not_an_empty_200(client):
    http, _data = client
    r = http.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 503
    assert r.json()["detail"] == "ledger unavailable"


def test_projections_refuse_without_a_bridge(client):
    http, _data = client
    r = http.get("/api/plugins/hermcp/ledger/projections")
    assert r.status_code == 503


def test_a_refusing_bridge_is_a_503(client, monkeypatch):
    http, _data = client
    monkeypatch.setattr(plugin_api.ledger_bridge, "query",
                        lambda *a, **k: {"ok": False, "refused": "op not permitted: 'write'"})
    r = http.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 503
    # The refusal reason never reaches the caller: it is a server-side fact.
    assert "not permitted" not in r.text


def test_a_live_bridge_reports_enabled(client, monkeypatch):
    http, _data = client
    monkeypatch.setattr(plugin_api.ledger_bridge, "query",
                        lambda *a, **k: {"ok": True, "authoritative": "standalone", "published": True})
    r = http.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 200
    assert r.json() == {"enabled": True, "authoritative": "standalone"}


def test_the_route_answers_no_identity_fields(client, monkeypatch):
    http, _data = client
    monkeypatch.setattr(plugin_api.ledger_bridge, "query",
                        lambda *a, **k: {"ok": True, "authoritative": "standalone", "published": True})
    body = http.get("/api/plugins/hermcp/ledger").text.lower()
    for forbidden in ("principal", "session_key", "token", "fingerprint", "profile_id"):
        assert forbidden not in body


def test_a_forged_principal_in_state_changes_nothing(client, monkeypatch):
    """The gateway puts things in request.state; the route must not consult them for identity."""
    http, _data = client
    calls = []

    def fake_query(*a, **k):
        calls.append(a)
        return {"ok": False, "error": "no socket"}

    monkeypatch.setattr(plugin_api.ledger_bridge, "query", fake_query)
    r = http.get("/api/plugins/hermcp/ledger",
                 headers={"X-Hermes-Gateway-Ticket": "forged",
                          "Authorization": "Bearer forged",
                          "X-Hermes-Activation-Token": "forged"})
    assert r.status_code == 503
    # It still asked the bridge, and the bridge's answer decided. Headers never short-circuit it.
    assert len(calls) == 1


def test_the_route_exposes_no_write_verb():
    methods = set()
    for route in plugin_api.router.routes:
        methods |= set(getattr(route, "methods", set()))
    assert methods == {"GET"}, methods
