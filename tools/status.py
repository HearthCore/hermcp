"""status toolset: health, version, gateway state, doctor, usage."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .. import meta
from .. import outcome as OC
from ..adapters import overview as OV
from ..adapters import plugin_hosts
from ..adapters.common import cli_text, hermes_scope, list_profile_names, profile_home  # noqa: F401
from ..adapters.served import reachable, served_info, split_profiles
from ..scopes import ACCESS_LEVELS
from ..settings import ignored_profiles
from . import reg

#: What `debug=true` (raw gateway data) needs: the admin level on an unbound key — see `_debug_payload`.
DEBUG_SCOPE = "admin"

DEBUG_PROP = {"type": "boolean", "default": False,
              "description": "Admin only: raw gateway data — process and writer PIDs, stale platform leftovers, "
                             "sources with file ages, and profiles on the host ignore list (HERMCP_PROFILES_IGNORE) "
                             "in the served / parked lists"}


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _version_facts(code_version=None) -> dict:
    """Hermes version and update state, read once (issue #153): the install stamp plus one `hermes --version`.

    `update.available` comes from the line the CLI prints for it, never from the version string: a local
    build says `...dirty`, which is not an update. Without a stamp the first line of the CLI output is the
    version, as `status_version` returned it. The CLI call is the only subprocess here (~0.4 s); everything
    else in `gateway` is file reads. `code_version` is the gateway's own code version from its state file and
    is reported in every tier (it is a version string, not process data).
    """
    stamp = meta.hermes_stamp()
    try:
        out = cli_text(["--version"], timeout=20)
    except Exception as exc:  # noqa: BLE001 - the rest of the answer stays useful
        return {"version": stamp.get("version"), "code_version": code_version, "available": None,
                "checked_at": time.time(), "error": f"hermes --version: {exc}"[:200]}
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    low = out.lower()
    # The running CLI's own line first (what `status_version` returned), the install stamp as the fallback: a
    # binary that answers says which version it is; the stamp is what is on disk.
    facts = {"version": (lines[0] if lines else None) or stamp.get("version"),
             "code_version": code_version,
             "available": True if "update available" in low else (False if "up to date" in low else None),
             "checked_at": time.time()}
    m = re.search(r"^Update available\b.*?(?:run\s+[`'\"]?([^'\"`]+)[`'\"]?)", out, re.I | re.M)
    if m:
        facts["command"] = m.group(1).strip()
    return facts


@reg.tool("gateway", toolset="status", core=True, profile_aware=True, suppress_meta=True,
          description=("The Hermes gateway in one call: `state` and `health` (ok or degraded, from the platforms the "
                       "running gateway reports and from plugin host crash loops; leftovers of dead processes never count), `platforms` "
                       "{connected, total} with `attention` naming only the platforms that need action, `served` "
                       "{reachable, total} profiles (all names when some are not reachable), and `update` "
                       "{version, code_version, available, command}. `plugin_hosts.crashing` names profiles whose plugin "
                       "host keeps exiting (from errors.log, last 10 minutes); such a loop turns an `ok` `health` into "
                       "`degraded`. detail=true adds per-platform state and "
                       "updated_at and `profiles`: model, fallback chain, toolsets, platform_toolsets and "
                       "served/parked per profile (no MCP set, no skill counts — those are their toolsets). "
                       "debug=true (admin) adds PIDs, writer PIDs, stale platform leftovers and the sources with "
                       "their ages. Replaces `hermes_health`, `status_gateway` and `status_version`. "
                       "Read-only, and it carries no provenance block. `agents_running` (the number of live "
                       "agents) is in `ledger`. `capabilities`: per `profile`."),
          properties={"detail": {"type": "boolean", "default": False},
                      "debug": DEBUG_PROP})
def gateway(ctx, detail=False, debug=False):
    # The raw view is decided BEFORE the state is scoped: a call that may not have it never asks `scope_gateway`
    # for the unscoped data in the first place (#153 review).
    raw_ok = debug and _may_read_raw(ctx)
    gw = scope_gateway(_gateway_state(profile_home("default")), ctx, raw_ok)
    # `scope_gateway` keeps `stale_platforms` in full only for a permitted debug (none of them otherwise); raw
    # leftovers with their writer PIDs and reasons are debug material and never leak through detail=true (#153).
    stale_raw = gw.get("stale_platforms") if isinstance(gw, dict) else None
    if isinstance(gw, dict) and not raw_ok:
        stale_raw = gw.pop("stale_platforms", None)
    stale_count = len(stale_raw or {}) or ((gw.get("stale_platforms_hidden") or 0) if isinstance(gw, dict) else 0)
    sp = split_profiles([n for n in list_profile_names() if ctx.principal.scopes.profile_allowed(n)], served_info())
    plats = gw.get("platforms") or {}
    connected = sum(1 for v in plats.values() if isinstance(v, dict) and v.get("state") == "connected")
    reach = sp["reachable_profiles"]
    names = sp["ordered"]
    out: dict = {
        "state": gw.get("state"),
        "health": gw.get("health"),
        "platforms": {"connected": connected, "total": len(plats)},
        "attention": list(gw.get("attention") or []),
        "served": {"reachable": len(reach), "total": len(names),
                   **({"not_reachable": sorted(set(names) - set(reach))} if set(names) - set(reach) else {})},
        "update": _version_facts(gw.get("code_version")),
    }
    out["capabilities"] = OC.capabilities(ctx, gateway_state=gw.get("state"),
                                          profile_reachable=reachable(ctx.profile, served_info()))
    if "plugin_hosts" in gw:
        out["plugin_hosts"] = gw["plugin_hosts"]
    if detail or debug:
        out["platforms"]["state"] = {n: _platform_state(n, gw) for n in plats}
        # How many leftovers of dead gateway processes were hidden: a count, not raw process data, and the
        # Ledger page shows it (#153). The raw entries with writer PIDs stay in `debug`.
        if stale_count:
            out["platforms"]["stale_hidden"] = stale_count
        out["profiles"] = _profile_config(reach if gw.get("state") == "running" else [])
    if debug:
        out.update(_debug_payload(gw, ctx, stale_raw) if raw_ok else _withheld(ctx))
        if raw_ok and ctx.settings.mcp_events and ctx.settings.inbox_watcher and ctx.settings.hermes_home:
            from ..adapters import lifecycle_events

            if lifecycle_events.can_monitor(ctx.principal):
                out["lifecycle"] = lifecycle_events.status_snapshot(Path(ctx.settings.hermes_home), now=time.time())
    return out


def _platform_state(name: str, gw: dict) -> dict:
    """One line per current platform report: state, timestamp, error, attention, config-disabled flag — no PIDs."""
    v = (gw.get("platforms") or {}).get(name) or {}
    row = {"state": v.get("state"), "updated_at": v.get("updated_at")}
    if v.get("needs_attention"):
        row["needs_attention"] = True
    if v.get("error"):
        row["error"] = v["error"]
    if v.get("config_disabled"):
        row["config_disabled"] = v.get("config_disabled_reason") or True
    return row


def _profile_config(names: list[str]) -> dict:
    """Per-profile configuration for `detail`: model, fallbacks, toolsets, adapters, served/parked (issue #153).

    Built from `profile_details` with the MCP set and the skill counts switched OFF at the source: both belong
    to other toolsets (#159), and the adapter is never run for this answer. Only profiles the gateway really
    serves are read — an idle profile's config is not part of a gateway status. `config_source` (an absolute
    path plus a read timestamp) is debug material and stays out.
    """
    if not names:
        return {}
    full = OV.profile_details(names, {"platforms": {}}, with_skills=False, with_mcp=False)
    out: dict = {}
    for n in names:
        d = dict(full.get(n) or {})
        # Belt and braces: the adapter is asked for neither set, and the answer drops them anyway, so no adapter
        # change can leak another toolset's data through this tool (#153/#159).
        for k in ("config_source", "mcp", "skills"):
            d.pop(k, None)
        out[n] = d
    return out


def _raw_denial(ctx) -> str | None:
    """Why this caller may not see the raw view, or None when it may (issue #153 review).

    Operator data needs more than admin access on an unbound key: a key restricted to named profiles inside
    one Hermes home shares everything but conversation data with the other profiles (so `admin_tail` reads
    the key store regardless), and a key bound to ONE profile never gets admin tools. Neither may reach the
    machine's processes through a flag instead.
    """
    sc = ctx.principal.scopes
    if sc.level() <= ACCESS_LEVELS["write"]:
        return f"debug needs the admin access level (this key is {sc.access!r})"
    if sc.bound_profile() is not None:
        return f"debug is operator data; this key is bound to profile {sc.bound_profile()!r}"
    return None


def _may_read_raw(ctx) -> bool:
    """The one permission check: the raw view and the unscoped state are both gated on it."""
    return _raw_denial(ctx) is None


def _withheld(ctx) -> dict:
    return {"debug_withheld": _raw_denial(ctx) or "debug is not available"}


def _debug_payload(gw: dict, ctx, raw_stale: dict | None = None) -> dict:
    """The raw view a caller may see: PIDs, writer PIDs, stale leftovers — admin level, unbound keys only."""
    if not _may_read_raw(ctx):
        return _withheld(ctx)
    out: dict = {"pid": gw.get("pid"), "pid_alive": gw.get("pid_alive"),
                 "restart_requested": gw.get("restart_requested"), "exit_reason": gw.get("exit_reason"),
                 "code_version": gw.get("code_version"),
                 "writer_pids": {n: (v or {}).get("writer_pid")
                                 for n, v in (gw.get("platforms") or {}).items() if isinstance(v, dict)}}
    if raw_stale:
        out["stale_platforms"] = raw_stale
    else:
        out["stale_platforms_hidden"] = gw.get("stale_platforms_hidden")
    # Sources and ages of the files this very call read: the collector `_meta` already fills, not a second read.
    col = meta.current()
    if col is not None:
        now = time.time()
        out["sources"] = list(col.sources)
        out["ages"] = [{"path": p, "age_s": None if m is None else round(now - m, 1)} for p, m in col.files.items()]
    return out


def hide_ignored(gw: dict, debug: bool = False) -> dict:
    """The gateway's served/parked lists name profiles hermcp is told to ignore. By default they are left out
    (`hidden_profiles` counts them); debug=True keeps the raw lists and names them in `ignored_profiles`."""
    skip = ignored_profiles() if isinstance(gw, dict) else set()
    if not skip:
        return gw
    out = dict(gw)
    served = gw.get("served_profiles") if isinstance(gw.get("served_profiles"), list) else []
    parked = gw.get("parked_profiles") if isinstance(gw.get("parked_profiles"), dict) else {}
    named = sorted(skip & (set(served) | set(parked)))
    if debug:
        if named:
            out["ignored_profiles"] = named
        return out
    if served:
        out["served_profiles"] = [p for p in served if p not in skip]
    if parked:
        out["parked_profiles"] = {p: v for p, v in parked.items() if p not in skip}
    if named:
        out["hidden_profiles"] = len(named)
    return out


def hide_stale(gw: dict, debug: bool = False) -> dict:
    """Entries left behind by dead gateway processes stay out of the default views: `stale_platforms` is
    dropped and `stale_platforms_hidden` counts what was left out. debug=True keeps `stale_platforms` in
    full (with `stale_reason`). `health` and `attention` never counted those entries either way."""
    if not isinstance(gw, dict):
        return gw
    stale = gw.get("stale_platforms") if isinstance(gw.get("stale_platforms"), dict) else {}
    if debug or not stale:
        return gw
    out = dict(gw)
    out.pop("stale_platforms", None)
    out["stale_platforms_hidden"] = len(stale)
    return out


def scope_gateway(gw: dict, ctx, debug: bool = False) -> dict:
    """`_scoped_adapters`, plus the key's crashing plugin hosts: named in `plugin_hosts.crashing`, and an `ok`
    `health` becomes `degraded` (#242). Only `ok` is rewritten, so anything already worse stays as it is.
    """
    out = _scoped_adapters(gw, ctx, debug)
    if not isinstance(out, dict):
        return out
    observation = plugin_hosts.observe([n for n in list_profile_names() if ctx.principal.scopes.profile_allowed(n)])
    if observation["crashing"] or observation["evidence"] != "complete":
        out = {**out, "plugin_hosts": observation}
    if observation["crashing"] and out.get("health") == "ok":
        out["health"] = "degraded"
    return out


def _scoped_adapters(gw: dict, ctx, debug: bool = False) -> dict:
    """Profile-restricted keys see only the adapters / served entries of their own profile(s).
    Profiles on the host ignore list are left out of served/parked unless debug=True; stale platform
    entries of dead gateway processes are hidden unless debug=True (restricted keys only count their own)."""
    gw = hide_ignored(gw, debug)
    if not ctx.restricted or not isinstance(gw, dict):
        return hide_stale(gw, debug)
    allowed = set(ctx.principal.scopes.profiles)

    def mine(key: str) -> bool:
        owner, _, _plat = key.rpartition(":")
        return (owner or "default") in allowed
    out = dict(gw)
    for k in ("platforms", "stale_platforms"):
        if isinstance(gw.get(k), dict):
            out[k] = {n: v for n, v in gw[k].items() if mine(n)}
    out["attention"] = [a for a in gw.get("attention") or [] if mine(a)]
    if isinstance(gw.get("served_profiles"), list):
        out["served_profiles"] = [p for p in gw["served_profiles"] if p in allowed]
    if isinstance(gw.get("parked_profiles"), dict):
        out["parked_profiles"] = {p: v for p, v in gw["parked_profiles"].items() if p in allowed}
    out["scoped_to"] = sorted(allowed)
    return hide_stale(out, debug)


_PROBLEM_STATES = {"retrying", "failed", "fatal", "error", "startup_failed"}


def _disabled_by_config(home, name: str) -> str | None:
    """Reason string if config explicitly disables platform `name` (profile prefix `p:` ignored)."""
    base = name.split(":", 1)[-1]
    try:
        from .. import _yaml as yaml
        cfg = yaml.safe_load((home / "config.yaml").read_text()) or {}
    except Exception:  # noqa: BLE001 - unreadable config: don't guess
        return None
    plat = ((cfg.get("gateway") or {}).get("platforms") or {}).get(base)
    if isinstance(plat, dict) and plat.get("enabled") is False:
        return f"gateway.platforms.{base}.enabled is false"
    disabled = (cfg.get("plugins") or {}).get("disabled") or []
    for cand in (base, f"{base}-platform", f"platforms/{base}"):
        if cand in disabled:
            return f"plugin '{cand}' is in plugins.disabled"
    return None


def _stale_reason(v: dict, head: dict) -> str | None:
    """Why a platform entry is NOT a current report of the running gateway (None = current)."""
    wpid = v.get("writer_pid")
    if wpid is None:
        if v.get("error_message") or v.get("needs_attention") or v.get("state") in _PROBLEM_STATES:
            return "no writer_pid on an entry that carries an error (leftover of an earlier process)"
        return None  # e.g. disconnected without error: harmless as before
    if wpid != head.get("pid"):
        return f"writer_pid {wpid} differs from running gateway pid {head.get('pid')}"
    if not _pid_alive(wpid):
        return f"writer process {wpid} is not alive"
    wst, hst = v.get("writer_start_time"), head.get("start_time")
    if wst is not None and hst is not None and wst != hst:
        return f"writer_start_time {wst} differs from gateway start_time {hst} (pid reused)"
    return None


def _gateway_state(home) -> dict:
    """Read-only view of gateway_state.json; the file belongs to the gateway and is never written."""
    p = home / "gateway_state.json"
    try:
        st = json.loads(meta.read_text(p, "gateway-state"))
    except (OSError, ValueError):
        return {"state": "unknown", "detail": "gateway_state.json missing or unreadable"}
    plats, stale, attention = {}, {}, []
    for k, v in (st.get("platforms") or {}).items():
        v = v or {}
        entry = {"state": v.get("state"), "needs_attention": v.get("needs_attention"),
                 "error": v.get("error_message"), "updated_at": v.get("updated_at"),
                 "writer_pid": v.get("writer_pid"), "stale": False}
        reason = _stale_reason(v, st)
        if reason:
            stale[k] = {"stale": True, "stale_reason": reason, "state": v.get("state"),
                        "updated_at": v.get("updated_at"), "writer_pid": v.get("writer_pid"),
                        "error": v.get("error_message")}
            continue
        off = _disabled_by_config(home, k)
        if off:
            entry.update(config_disabled=True, config_disabled_reason=off, needs_attention=False)
        elif v.get("needs_attention") or v.get("state") in _PROBLEM_STATES:
            attention.append(k)
        plats[k] = entry
    gw_alive = _pid_alive(st.get("pid"))
    running = st.get("gateway_state") == "running" and gw_alive
    return {"state": st.get("gateway_state"), "pid": st.get("pid"), "pid_alive": gw_alive,
            "active_agents": st.get("active_agents"), "restart_requested": st.get("restart_requested"),
            "exit_reason": st.get("exit_reason"), "platforms": plats, "stale_platforms": stale,
            "attention": attention, "health": "ok" if running and not attention else "degraded",
            "served_profiles": st.get("served_profiles"), "parked_profiles": st.get("parked_profiles"),
            "code_version": st.get("code_version"), "state_updated_at": st.get("updated_at")}


@reg.tool("agents_live", toolset="status", core=True,
          description=("Which agents are running, in one call (`ledger` gives the count `agents_running`). One row "
                       "per unit of work in the gateway, whatever started it: chat turns, cron "
                       "jobs, kanban workers, delegations. Per row: `kind`, `profile`, `source`, `session_ref` (short "
                       "hash), `run_id` (API runs), `session_id`, `session_title` (live from the session database), "
                       "`started_by` (client or agent), `elapsed_s`, `idle_s`, `model`, `current_tool`, `pid`, for cron "
                       "`job_id`, `wedged`, `restart_safe`; unknown is null. A managed unit adds `resolution_source` and "
                       "`pid_verified` (did the named pid really run that session; false = contradiction, null = not "
                       "checkable). Totals: `count`, `by_kind`, `by_profile`; `unlisted` > 0 means the gateway counts "
                       "agents it gives no detail for (kind api / deferred). Read-only from the gateway's control "
                       "socket; unreachable means `available` is false with the reason. The same list is in the plan of "
                       "gateway_restart. `goal`, `model` and `current_tool` are untrusted data. Profile-restricted keys "
                       "see only rows of their own profiles."),
          properties={"profile": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
                                  "description": "Only this profile's work (default: all served profiles)"}})
def agents_live(ctx, profile=None):
    from ..adapters import active_work as AW
    from .orch import narrow_live_agents
    allowed = set(ctx.principal.scopes.profiles) if ctx.restricted else None
    if profile and allowed is not None and profile not in allowed:
        from ..registry import ToolError
        raise ToolError("forbidden", f"profile {profile!r} not in key scope (allowed: {', '.join(sorted(allowed))})")
    meta.note_source("socket")
    snap = AW.snapshot(allowed_profiles=allowed, profile=profile, settings=ctx.settings)
    # A managed unit runs a Kanban worker and a cron row a cron job: those rows, and every count derived
    # from them, exist only for a key that holds the toolset (issue #159).
    return narrow_live_agents(snap, ctx.principal.scopes)


@reg.tool("status_doctor", toolset="status",
          description=("Run `hermes doctor` (read-only diagnosis, can take up to 90 s) for a profile and return the last "
                       "`max_chars` characters of its report as free text. It may contain paths and configuration "
                       "details; never repeat secrets."),
          properties={"max_chars": {"type": "integer", "minimum": 500, "maximum": 60000, "default": 12000}},
          profile_aware=True)
def status_doctor(ctx, max_chars: int = 12000):
    out = cli_text(["doctor"], profile=ctx.profile, timeout=90, ok_codes=(0, 1))
    return {"report": out[-max_chars:], "truncated": len(out) > max_chars}


@reg.tool("status_usage", toolset="status", profile_aware=True,
          description=("Usage and cost report (`hermes insights`) for the last N days as free text (last 20000 "
                       "characters)."),
          properties={"days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7}})
def status_usage(ctx, days: int = 7):
    return {"report": cli_text(["insights", "--days", str(days)], profile=ctx.profile, timeout=60)[-20000:]}
