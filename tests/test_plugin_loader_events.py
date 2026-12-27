"""Hooks under Hermes' real plugin loader, where the package is ``hermes_plugins.hermcp``, not ``hermcp``.

Each case runs in a fresh interpreter that cannot import ``hermcp`` by name, so a hard-coded
``sys.modules["hermcp..."]`` lookup fails here as it does in the Gateway. Synthetic values only.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]

CHILD = r"""
import importlib.util, json, os, sys
from pathlib import Path
plugin_dir, module_name = sys.argv[1], sys.argv[2]
assert importlib.util.find_spec("hermcp") is None
from hermes_cli.plugins import PluginManager
from hermes_cli.plugins_context import PluginContext
from hermes_cli.plugins_manifest import PluginManifest
from hermes_cli.plugin_sdk import registration

manifest = PluginManifest(name="hermcp", key="hermcp", source="user", path=plugin_dir)
manager = PluginManager()
module = manager._load_directory_module(manifest, module_name=module_name or None)
native = registration(module)
assert native is not None and not hasattr(module, 'register')
native(PluginContext(manifest, manager))

# Verify the installed plugin makes the same bundled guide discoverable through
# Hermes' real skill registry, even under the namespaced loader.
skill = manager.find_plugin_skill("hermcp:setup")
assert skill is not None, "setup skill was not registered"
assert skill.resolve() == Path(plugin_dir).resolve() / "skills" / "setup" / "SKILL.md"
assert "name: hermcp-setup" in skill.read_text(encoding="utf-8")
assert "setup" in manager.list_plugin_skills("hermcp")
assert any(entry["name"] == "hermcp:setup" and entry["description"]
           for entry in manager.list_plugin_skill_metadata())

manager.invoke_hook("on_session_end", session_id="run_session1", task_id="run_task1", turn_id="turn1",
                    completed=True, platform="api_server")
prompt = dict(session_key="agent:main:api_server:dm:run_task1", session_id="run_session1",
              request_id="req1", pattern_key="synthetic", command="synthetic-command",
              description="synthetic-rationale", surface="gateway")
manager.invoke_hook("pre_approval_request", **prompt)
manager.invoke_hook("post_approval_response", choice="deny", **prompt)

assert "hermcp" not in sys.modules
import sqlite3
db = sqlite3.connect(os.path.join(os.environ["HERMES_HOME"], "plugin-data", "hermcp", "inbox.db"))
rows = db.execute("SELECT kind, event_payload FROM events WHERE origin='mcp_event' ORDER BY id").fetchall()
legacy = db.execute("SELECT approval_state FROM events WHERE approval_key IS NOT NULL").fetchall()
print(json.dumps({"typed": [[k, json.loads(p)] for k, p in rows], "legacy": [r[0] for r in legacy]}))
"""


@pytest.mark.parametrize("module_name", ["", "hermes_plugins.hermcp__home_0123456789ab"])
def test_hooks_write_session_and_approval_events_under_the_plugin_loader(tmp_path, module_name):
    import hermes_cli

    home = tmp_path / ".hermes"  # the default root under a temporary HOME, so the profile is ``default``
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMCP_", "HERMES_"))}
    env.update(HOME=str(tmp_path), HERMES_HOME=str(home), HERMCP_ENV_FILE=str(tmp_path / "no.env"),
               PYTHONPATH=str(Path(hermes_cli.__file__).resolve().parents[1]))
    done = subprocess.run([sys.executable, "-c", CHILD, str(PLUGIN_DIR), module_name], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert [kind for kind, _ in out["typed"]] == [
        "hermes.session.turn.settled", "hermes.approval.requested", "hermes.approval.decided"], done.stderr[-3000:]
    assert len(out["legacy"]) == 1
    session = out["typed"][0][1]
    assert (session["profile"], session["session_id"], session["turn_id"]) == ("default", "run_session1", "turn1")
    assert out["typed"][2][1]["decision"] == "deny"
    assert "synthetic-command" not in done.stdout and "synthetic-rationale" not in done.stdout
