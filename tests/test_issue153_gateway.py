"""`gateway` — the one status tool (#153).

`hermes_health`, `status_gateway` and `status_version` are merged into one `gateway` with no aliases and no
`hermes_` prefix. These tests hold the contract the card asked for:

* the old three names are gone from the registry (an unknown-tool error, not an alias);
* the default answer is compact: state/health, `platforms {connected,total}`, `attention`, `served`, `update` —
  and it carries neither per-platform state, nor `profiles`, nor a PID;
* `detail=true` adds per-platform state/timestamps and the permitted profile configuration (model, fallbacks,
  toolsets, platform_toolsets) — and no MCP set, no skill counts, no `config_source`;
* `debug=true` (detail implied) adds PIDs, writer PIDs, stale leftovers and source ages — and only for an admin
  key that is not bound to a single profile;
* no tier leaks forbidden content: PIDs, `config_source`, raw stale reasons, the ignored profile names;
* the version/update line is read once, and `available` comes from the CLI's own line, never from "dirty";
* `ledger`'s `next` names `gateway` (not `status_gateway`) when the verdict is not ok.
"""
import json
import os
import subprocess
import time

from hermcp.registry import Principal, ToolError
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all

PROFILE = "p1"
OTHER = "p2"


def rig(home):
    from hermcp.registry import install_meta_tools
    reg = load_all()
    if "hermes_search_tools" not in reg.tools:
        install_meta_tools(reg)
    st = load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_PROFILES": f"{PROFILE},{OTHER}"})

    def admin():
        return Principal("adm", "adm", Scopes(access="admin"))

    def call(tool, /, principal=None, **args):
        return reg.invoke(tool, args, principal or admin(), st, None)

    def ok(tool, /, principal=None, **args):
        r = call(tool, principal=principal, **args)
        assert r["ok"], r
        return r["result"]

    call.ok, call.invoke, call.reg, call.st, call.admin = ok, call, reg, st, admin
    return call


def _state(home, *, running=True, platforms=None, served=None, stale_writer=7):
    me = os.getpid()
    plats = platforms if platforms is not None else {
        "telegram": {"state": "connected", "writer_pid": me, "writer_start_time": 1, "updated_at": "2026-12-20T10:00:00Z"},
        "email": {"state": "disconnected", "writer_pid": me, "writer_start_time": 1, "updated_at": "2026-12-20T10:05:00Z",
                  "needs_attention": True, "error_message": "smtp boom"},
        "push": {"state": "retrying", "writer_pid": stale_writer, "writer_start_time": 5,
                 "updated_at": "2026-12-01T00:00:00Z", "error_message": "leftover"},
    }
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": me, "start_time": 1, "gateway_state": "running" if running else "stopped",
        "platforms": plats, "served_profiles": served if served is not None else [PROFILE],
        "parked_profiles": {}, "code_version": "0.1.0+build", "active_agents": 3,
        "restart_requested": False, "updated_at": "2026-12-20T10:00:00Z",
    }))
    for n in (PROFILE, OTHER):
        (home / "profiles" / n).mkdir(parents=True, exist_ok=True)
        (home / "profiles" / n / "config.yaml").write_text("model:\n  default: m-%s\n" % n)


def _reader(tset=("status",)):
    return Principal("r", "r", Scopes(access="read", toolsets=list(tset), profiles=["*"]))


# ---- the old names are gone, no alias --------------------------------------------------------------
def test_the_three_old_names_are_unknown(home):
    r = rig(home)
    _state(home)
    for name in ("hermes_health", "status_gateway", "status_version"):
        res = r.invoke(name, principal=r.admin())
        assert res["ok"] is False and res["error"]["code"] == "unknown_tool", name
    assert "gateway" in r.reg.tools


def test_gateway_is_core_status_read_only(home):
    r = rig(home)
    t = r.reg.tools["gateway"]
    assert t.toolset == "status" and t.core is True and t.access == "read"
    assert t.descriptor()["annotations"]["readOnlyHint"] is True
    assert t.annotations.title == "Gateway status"


# ---- default: compact ---------------------------------------------------------------------------
def test_default_is_compact(home):
    r = rig(home)
    _state(home)
    out = r.ok("gateway")
    assert out["state"] == "running"
    assert out["health"] == "degraded"                     # email needs attention
    assert out["platforms"] == {"connected": 1, "total": 2}  # leftover `push` is not a platform
    assert out["attention"] == ["email"]
    assert out["served"]["reachable"] == 1                  # only p1 is served
    assert out["served"]["total"] >= 3 and PROFILE not in (out["served"].get("not_reachable") or [])
    assert out["update"]["version"] and out["update"]["available"] in (True, False, None)
    # nothing detail-shaped in the default answer
    assert "state" not in out["platforms"] and "profiles" not in out
    body = {k: v for k, v in out.items() if k != "_meta"}        # `_meta.gateway_pid` is provenance, not this
    blob = json.dumps(body)
    for forbidden in ('"pid"', "writer_pid", "config_source", "stale_reason", "stale_platforms"):
        assert forbidden not in blob, forbidden
    assert len(json.dumps(body)) < 1000                  # a compact answer, not the old 1.6 KB block


# ---- detail: per-platform + permitted profile config ---------------------------------------------
def test_detail_adds_platform_state_and_profile_config(home):
    r = rig(home)
    _state(home)
    out = r.ok("gateway", detail=True)
    st = out["platforms"]["state"]
    assert st["telegram"]["state"] == "connected" and st["telegram"]["updated_at"].startswith("2026-12-20")
    assert st["email"]["needs_attention"] is True and st["email"]["error"] == "smtp boom"
    assert "push" not in st and out["platforms"]["stale_hidden"] == 1
    assert PROFILE in out["profiles"]
    row = out["profiles"][PROFILE]
    assert "model" in row and "fallback_chain" in row and "toolsets" in row
    # the fields #153 keeps out of every tier
    blob = json.dumps(out)
    for forbidden in ("config_source", '"mcp"', '"skills"', "writer_pid", '"pid"'):
        assert forbidden not in blob, forbidden


def test_detail_reads_no_profile_config_when_the_gateway_is_down(home):
    r = rig(home)
    _state(home, running=False)
    out = r.ok("gateway", detail=True)
    assert out["state"] == "stopped" and out["profiles"] == {}
    # the per-platform rows are the last reports the file holds, but no per-profile config is read for a gateway
    # that serves nothing (#153 — an idle profile's config is not part of a gateway status)
    assert "telegram" in out["platforms"]["state"]

# ---- debug: admin, unbound only -------------------------------------------------------------------
def test_debug_needs_admin_on_an_unbound_key(home):
    r = rig(home)
    _state(home)
    adm = r.ok("gateway", debug=True)
    assert adm["pid"] == os.getpid() and adm["pid_alive"] is True
    assert adm["writer_pids"]["telegram"] == os.getpid()
    assert set(adm["stale_platforms"]) == {"push"}
    assert adm["stale_platforms"]["push"]["stale_reason"]
    assert adm["code_version"] == "0.1.0+build"
    assert "sources" in adm and "ages" in adm and adm["profiles"]      # debug implies detail

    # a read key: not admin — the raw view is withheld with the reason, never silently empty
    loose = r.ok("gateway", debug=True, principal=_reader())
    assert "pid" not in loose and "stale_platforms" not in loose and "writer_pids" not in loose
    assert "admin" in loose["debug_withheld"]

    # a write key: still not admin
    wr = Principal("w", "w", Scopes(access="write"))
    w = r.ok("gateway", debug=True, principal=wr)
    assert "pid" not in w and "writer_pids" not in w and "admin" in w["debug_withheld"]

    # an admin key BOUND to one profile: never gets operator process data
    bound = Principal("b", "b", Scopes(access="admin", profiles=[PROFILE]))
    b = r.ok("gateway", debug=True, principal=bound)
    assert "pid" not in b and "writer_pids" not in b and "stale_platforms" not in b
    assert "bound to profile" in b["debug_withheld"]


def test_debug_source_and_ages_come_from_this_calls_collector(home):
    r = rig(home)
    _state(home)
    out = r.ok("gateway", debug=True)
    assert "gateway-state" in out["sources"]
    paths = [a["path"] for a in out["ages"]]
    assert any(p.endswith("gateway_state.json") for p in paths)
    assert all(a["age_s"] is None or a["age_s"] >= 0 for a in out["ages"])


# ---- no forbidden content in any tier ------------------------------------------------------------
def test_no_tier_leaks_a_pid_or_the_ignored_names(home, monkeypatch):
    r = rig(home)
    monkeypatch.setenv("HERMCP_PROFILES_IGNORE", "p2")
    _state(home, served=[PROFILE, OTHER])
    for args in ({}, {"detail": True}, {"debug": True}):
        out = r.ok("gateway", **args)
        blob = json.dumps(out)
        assert "p2" not in out["served"].get("not_reachable", []), args
        assert "config_source" not in blob, args
        if not args.get("debug"):
            assert "writer_pid" not in blob, args


# ---- update parsing: the CLI's own line ----------------------------------------------------------
def test_update_available_comes_from_the_cli_line(home, monkeypatch):
    r = rig(home)
    _state(home)
    from hermcp.tools import status as status_tools

    monkeypatch.setattr(status_tools, "cli_text",
                        lambda args, **kw: "Hermes Agent v1.2.3+4.gabc.dirty\nUpdate available: run `hermes update`\n")
    out = r.ok("gateway")
    assert out["update"]["available"] is True and out["update"]["command"] == "hermes update"
    assert out["update"]["version"].startswith("Hermes Agent v1.2.3")

    monkeypatch.setattr(status_tools, "cli_text",
                        lambda args, **kw: "Hermes Agent v1.2.3+4.gabc.dirty\n")
    out = r.ok("gateway")
    assert out["update"]["available"] is None      # "dirty" is not "update available"
    assert out["update"]["version"].startswith("Hermes Agent v1.2.3")


def test_update_reads_the_cli_exactly_once(home, monkeypatch):
    r = rig(home)
    _state(home)
    from hermcp.tools import status as status_tools
    calls = []
    monkeypatch.setattr(status_tools, "cli_text", lambda args, **kw: calls.append(args) or "Hermes Agent v9\n")
    r.ok("gateway", detail=True, debug=True)
    assert calls == [["--version"]]                # one subprocess for the whole answer (#153)


def test_a_failing_cli_still_answers(home, monkeypatch):
    r = rig(home)
    _state(home)
    from hermcp.tools import status as status_tools
    monkeypatch.setattr(status_tools, "cli_text", lambda args, **kw: (_ for _ in ()).throw(RuntimeError("nope")))
    out = r.ok("gateway")
    assert out["state"] == "running" and out["update"]["available"] is None
    assert "hermes --version" in out["update"]["error"]


# ---- ledger's next hint names gateway ------------------------------------------------------------
def test_ledger_next_names_gateway_not_the_old_tool(home):
    r = rig(home)
    _state(home, running=False)                    # down: the verdict is not ok, so a gateway hint is owed
    out = r.ok("ledger", principal=Principal("k", "k", Scopes(access="admin", toolsets=["status"])))
    assert "gateway" in out["next"] and "status_gateway" not in out["next"]


def test_ledger_next_omits_gateway_when_the_key_cannot_call_it(home):
    r = rig(home)
    _state(home, running=False)
    # the digest itself needs the status toolset; deny the tool and the `next` filter must not name it (#152)
    out = r.ok("ledger", principal=Principal("k", "k", Scopes(access="admin", toolsets=["status"],
                                                             deny_tools=["gateway"])))
    assert "gateway" not in out["next"]
