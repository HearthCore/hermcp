"""The dashboard API mounted by Hermes itself — discovery, import, real routes, real refusals.

These tests do not build a router by hand. They run Hermes's own discovery
(``_discover_dashboard_plugins``) and mount (``_mount_one_plugin_api``) over a plugin directory laid
out exactly as the deployed one is, then drive the resulting ASGI app with real requests. What they
therefore prove is the thing that was broken: that Hermes can find this manifest, import this api
file by ``spec_from_file_location``, and that the route's own admission decision is what admits or
refuses a caller.

Three rules, because the previous round failed exactly here:

* grants are built in the **real typed shape** (``purpose='native-http'``,
  ``capabilities=frozenset({'http:owner'})``), never an invented one;
* the hosted refusal goes through the **real** admit wrapper
  (``plugin_host_http_auth.with_hosted_admission``), not a hand-written ``request.state``;
* the loopback path must present the app's own session token.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("hermes_cli.web_server_dashboard")

PLUGIN_SRC = Path(__file__).resolve().parents[1]
LEDGER = "/api/plugins/hermcp/ledger"


def native_grant(profile_id=None, subject="owner-1"):
    """The grant Hermes actually emits for a same-user native HTTP request."""
    return {
        "profile_id": profile_id if profile_id is not None else os.environ["HERMES_HOME"],
        "subject": subject,
        "purpose": "native-http",
        "capabilities": frozenset({"http:owner"}),
        "scope": {},
    }


@pytest.fixture()
def mounted(tmp_path, monkeypatch):
    """Discover + mount the plugin the way Hermes does, and yield (client, plugin, app)."""
    root = tmp_path / "plugins"
    root.mkdir()
    dest = root / "hermcp"                      # discovery requires the directory name
    shutil.copytree(PLUGIN_SRC, dest,
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".git"))

    # The route compares the bound profile against the *process* home, so pin it explicitly.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "primary-home"))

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


def _as_principal(app, grant):
    """Put *grant* on ``request.state`` the way the native middleware does."""

    @app.middleware("http")
    async def _grant(request, call_next):
        request.state.native_http_principal = grant
        return await call_next(request)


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
    assert client.get(LEDGER).status_code == 401


def test_projections_refuse_without_a_principal(mounted):
    client, _plugin, _app = mounted
    assert client.get(LEDGER + "/projections").status_code == 401


def test_an_activation_token_alone_is_refused(mounted, monkeypatch):
    """Admittance is not identity: the activation token must not admit this route."""
    client, _plugin, _app = mounted
    import hermes_cli.dashboard_auth.plugin_activation as activation

    monkeypatch.setattr(activation, "has_plugin_activation_token", lambda request: True)
    r = client.get(LEDGER, headers={"X-Hermes-Activation-Token": "tok"})
    assert r.status_code == 401, f"activation token admitted the route: {r.text}"


# -- finding 1 (round 3): only the EXACT native-http contract is a principal -------------

@pytest.mark.parametrize("mutate", [
    pytest.param(lambda g: {**g, "purpose": "interactive"}, id="wrong-purpose"),
    pytest.param(lambda g: {**g, "purpose": "native-profile-create"}, id="profile-create-purpose"),
    pytest.param(lambda g: {**g, "capabilities": frozenset({"http:owner", "session:create"})},
                 id="extra-capability"),
    pytest.param(lambda g: {**g, "capabilities": frozenset({"session:create"})},
                 id="wrong-capability"),
    pytest.param(lambda g: {**g, "capabilities": {"http:owner"}}, id="capabilities-not-frozenset"),
    pytest.param(lambda g: {**g, "capabilities": "http:owner"}, id="capabilities-not-a-set"),
    pytest.param(lambda g: {k: v for k, v in g.items() if k != "purpose"}, id="no-purpose"),
    pytest.param(lambda g: {**g, "profile_id": ""}, id="empty-profile"),
    pytest.param(lambda g: {k: v for k, v in g.items() if k != "profile_id"}, id="no-profile"),
    pytest.param(lambda g: {**g, "subject": ""}, id="empty-subject"),
])
def test_anything_short_of_the_exact_grant_is_refused(mounted, mutate):
    """A dict that merely carries a subject is not a grant."""
    client, _plugin, app = mounted
    _as_principal(app, mutate(native_grant()))
    r = client.get(LEDGER)
    assert r.status_code == 401, f"a malformed grant was admitted: {r.text}"


def test_a_non_dict_grant_is_refused(mounted):
    client, _plugin, app = mounted
    _as_principal(app, "http:owner")
    assert client.get(LEDGER).status_code == 401


def test_a_real_grant_reaches_the_bridge(mounted):
    client, _plugin, app = mounted
    _as_principal(app, native_grant())
    # No socket in this data dir, so the bridge refuses: the point is that auth let us through.
    r = client.get(LEDGER)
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

    assert client.get(LEDGER).status_code == 503


# -- finding 2b: the verified profile is bound, and a non-primary one is denied ----------

def test_a_secondary_profile_grant_is_denied_explicitly(mounted):
    """The standalone Ledger serves one profile; a grant for another is refused, not redirected."""
    client, _plugin, app = mounted
    _as_principal(app, native_grant(profile_id="/tmp/definitely-another-profile"))
    r = client.get(LEDGER)
    assert r.status_code == 403, r.text
    assert "primary-profile" in r.json()["detail"]


def test_the_bound_profile_decides_the_data_root(mounted):
    """``settings.data_dir`` must follow the bound profile, not the ambient process env."""
    _client, _plugin, _app = mounted
    from hermes_cli.dashboard_auth.native_http import grant_home_scope
    from hermcp.settings import data_dir

    primary = data_dir()
    assert primary == Path(os.environ["HERMES_HOME"]) / "plugin-data" / "hermcp"

    secondary_home = Path(os.environ["HERMES_HOME"]).parent / "secondary-home"
    secondary_home.mkdir()
    with grant_home_scope({"profile_id": str(secondary_home)}):
        inside = data_dir()

    outside = data_dir()
    assert inside == secondary_home / "plugin-data" / "hermcp", (
        "the bound profile was ignored — the root cause: settings resolved the process home "
        "instead of the authenticated one")
    assert outside == primary, "the override leaked past its scope"


# -- finding 3: hosted isolation refuses for real ---------------------------------------

def test_the_real_hosted_admit_wrapper_carries_no_principal(mounted):
    """Drive ``with_hosted_admission`` itself: admitted to the app, still not a principal."""
    from hermes_cli.plugin_host_http_auth import with_hosted_admission

    _client, _plugin, _app = mounted
    from starlette.testclient import TestClient as STC

    client, _plugin, app = mounted
    wrapped = with_hosted_admission(app, True)
    r = STC(wrapped).get(LEDGER)
    assert r.status_code == 401, f"a hosted caller with no principal was admitted: {r.text}"


# -- finding 4: the loopback path proves a real token ------------------------------------

def test_a_wrong_loopback_token_is_refused(mounted):
    client, _plugin, _app = mounted
    r = client.get(LEDGER, headers={"X-Hermes-Session-Token": "not-the-token"})
    assert r.status_code == 401, r.text


def test_the_real_loopback_token_is_accepted(mounted, monkeypatch):
    """The app's own session token is the only thing that opens the loopback branch."""
    import hermes_cli.web_server as ws

    client, _plugin, _app = mounted
    monkeypatch.setattr(ws, "_SESSION_TOKEN", "tok-abc123", raising=False)
    r = client.get(LEDGER, headers={"Authorization": "Bearer tok-abc123"})
    assert r.status_code == 503, r.text          # past auth, then the bridge refuses


def test_the_loopback_branch_is_closed_in_gated_mode(mounted):
    client, _plugin, app = mounted
    app.state.auth_required = True
    try:
        r = client.get(LEDGER, headers={"X-Hermes-Activation-Token": "tok"})
        assert r.status_code == 401, r.text
    finally:
        app.state.auth_required = False


def test_the_route_never_returns_identity_fields(mounted):
    client, _plugin, app = mounted
    _as_principal(app, native_grant())
    body = client.get(LEDGER).text.lower()
    for forbidden in ("principal", "session_key", "fingerprint", "owner-1"):
        assert forbidden not in body


def test_the_manifest_declares_no_invented_keys(mounted):
    _client, plugin, _app = mounted
    manifest = json.loads((Path(plugin["_dir"]) / "manifest.json").read_text())
    assert "api_routes" not in manifest, "invented keys are not part of the manifest schema"
