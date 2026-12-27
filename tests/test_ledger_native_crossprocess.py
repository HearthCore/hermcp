"""#207/#228 cross-process test: what the gateway's plugin can actually reach.

The gateway loads ``dashboard/plugin_api.py`` into ITS OWN process; ``hermcp.service`` holds the
Ledger state in a different one. A module global (``ledger_native._PUBLISHED``) set by the hermcp
app is therefore simply absent in the gateway, and a test that calls ``publish()`` in the same
interpreter proves nothing about the deployed arrangement.

This test runs the plugin in a CHILD PROCESS where ``publish()`` is never called, which is the
deployed situation. It asserts the refusal - not a crash, not a half-open page - and it fails if a
future change tries to make the feature work by reaching into the other process's memory.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_CHILD = textwrap.dedent(
    """
    import json, sys
    sys.path.insert(0, {root!r})

    # Deliberately NOT calling ledger_native.publish(): in the gateway process nobody has.
    from hermcp import ledger_native
    assert ledger_native.published() == (None, None), "the gateway must not inherit hermcp state"

    import importlib.util
    from pathlib import Path
    path = Path({root!r}) / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermcp_plugin_cross_process", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/hermcp")

    class Grant:
        profile_id = "/srv/hermes/profiles/default"
        capabilities = ("http:owner", "ledger:read")

    client = TestClient(app, base_url="https://hermcp.test")
    # The gateway has already redeemed the native ticket into request.state.
    app.dependency_overrides = {{}}
    resp = client.get("/api/plugins/hermcp/handoff")

    print(json.dumps({{"status": resp.status_code, "body": resp.text[:400],
                      "set_cookie": resp.headers.get("set-cookie", "")}}))
    """
)


def _run_child() -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD.format(root=str(ROOT))],
        capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root"},
    )
    assert proc.returncode == 0, f"child failed: {proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_gateway_process_cannot_see_hermcp_module_state():
    """The measured contract: separate processes, so `published()` is empty in the gateway."""
    out = _run_child()
    # A 405 or a crash would mean the test never reached the gate. The route must answer, and its
    # answer must be a refusal - no cookie, and the reason must be the missing policy state.
    #
    # MEASURED (2026-12-27): the plugin answers 503 "ledger unavailable". That is the honest
    # consequence of the transport boundary and it is recorded here, not papered over: the tab
    # cannot open a Ledger session in the gateway process until a supported bridge exists. If this
    # assertion ever changes, the transport contract changed and the docs must change with it.
    assert out["status"] == 503, out
    assert "ledger unavailable" in out["body"], out
    assert out["set_cookie"] == "", out
