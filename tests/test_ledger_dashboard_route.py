"""The dashboard API mounted by Hermes itself — discovery, import, real routes, real refusals.

These tests do not build a router by hand. They run Hermes's own discovery
(``_discover_dashboard_plugins``) and mount (``_mount_one_plugin_api``) over a plugin directory laid
out exactly as the deployed one is, then drive the resulting ASGI app with real requests. What they
therefore prove is the thing that was broken: that Hermes can find this manifest, import this api
file by ``spec_from_file_location``, and that the route's own admission decision is what admits or
refuses a caller.

The principal branches are exercised with real request state, not with monkeypatched route bodies:
a native grant on ``request.state``, a verified session, an activation token alone, a hosted
``authenticated`` bool alone, and nothing at all.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("hermes_cli.web_server_dashboard")

PLUGIN_SRC = Path(__file__).resolve().parents[1]


@pytest.fixture()
def mounted(tmp_path):
    """Discover + mount the plugin the way Hermes does, and yield (client, plugin, app)."""
    root = tmp_path / "plugins"
    root.mkdir()
    dest = root / "hermcp"                      # discovery requires the directory name
    shutil.copytree(PLUGIN_SRC, dest,
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".git"))

    from hermes_cli import web_server_dashboard as wsd

    # search_dirs takes (root, source) pairs; "user" is the source a profile plugin ships as.
    found = wsd._discover_dashboard_plugins(search_dirs=[(root, "user")])
    assert found, "Hermes discovery found no dashboard plugin in the deployed layout"
    # ``_dir`` is the plugin's *dashboard* directory; the plugin answers to ``name``.
    plugin = next(p for p in found if p["name"] == "hermcp")
    assert plugin["has_api"], "Hermes did not accept the manifest's api field"

    app = FastAPI()
    app.state.auth_required = False
    # A user plugin's Python only runs once it is in plugins.enabled (GHSA-mcfc-hp25-cjv7).
    mounted_ok = wsd._mount_one_plugin_api(app, plugin, {"hermcp"}, set())
    assert mounted_ok, "Hermes refused to mount the plugin api"

    yield TestClient(app), plugin, app

    for name in [n for n in list(sys.modules) if n.startswith("hermes_dashboard_plugin_")]:
        sys.modules.pop(name, None)


# -- finding 2: the manifest is discoverable and the api imports as Hermes loads it -------

def test_the_manifest_name_is_the_plugin_directory_name(mounted):
    _client, plugin, _app = mounted
    manifest = json.loads((Path(plugin["_dir"]) / "manifest.json").read_text())
    assert manifest["name"] == "hermcp", "a foreign name makes Hermes skip this plugin's api"
    assert manifest["api"] == "plugin_api.py"


def test_the_api_imports_without_a_parent_package(mounted):
    """``spec_from_file_location`` gives no parent package: a relative import would raise here."""
    _client, _plugin, _app = mounted
    loaded = [n for n in sys.modules if n.startswith("hermes_dashboard_plugin_")]
    assert loaded, "the api module never loaded"


# -- finding 1: the principal decides, and its absence fails closed ----------------------

def test_no_principal_is_refused(mounted):
    client, _plugin, _app = mounted
    r = client.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 401, r.text


def test_projections_refuse_without_a_principal(mounted):
    client, _plugin, _app = mounted
    r = client.get("/api/plugins/hermcp/ledger/projections")
    assert r.status_code == 401, r.text


def test_an_activation_token_alone_is_refused(mounted, monkeypatch):
    """Admittance is not identity: the activation token must not admit this route."""
    client, _plugin, _app = mounted
    import hermes_cli.dashboard_auth.plugin_activation as activation

    monkeypatch.setattr(activation, "has_plugin_activation_token", lambda request: True)
    r = client.get("/api/plugins/hermcp/ledger",
                   headers={"X-Hermes-Activation-Token": "tok"})
    assert r.status_code == 401, f"activation token admitted the route: {r.text}"


def test_a_hosted_authenticated_bool_alone_is_refused(mounted):
    """Under hosted isolation this arrives as a bare bool with no principal behind it."""
    client, _plugin, app = mounted

    @app.middleware("http")
    async def _hosted(request, call_next):
        request.state.hosted_http_authenticated = True
        return await call_next(request)

    r = client.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 401, f"a bare hosted bool admitted the route: {r.text}"


def test_a_native_grant_admits_and_the_route_asks_the_bridge(mounted):
    client, _plugin, app = mounted

    @app.middleware("http")
    async def _grant(request, call_next):
        request.state.native_http_principal = {
            "profile_id": "/tmp/home", "subject": "owner-1", "purpose": "desktop",
            "capabilities": ["ledger"], "scope": {},
        }
        return await call_next(request)

    # No socket in this data dir, so the bridge refuses: the point is that we got past auth.
    r = client.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "ledger unavailable"


def test_a_verified_session_admits(mounted):
    client, _plugin, app = mounted

    class _Session:
        user_id = "user-7"
        provider = "oidc"
        issuer = "https://issuer"

    @app.middleware("http")
    async def _session(request, call_next):
        request.state.session = _Session()
        return await call_next(request)

    r = client.get("/api/plugins/hermcp/ledger")
    assert r.status_code == 503, r.text


def test_the_route_never_returns_identity_fields(mounted):
    client, _plugin, app = mounted

    @app.middleware("http")
    async def _grant(request, call_next):
        request.state.native_http_principal = {
            "profile_id": "/tmp/home", "subject": "owner-1", "purpose": "desktop",
            "capabilities": ["ledger"], "scope": {},
        }
        return await call_next(request)

    body = client.get("/api/plugins/hermcp/ledger").text.lower()
    for forbidden in ("principal", "session_key", "token", "fingerprint", "owner-1"):
        assert forbidden not in body


def test_the_manifest_declares_no_invented_keys(mounted):
    _client, plugin, _app = mounted
    manifest = json.loads((Path(plugin["_dir"]) / "manifest.json").read_text())
    assert "api_routes" not in manifest, "invented keys are not part of the manifest schema"