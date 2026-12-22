"""orchestration_overview: one compact call that orients an agent about the whole Hermes setup."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from .. import meta
from ..adapters import overview as OV
from ..adapters.common import cli_json, list_profile_names, profile_home
from ..adapters.served import served_info
from ..toolsets import holds, scope_view
from . import reg
from .status import DEBUG_PROP, _gateway_state, scope_gateway


def _plugins_config_summary() -> dict:
    cfg = OV.raw_config("default").get("plugins")
    cfg = cfg if isinstance(cfg, dict) else {}
    return {"source": "config.yaml plugins.enabled / plugins.disabled (bundled auto-enabled plugins are not listed "
                      "here; pass plugins_exact=true or use plugins_list for the runtime status)",
            "enabled_in_config": sorted(cfg.get("enabled") or [])[:80], "disabled_in_config_count": len(cfg.get("disabled") or [])}


def _plugins_summary() -> dict:
    data = cli_json(["plugins", "list", "--json"], None, 60)
    by: dict[str, int] = {}
    for p in data:
        by[p.get("status") or "?"] = by.get(p.get("status") or "?", 0) + 1
    return {"total": len(data), "by_status": by,
            "enabled": sorted(p["name"] for p in data if p.get("status") == "enabled")[:60]}


def _kanban_summary() -> dict:
    return {"config": OV.kanban_config("default"), "boards": OV.kanban_boards()}


def approvals_overview(ctx, names, info):
    """Pending approvals per reachable profile (counts), or the reason the key cannot see them."""
    if ctx.principal.scopes.approvals and not (ctx.restricted and "default" in names):
        pending = {}
        from ..adapters.served import reachable
        from ..bridge import call as bridge_call, entries_for_profile, resolve as bridge_resolve, socket_path
        from ..settings import hermes_home
        from .approvals import run_approvals
        for n in names:
            if reachable(n, info) is not True:
                continue
            entries, bridge_err = [], None
            try:
                # Same resolver as the approvals tools: on a multiplex gateway every profile answers
                # on the launch home's shared socket, which lists ALL profiles' approvals.
                target = bridge_resolve(n, own_socket=socket_path(profile_home(n)), root_home=hermes_home(),
                                        known_profiles=names)
                resp = bridge_call(target.socket, {"op": "list", "key_id": ctx.principal.id})
                if not resp.get("ok"):
                    bridge_err = f"error: {resp.get('error')}"
                else:
                    entries = resp.get("pending", [])
                    if target.shared:      # one socket, every profile's approvals: count only this profile's
                        entries = entries_for_profile(entries, n)
            except Exception as exc:  # noqa: BLE001
                bridge_err = f"unavailable: {type(exc).__name__}"
            try:
                # Same set approvals_pending counts: bridge entries plus the run approvals the run still confirms,
                # each request counted once.
                runs = run_approvals(ctx.settings, n, exclude_request_ids={e.get("request_id") for e in entries})
            except Exception as exc:  # noqa: BLE001
                pending[n] = bridge_err or f"unavailable: {type(exc).__name__}"
                continue
            if bridge_err is None:
                pending[n] = len(entries) + len(runs)
            else:                                  # bridge down: runs still count, the bridge reason shows if none
                pending[n] = len(runs) if runs else bridge_err
        meta.note_source("socket")
        return pending
    return ("not visible: key lacks the approvals scope, or it is a profile-restricted key bound to "
            "the launch home (default), whose socket is shared with every profile in multiplex mode; "
            "approvals_pending returns such a key its own rows")


@reg.tool("orchestration_overview", toolset="status", core=True,
          description=("Orientation in ONE call before you orchestrate (delegate, dispatch, coordinate agents), "
                       "compact, with provenance in `_meta`: who can do work and who dispatches it. Profiles (model, fallback "
                       "models, served / parked, live adapters, MCP servers, toolsets, effective skill counts per "
                       "platform), kanban config (orchestrator_profile, default_assignee, dispatch_profiles) and boards, cron summary (active / paused / jobs whose last run "
                       "failed), plugin summary, MCP servers of the default profile, gateway platforms with "
                       "updated_at and writer_pid (leftovers of dead gateway processes are hidden and counted in "
                       "`stale_platforms_hidden`; debug=true lists them with stale=true and adds per-profile "
                       "`adapters_stale`), pending approvals (needs the approvals scope) and "
                       "runs that are still going. A section that cannot be read is reported in `section_errors` "
                       "and never hides the others. skills=false skips the skill counts (faster). Which client session "
                       "started which run is not here: clients_overview."),
          properties={"skills": {"type": "boolean", "default": True}, "debug": DEBUG_PROP,
                      "plugins_exact": {"type": "boolean", "default": False,
                                        "description": "run `hermes plugins list` for exact runtime status (about 7 s)"}})
def orchestration_overview(ctx, skills=True, plugins_exact=False, debug=False):
    errors: dict[str, str] = {}
    out: dict = {}
    gw = scope_gateway(_gateway_state(profile_home("default")), ctx, debug)
    names = [n for n in list_profile_names() if ctx.principal.scopes.profile_allowed(n)]
    info = served_info()
    sc = ctx.principal.scopes
    # Every section that carries another toolset's data is built in ITS view, never in the key's whole
    # profile scope: a key without the toolset reads nothing of it, a single-toolset key only its own
    # profile (issue #159). `*` keys keep exactly what they had.
    cron_profiles = scope_view(sc, "cron", names).profiles
    kanban_on = holds(sc, "kanban")
    plugins_on = holds(sc, "plugins")
    mcp_on = holds(sc, "mcp")
    skills_on = bool(skills) and holds(sc, "skills")

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_plug = meta.submit(ex, (lambda: {"hidden": "plugin inventory is global; use plugins_list (own profile)"})
                             if (ctx.restricted or not plugins_on)
                             else (_plugins_summary if plugins_exact else _plugins_config_summary))
        f_kan = meta.submit(ex, (lambda: {"hidden": "kanban config and boards are global; use kanban_list (own tasks)"})
                            if (ctx.restricted or not kanban_on) else _kanban_summary)
        # with_mcp gates the MCP read at the source: without the mcp toolset the set is never built (F1, #159)
        f_prof = meta.submit(ex, OV.profile_details, names, gw, with_skills=skills_on, debug=debug,
                             with_mcp=mcp_on)
        for key, fut in (("plugins", f_plug), ("kanban", f_kan), ("profiles", f_prof)):
            try:
                out[key] = fut.result()
            except Exception as exc:  # noqa: BLE001
                errors[key] = f"{type(exc).__name__}: {str(exc)[:200]}"

    if "profiles" in out:                         # compact rows instead of the full detail dicts
        rows = {}
        for n, d in out["profiles"].items():
            sk = d.get("skills") or {}
            row = {"model": d["model"], "provider": d["provider"],
                   "fallback": [f"{e.get('provider')}/{e.get('model')}" for e in d["fallback_chain"]],
                   "served": d["served"], "parked": d["parked"],
                   "adapters_connected": d["adapters"]["connected"],
                   "toolsets": d["toolsets"], "platform_toolsets": sorted(d["platform_toolsets"])}
            # The MCP server set and the skill counts are other toolsets' data: no fields, no counts
            # without them (model names, fallback chains and configured toolset names stay visible).
            if mcp_on:
                row.update(mcp_enabled=d["mcp"]["enabled"], mcp_disabled_count=len(d["mcp"]["disabled"]))
            if skills_on:
                row.update(skills_total=sk.get("total"), skills_effective=sk.get("effective_by_platform"),
                           **({"skills_error": sk["error"]} if sk.get("error") else {}))
            if debug:
                row["adapters_stale"] = d["adapters"].get("stale_entries", [])
            rows[n] = row
        out["profiles"] = rows
    try:
        if not cron_profiles:
            out["cron"] = {"hidden": "cron jobs need the cron toolset"}
        else:
            crons = {"default": OV.cron_summary("default")} if "default" in cron_profiles else {}
            for n in cron_profiles:
                if n != "default":
                    c = OV.cron_summary(n)
                    if c.get("jobs"):
                        crons[n] = c
            out["cron"] = crons
    except Exception as exc:  # noqa: BLE001
        errors["cron"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    if mcp_on:
        try:
            out["mcp_default"] = OV.mcp_sets(OV.raw_config(names[0] if ctx.restricted else "default"))
        except Exception as exc:  # noqa: BLE001
            errors["mcp"] = str(exc)[:200]
    else:
        errors["mcp"] = "mcp servers need the mcp toolset"

    out["gateway"] = {"state": gw.get("state"), "pid": gw.get("pid"), "pid_alive": gw.get("pid_alive"),
                      "health": gw.get("health"), "active_agents": gw.get("active_agents"),
                      "code_version": gw.get("code_version"), "attention": gw.get("attention"),
                      "served_profiles": gw.get("served_profiles"), "parked_profiles": gw.get("parked_profiles"),
                      **{k: gw[k] for k in ("hidden_profiles", "ignored_profiles", "stale_platforms_hidden") if k in gw},
                      "served_source": {"status": info["status"], "reason": info["reason"]},
                      "platforms": {**{k: {"state": v["state"], "updated_at": v["updated_at"],
                                           "writer_pid": v["writer_pid"], "stale": False,
                                           **({"config_disabled": True} if v.get("config_disabled") else {})}
                                       for k, v in (gw.get("platforms") or {}).items()},
                                    **{k: {"state": v["state"], "updated_at": v["updated_at"],
                                           "writer_pid": v["writer_pid"], "stale": True,
                                           "stale_reason": v["stale_reason"]}
                                       for k, v in (gw.get("stale_platforms") or {}).items()}}}
    out["approvals_pending"] = approvals_overview(ctx, names, info)
    try:
        from .inbox import runs_active
        if not holds(ctx.principal.scopes, "inbox"):
            out["runs_active"] = {"hidden": "runs need the inbox toolset"}
        else:
            r = runs_active(ctx)
            out["runs_active"] = {"count": r["count"], "runs": r["runs"][:10]}
    except Exception as exc:  # noqa: BLE001
        errors["runs_active"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    if errors:
        out["section_errors"] = errors
    return out


# A live agent row of that kind is another toolset's data: without the toolset no row and no count.
# `managed` is the gateway's out-of-process session worker (gateway/session_runtime_workers.py: `'kind':
# 'managed'` per live entry of `_managed_workers`), and a Kanban turn is exactly the case that always
# runs that way: `policy_if_managed` returns the policy unconditionally when `policy.kanban_json is not
# None` (gateway/session_managed_worker.py). Its row is therefore the Kanban worker's.
_KIND_TOOLSET = {"cron": "cron", "managed": "kanban"}


def narrow_live_agents(snap: dict, scopes) -> dict:
    """The `agents_live` answer without the rows (and counts) of toolsets the key does not hold.

    Rows are dropped before the counts are recomputed, so `count`, `by_kind`, `by_profile` and
    `active_agents` describe exactly the rows that remain (issue #159).
    """
    if not isinstance(snap, dict) or not snap.get("available"):
        return snap
    rows = list(snap.get("agents") or [])
    kept = [r for r in rows if not (owner := _KIND_TOOLSET.get(str(r.get("kind") or ""))) or holds(scopes, owner)]
    if len(kept) == len(rows):
        return snap
    by_kind: dict[str, int] = {}
    by_profile: dict[str, int] = {}
    for r in kept:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        if r.get("profile"):
            by_profile[r["profile"]] = by_profile.get(r["profile"], 0) + 1
    out = dict(snap)
    out.update(agents=kept, count=len(kept), by_kind=by_kind, by_profile=by_profile)
    if isinstance(out.get("active_agents"), int):
        out["active_agents"] = len(kept) + (out.get("unlisted") or 0)
    out["hidden_by_toolset"] = len(rows) - len(kept)
    return out


def _without_run_counts(digest: dict) -> dict:
    """The digest without the run half: no unread count by kind, no backlog, no failed-run number.

    Approvals still count when the key holds them (they are the approvals toolset's own data); the
    rest of the digest is run traffic and belongs to the inbox toolset (issue #159).
    """
    if not isinstance(digest, dict):
        return digest
    out = dict(digest)
    out.pop("unread", None)
    out.pop("unread_by_kind", None)
    out.pop("older_unread", None)
    out.pop("failed_runs_24h", None)
    out.setdefault("approvals_waiting", 0)      # the approvals half stays a count, never a row
    out["hidden"] = "inbox events need the inbox toolset"
    return out


def _runs_visible(ctx) -> bool:
    """Runs are the inbox toolset's data: a key without `inbox` gets neither a row nor a count."""
    return holds(ctx.principal.scopes, "inbox")


def _without_kind(digest: dict, kind: str) -> dict:
    """Drop one kind from a live-agents digest and keep its counts consistent with the rows left."""
    if not isinstance(digest, dict) or not digest.get("available"):
        return digest
    by_kind = dict(digest.get("by_kind") or {})
    gone = by_kind.pop(kind, 0)
    if not gone:
        return digest
    out = dict(digest)
    out["by_kind"] = by_kind
    if isinstance(out.get("agents"), int):
        out["agents"] = max(0, out["agents"] - gone)
    return out


def _drop_kind(runs_block: dict, kind: str) -> None:
    """A runs block counts a kind it may not show: remove the count, keep the rest of the block."""
    for key in ("by_kind", "kinds"):
        if isinstance(runs_block.get(key), dict):
            runs_block[key].pop(kind, None)


@reg.tool("hermes_status", toolset="status", core=True,
          description=("START HERE. Level-0 digest in one cheap call (well under 1 KB): `verdict` (ok, degraded, down), "
                       "gateway state and platforms that are not connected, how many profiles are reachable, runs still "
                       "going: `runs.mine` (started with your key; admin keys also see `other_keys`) and `gateway_agents` (everything the "
                       "gateway itself runs, by kind, with `idle_5m` / `wedged` when something has been silent), pending approvals (counts, needs the approvals scope) "
                       "and YOUR inbox: unread events by kind, `older_unread` backlog and failed runs of the last 24 h. "
                       "Counts only, never event text. `next` names the tool to call for whatever needs attention; "
                       "details live one level down (inbox_poll, runs_active, approvals_pending, status_gateway), the "
                       "whole setup in orchestration_overview, per-profile configuration in hermes_health "
                       "detail=true."),
          properties={"consumer": {"type": "string", "minLength": 1, "maxLength": 48,
                                   "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:@/-]*$",
                                   "description": "Same consumer label you pass to inbox_poll (see there)"}})
def hermes_status(ctx, consumer=None):
    from ..adapters.inbox_store import get_inbox
    from .inbox import _approvals, _consumer, _profiles, runs_active
    gw = scope_gateway(_gateway_state(profile_home("default")), ctx)
    info = served_info()
    names = [n for n in list_profile_names() if ctx.principal.scopes.profile_allowed(n)]
    reach = [n for n in names if n in info["served"]] if gw.get("state") == "running" else []
    platforms = gw.get("platforms") or {}
    bad = {k: v.get("state") for k, v in platforms.items() if v.get("state") != "connected"}
    state = gw.get("state")
    verdict = "down" if state != "running" else ("degraded" if gw.get("health") != "ok" or bad or gw.get("attention")
                                                  else "ok")
    out: dict = {"verdict": verdict,
                 "gateway": {"state": state, "pid": gw.get("pid"),
                             "platforms_connected": len(platforms) - len(bad), "platforms_total": len(platforms),
                             **({"not_connected": bad} if bad else {}),
                             **({"attention": gw.get("attention")} if gw.get("attention") else {})},
                 "profiles": {"reachable": len(reach), "total": len(names),
                              **({"not_reachable": sorted(set(names) - set(reach))} if set(names) - set(reach) else {})}}
    try:
        from ..adapters import active_work as AW
        runs_on = _runs_visible(ctx)         # the inbox toolset owns the runs: no row, no count without it
        if not runs_on:
            out["runs"] = {"hidden": "runs need the inbox toolset"}
        else:
            mine = runs_active(ctx)["runs"]
            out["runs"] = {"mine": len(mine),
                           "waiting_for_approval": sum(1 for r in mine if "approval" in str(r.get("activity"))
                                                       or r.get("status") == "waiting_for_approval")}
            if ctx.principal.scopes.access == "admin":     # other keys' runs started through hermcp (counts only)
                allr = get_inbox(ctx.settings).running(key_id=None)
                out["runs"]["other_keys"] = max(0, len(allr) - len(mine))
        ga = AW.health_digest(
            AW.snapshot(allowed_profiles=set(ctx.principal.scopes.profiles) if ctx.restricted else None,
                        settings=ctx.settings, resolve=False))     # counts only: no per-row metadata
        # A cron row in the live list is the cron toolset's data: it is left out of every count when
        # the key does not hold cron (issue #159).
        cron_on = holds(ctx.principal.scopes, "cron")
        if not cron_on:
            ga = _without_kind(ga, "cron")
            _drop_kind(out.get("runs") or {}, "cron")
        out["gateway_agents"] = ga
    except Exception as exc:  # noqa: BLE001
        out["runs"] = {"error": f"{type(exc).__name__}"}
    appr = approvals_overview(ctx, names, info)
    if isinstance(appr, dict):
        counts = {n: c for n, c in appr.items() if isinstance(c, int) and c}
        out["approvals_pending"] = {"total": sum(counts.values()), **({"by_profile": counts} if counts else {})}
    else:
        out["approvals_pending"] = "not visible to this key"
    scoped = _approvals(ctx)                 # query-level: no approval row, id or count without the scope
    out["inbox"] = get_inbox(ctx.settings).digest(profiles=_profiles(ctx), consumer=_consumer(ctx, consumer),
                                                  approvals=scoped)
    if not _runs_visible(ctx):
        # The digest counts run events; without the inbox toolset those counts would advertise rows
        # the key may not read, so the whole run half of the digest is absent (issue #159).
        out["inbox"] = _without_run_counts(out["inbox"])
    try:                                    # Teil 4: the open approvals themselves, not just a count
        waiting = get_inbox(ctx.settings).open_approvals(_profiles(ctx), approvals=scoped)
        if waiting:
            rows = [{k: a[k] for k in ("approval_key", "ts", "profile", "surface") if a.get(k)} for a in waiting[:10]]
            if ctx.principal.scopes.approvals:   # the text of what would run needs the explicit scope
                rows = [r | {k: a[k] for k in ("summary",) if a.get(k)}
                        | {"action": a.get("action"), "run_id": a.get("run_id"), "session_key": a.get("session_key")}
                        for r, a in zip(rows, waiting)]
            out["inbox"]["open_approvals"] = rows
    except Exception:  # noqa: BLE001
        pass
    nxt = []
    if verdict != "ok":
        nxt.append("status_gateway")
    if out["inbox"].get("unread"):
        nxt.append("inbox_poll")
    if out["inbox"].get("approvals_waiting"):
        nxt.append("approval_detail <approval_key> (state, decision, protocol)")
    if out["inbox"].get("older_unread"):
        nxt.append("inbox_ack all=true (or inbox_poll include_older=true)")
    if out["inbox"].get("failed_runs_24h"):
        nxt.append("inbox_list kind=run_failed, then chat_run_status <run_id>")
    if isinstance(out["approvals_pending"], dict) and out["approvals_pending"]["total"]:
        nxt.append("approvals_pending")
    ga = out.get("gateway_agents") or {}
    if ga.get("idle_5m") or ga.get("wedged"):
        nxt.append("agents_live (idle_s / wedged per agent)")
    if out["runs"].get("mine"):
        nxt.append("runs_active")
    out["next"] = nxt or ["nothing needs attention"]
    return out
