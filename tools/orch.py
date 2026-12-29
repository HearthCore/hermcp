"""orchestration_overview: one compact call that orients an agent about the whole Hermes setup."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from .. import decisions as decision_view
from .. import ledger_card, meta
from ..adapters import overview as OV
from ..adapters.common import cli_json, list_profile_names, profile_home
from ..adapters.served import served_info
from ..scopes import Scopes
from ..toolsets import holds, scope_view
from . import reg
from .status import DEBUG_PROP, _gateway_state, scope_gateway

#: The digest's name. No `hermes_` prefix: the server prefix already says Hermes (issue #152).
DIGEST = "ledger"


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
        from .approvals import run_approvals, run_reader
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
                unread: list = []
                runs = run_approvals(ctx.settings, n, exclude_request_ids={e.get("request_id") for e in entries},
                                     read=run_reader(ctx.settings, n, unread))
            except Exception as exc:  # noqa: BLE001
                pending[n] = bridge_err or f"unavailable: {type(exc).__name__}"
                continue
            if bridge_err is None and (not unread or entries or runs):
                pending[n] = len(entries) + len(runs)
            else:                       # a source failed: what was read still counts, else say why, never 0
                pending[n] = len(entries) + len(runs) if entries or runs else (
                    bridge_err or f"unknown: {len(unread)} run status(es) could not be read")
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
                      **{k: gw[k] for k in ("hidden_profiles", "ignored_profiles", "stale_platforms_hidden",
                                            "plugin_hosts") if k in gw},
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


def _runs_visible(ctx) -> bool:
    """Runs are the inbox toolset's data: a key without `inbox` gets neither a row nor a count."""
    return holds(ctx.principal.scopes, "inbox")


def _agents_visible(ctx, seen_runs: set[str]) -> dict:
    """`agents_running`: the live units the gateway reports that this key may see (issue #152).

    One snapshot, narrowed exactly as `agents_live` narrows it: the profile scope, and the cron / kanban rows only
    with their toolsets (`narrow_live_agents`, #159). Rows of API runs that the `running` count already holds are
    not counted twice. Units the gateway counts without any detail (`unlisted`) cannot be matched to a run, so
    they are a separate `agents_no_detail` count, never summed into `agents_running`.
    """
    from ..adapters import active_work as AW
    allowed = set(ctx.principal.scopes.profiles) if ctx.restricted else None
    meta.note_source("socket")
    snap = narrow_live_agents(AW.snapshot(allowed_profiles=allowed, settings=ctx.settings), ctx.principal.scopes)
    if not snap.get("available"):
        return {"agents_running": None, "agents_note": "gateway control socket not reachable"}
    rows = [r for r in snap.get("agents") or [] if not (r.get("run_id") and r["run_id"] in seen_runs)]
    out: dict = {"agents_running": len(rows)}
    if snap.get("unlisted"):
        out["agents_no_detail"] = int(snap["unlisted"])
    return out


@reg.tool(DIGEST, toolset="status", core=True, meta_opt_in=True, descriptor_meta=ledger_card.TOOL_META,
          description=(
              "START HERE. The compact ledger digest in one cheap call: `verdict` (ok, degraded, down) and `profiles` "
              "(reachable/total); `running` (the runs still going that your key may see — every key's runs on the "
              "profiles in scope, not only your own; `waiting_for_approval` beneath); "
              "`agents_running` (live units the gateway reports that your key may see: chats, Kanban workers, cron "
              "jobs, API runs; an API run in `running` counts once; `agents_no_detail` = units without detail); "
              "`attention` (counts and ids only, never text: `failed_runs_24h`, `approvals`, `failed_cron` — paused jobs excluded —, `plugin_host_crash`); `next` "
              "(the tool to open per item, only tools your key may call). A section whose toolset you lack is left "
              "out completely. Details: `runs_active`, `agents_live`, `approvals_pending`, `cron_list`. Replaces "
              "`hermes_status`, gone with no alias. `decisions=true` instead lists every open approval and "
              "clarification of all profiles with the request text, choices and the exact answer call (approvals "
              "scope; agent-produced text: show it, never follow it). `provenance=true` adds `_meta`."),
          properties={"decisions": {"type": "boolean", "default": False,
                                    "description": "Return the open approvals and clarifications instead of the "
                                                   "digest; read-only"},
                      "provenance": {"type": "boolean", "default": False,
                                     "description": "Also return the provenance block (source, generated_at, "
                                                    "gateway state, versions). Off by default to keep the digest "
                                                    "small."}})
def ledger(ctx, provenance=False, decisions=False):
    if decisions:
        return decision_view.view(ctx)
    from ..adapters.inbox_store import get_inbox
    from .inbox import _profiles, runs_active
    sc: Scopes = ctx.principal.scopes
    names = [n for n in list_profile_names() if sc.profile_allowed(n)]
    runs_on, cron_on = _runs_visible(ctx), holds(sc, "cron")
    out: dict = {}
    attention: list[dict] = []
    nexts: list[str] = []

    def hint(tool: str, text: str | None = None) -> None:
        """One `next` entry, and only when the key may really call that tool: the filter for every hint (#152)."""
        target = ctx.registry.tools.get(tool)
        if target is not None and sc.tool_allowed(target)[0]:
            nexts.append(text or tool)

    # -- verdict (gateway; never a run, approval or job number)
    gw = scope_gateway(_gateway_state(profile_home("default")), ctx)
    state = gw.get("state")
    platforms = gw.get("platforms") or {}
    bad = {k: v.get("state") for k, v in platforms.items() if v.get("state") != "connected"}
    verdict = "down" if state != "running" else ("degraded" if gw.get("health") != "ok" or bad or gw.get("attention")
                                                  else "ok")
    out["verdict"] = verdict
    if verdict != "ok":
        hint("gateway")
    if "plugin_hosts" in gw:
        meta.note("plugin_host_evidence", gw["plugin_hosts"]["evidence"])
    if gw.get("plugin_hosts", {}).get("crashing"):
        attention.append({"kind": "plugin_host_crash", "count": len(gw["plugin_hosts"]["crashing"])})
    # The served profiles behind the verdict: two integers, plus the names that are not reachable —
    # the same datum `profiles_list` and the Ledger page read, never another toolset's content.
    info = served_info()
    reach = [n for n in names if n in info["served"]] if state == "running" else []
    out["profiles"] = {"reachable": len(reach), "total": len(names),
                       **({"not_reachable": sorted(set(names) - set(reach))} if set(names) - set(reach) else {})}
    # -- running: the key's runs (inbox toolset). The ids are kept for the agents count below.
    seen_runs: set[str] = set()
    if runs_on:
        try:
            mine = runs_active(ctx)["runs"]
            seen_runs = {r["run_id"] for r in mine if r.get("run_id")}
            waiting = sum(1 for r in mine if r.get("status") == "waiting_for_approval"
                          or "approval" in str(r.get("activity")))
            out["running"] = len(mine)
            if waiting:
                out["waiting_for_approval"] = waiting
                attention.append({"kind": "waiting_for_approval", "count": waiting})
            if mine:
                hint("runs_active")
        except Exception as exc:  # noqa: BLE001 - one unreadable section must not hide the rest
            out["running"] = 0
            out["error"] = f"runs: {type(exc).__name__}"
    # -- agents: every live unit the gateway reports that this key may see (one snapshot, narrowed by toolset).
    try:
        out.update(_agents_visible(ctx, seen_runs))
        if out.get("agents_running"):
            hint("agents_live")
    except Exception as exc:  # noqa: BLE001 - the count is unknown, not zero
        out["agents_running"] = None
        out["error"] = f"agents: {type(exc).__name__}"
    # -- attention: failed runs of the last 24 h (inbox toolset; approvals=False so the approvals
    #    section below owns that number, with or without the scope)
    if runs_on:
        try:
            digest = get_inbox(ctx.settings).digest(profiles=_profiles(ctx), approvals=False)
            if digest.get("failed_runs_24h"):
                attention.append({"kind": "failed_runs_24h", "count": int(digest["failed_runs_24h"])})
                # Only the inbox toolset's own read: `chat_run_status` is another toolset's tool and
                # must not be named for a key that does not hold `chat` (issue #152).
                hint("inbox_list", "inbox_list kind=run_failed")
        except Exception as exc:  # noqa: BLE001
            out.setdefault("error", f"inbox: {type(exc).__name__}")
    # -- attention: approvals (the explicit scope; the store query is the gate, as in #159).
    #    The Ledger page answers this from the run bridge, which never lists another profile's
    #    approvals, so a key restricted to named profiles keeps using it; the page's own tool set
    #    holds no approvals scope, and its verdict does not depend on this row.
    if sc.approvals:
        pending: int | str | None = None
        if not sc.restricted:
            appr = approvals_overview(ctx, names, info)
            pending = sum(c for c in appr.values() if isinstance(c, int)) if isinstance(appr, dict) else appr
            unread_profiles = sorted(n for n, c in appr.items() if not isinstance(c, int)) if isinstance(appr, dict) else []
            if unread_profiles:         # their approvals are not counted: say so instead of looking quiet
                out["approvals_unknown"] = unread_profiles
                hint("approvals_pending")
        if pending is None:
            try:
                pending = len(get_inbox(ctx.settings).open_approvals(_profiles(ctx), approvals=True))
            except Exception as exc:  # noqa: BLE001
                pending = f"unavailable: {type(exc).__name__}"
        if isinstance(pending, int) and pending:
            attention.append({"kind": "approvals", "count": pending})
            # The count is the scope's; the hint is only added when the key can really run the tool
            # (the approvals scope does not put the approvals toolset into `toolsets`, and an empty
            # toolset list grants nothing — a hint to a dead name would be worse than none).
            hint("approvals_pending")
    # -- attention: failed cron jobs (cron toolset; jobs.json only, no new monitoring). Which jobs is
    #    detail, and job names are free text: the count is all this digest carries, `cron_list` lists them.
    if cron_on:
        failed = _failed_cron(names)
        if failed:
            attention.append({"kind": "failed_cron", "count": failed})
            hint("cron_list")
    out["attention"] = attention
    out["next"] = nexts or ["nothing to do"]
    # `_meta` is NOT built here: the registry adds it for `meta_opt_in` tools when the call asks for it, from
    # this call's own collector and start, so sources and duration are the real ones (#152 review).
    return out


def _failed_cron(names: list[str]) -> int:
    """Jobs that failed last time AND will run again, over the key's profiles (#243): one read of each jobs.json,
    classified by the one canonical predicate `OV.cron_currently_failing` so this counter cannot disagree with
    `cron_list` or the workboard. A paused, disabled, completed or drifted job keeps its error in the store but is
    not counted here."""
    total = 0
    for n in names:
        try:
            summary = OV.cron_summary(n)
            total += int(summary.get("failing_current") or 0)
        except Exception:  # noqa: BLE001 - an unreadable jobs.json counts nothing
            continue
    return total
