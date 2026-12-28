"""workboard: one read of what is going on, for the Workboard view (and any client, as JSON).

It opens no new door. Every section is the answer of an existing tool, asked only when this key may call that
tool, for a profile the key may name, and redacted as that tool's answer. Workstreams are the exception that has
no tool of its own: only the key's own ones, their runs behind `runs_active`, their cards behind `kanban_list`.
"""
from __future__ import annotations

import stat
import time
from dataclasses import replace
from typing import Any

from .. import workboard_card
from ..adapters import named_chats
from ..adapters import overview as OV
from ..adapters.common import list_profile_names, profile_home
from ..adapters.inbox_store import FAILURE_KINDS, get_inbox
from ..adapters.served import served_info
from ..redact import redact_result
from ..registry import ToolError
from ..toolsets import scope_view
from . import reg

MAX_PROFILES = 6
MAX_SESSIONS = 20
PER_PROFILE = 5
MAX_LIVE = 15
MAX_WORKSTREAMS = 10
MAX_MEMBERS = 20
MAX_CARDS = 30
MAX_FAILURES = 10
MAX_BOARDS = 3
CARD_ROWS = 200
TEXT = 100


def _cut(value: Any) -> Any:
    return value[:TEXT] if isinstance(value, str) else value


class _Sections:
    """Calls existing read tools in the key's own name and notes what could not be read."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.hidden: list[str] = []
        self.errors: dict[str, str] = {}

    def may(self, name: str) -> bool:
        tool = self.ctx.registry.tools.get(name)
        return tool is not None and tool.access == "read" and self.ctx.principal.scopes.tool_allowed(tool)[0]

    def guard(self, section: str, fn):
        try:
            return fn()
        except ToolError as exc:
            self.errors[section] = exc.code
        except Exception as exc:  # noqa: BLE001 - one unreadable source must not hide the rest
            self.errors[section] = type(exc).__name__
        return None

    def session_store_available(self, section: str, profile: str) -> bool:
        def check() -> bool:
            path = profile_home(profile) / "state.db"
            try:
                mode = path.stat().st_mode
            except FileNotFoundError:
                return False
            except OSError:
                raise ToolError("source_error", "session store is unreadable") from None
            if not stat.S_ISREG(mode):
                raise ToolError("source_error", "session store is not a regular file")
            return True

        return self.guard(section, check) is True

    def checked(self, section: str, result):
        if isinstance(result, dict) and (result.get("ok") is False or result.get("error")):
            self.errors[section] = "source_error"
            if result.get("ok") is False or section != "health" or "verdict" not in result:
                return None
        return result

    def call(self, section: str, name: str, profile: str | None = None, **kwargs):
        tool = self.ctx.registry.tools[name]
        sub = replace(self.ctx, tool=tool, profile=profile or "default", args=dict(kwargs))
        call_args = {**kwargs, **({"profile": profile} if profile else {})}
        result = self.guard(section, lambda: redact_result(tool.toolset, name, tool.handler(sub, **kwargs),
                                                            call_args, tool.access))
        return self.checked(section, result)


def _bot_chats(src: _Sections, profiles: list[str]) -> list[dict]:
    rows = []
    for profile in profiles:
        if not src.session_store_available("bot_chats", profile):
            continue
        chat = src.guard("bot_chats", lambda: named_chats.find(profile, named_chats.CANONICAL_LABEL))
        if chat and not chat["archived"]:
            rows.append({"session_id": chat["session_id"], "profile": profile, "title": chat["label"],
                         "last_active": chat["last_active"]})
    return rows


def _sessions(src: _Sections, profiles: list[str], skip: set) -> list[dict]:
    rows = []
    for profile in profiles:
        if not src.session_store_available("sessions", profile):
            continue
        res = src.call("sessions", "sessions_list", profile, limit=PER_PROFILE, min_messages=1)
        for s in (res or {}).get("sessions", []):
            if (profile, s.get("session_id")) not in skip:
                rows.append({"session_id": s.get("session_id"), "profile": profile,
                             "title": _cut(s.get("session_title") or s.get("title")), "source": s.get("source"),
                             "messages": s.get("message_count"), "last_active": s.get("last_active")})
    rows.sort(key=lambda r: r["last_active"] if isinstance(r["last_active"], (int, float)) else 0, reverse=True)
    return rows[:MAX_SESSIONS]


def _live(src: _Sections) -> list[dict]:
    res = src.call("live", "agents_live") or {}
    if res and not res.get("available", True):
        src.errors["live"] = "gateway_unavailable"
    keep = ("kind", "profile", "session_id", "session_title", "source", "run_id", "elapsed_s", "current_tool")
    return [{k: _cut(a[k]) for k in keep if a.get(k) is not None} for a in (res.get("agents") or [])[:MAX_LIVE]]


def _cron_failures(src: _Sections, names: list[str]) -> list[dict]:
    """Jobs whose last run failed and that will run again, from each jobs.json (no route lookup, which is slow)."""
    rows = []
    for profile in scope_view(src.ctx.principal.scopes, "cron", names).profiles:
        summary = src.guard("failed_cron", lambda: redact_result("cron", "cron_list", OV.cron_summary(profile),
                                                                 {"profile": profile}, "read"))
        summary = src.checked("failed_cron", summary) or {}
        rows += [{"profile": profile, "job_id": j.get("id"), "name": _cut(j.get("name")), "state": j.get("state"),
                  "last_run_at": j.get("last_run_at"), "error": j.get("last_error")}
                 for j in summary.get("last_status_error") or []
                 if j.get("will_run_again")]
    return rows[:MAX_FAILURES]


def _run_failures(src: _Sections) -> list[dict]:
    """Failed or lost runs nothing has settled yet, as `inbox_list` shows them to this key."""
    res = src.call("failed_runs", "inbox_list", attention_only=True, limit=CARD_ROWS) or {}
    keep = ("run_id", "profile", "session_id", "kind", "summary", "ts")
    return [{k: _cut(e[k]) for k in keep if e.get(k) is not None}
            for e in res.get("events") or [] if e.get("kind") in FAILURE_KINDS][:MAX_FAILURES]


def _card_row(task: dict, board: str | None) -> dict:
    return {"card_id": task.get("id"), "board": board, "title": _cut(task.get("title")),
            "status": task.get("status"), "assignee": task.get("assignee")}


def _allowed_profiles(ctx) -> list[str]:
    """The profiles this key may see through the Workboard: its scope, clamped to the profiles that exist.

    A profile-restricted key never sees a name outside `scopes.profiles`, whatever this host holds. An unrestricted
    key sees every profile. This is the ONE place the Workboard decides profile visibility; every section is fed
    from it, so a section cannot widen the scope by asking a tool with a looser default.
    """
    scopes = ctx.principal.scopes
    return [n for n in list_profile_names() if scopes.profile_allowed(n)]


def _kanban(src: _Sections, board: str | None) -> dict | None:
    """Open cards of one board — the caller's own cards only when the key is profile-restricted.

    `kanban_list` already forces `--assignee` per profile for a restricted key, but it does so from the request's
    context. The rows are filtered here a second time against the key's scope, so a card that any section ever
    fetched with a looser scan (a board-wide sweep, a workstream member) cannot reach the answer: an out-of-scope
    assignee is dropped, never copied with its title, id or board.
    """
    res = src.call("kanban", "kanban_list", board=board, limit=CARD_ROWS)
    if not isinstance(res, dict) or "tasks" not in res:
        if res is not None:
            src.errors["kanban"] = "unexpected_answer"
        return None
    tasks = _in_scope(src.ctx, res["tasks"])
    by_status: dict[str, int] = {}
    for t in tasks:
        by_status[t.get("status") or "?"] = by_status.get(t.get("status") or "?", 0) + 1
    return {"board": board, "open": res.get("total", len(tasks)) if len(tasks) == len(res["tasks"]) else len(tasks),
            "by_status": by_status, "cards": [_card_row(t, board) for t in tasks[:MAX_CARDS]]}


def _in_scope(ctx, tasks) -> list[dict]:
    """Drop cards whose assignee this key may not see. An unrestricted key keeps every row."""
    scopes = ctx.principal.scopes
    if not scopes.restricted:
        return list(tasks)
    return [t for t in tasks if isinstance(t, dict) and scopes.profile_allowed(str(t.get("assignee") or ""))]


def _workstreams(src: _Sections) -> list[dict]:
    """The key's own workstreams (another key's are never listed, not even for an admin)."""
    ctx = src.ctx
    runs_on, cards_on = src.may("runs_active"), src.may("kanban_list")
    if not (runs_on or cards_on):
        src.hidden.append("workstreams")
        return []
    found = src.guard("workstreams", lambda: get_inbox(ctx.settings).ws_overview(
        ctx.principal.id, limit=MAX_WORKSTREAMS, members=MAX_MEMBERS)) or []
    boards = list(dict.fromkeys(m["board"] for w in found for m in w["members"]
                                if m["kind"] == "card" and m["board"]))[:MAX_BOARDS] if cards_on else []
    cards: dict[tuple, dict] = {}
    for board in boards:
        res = src.call("workstreams", "kanban_list", board=board, include="all", limit=CARD_ROWS)
        for t in _in_scope(ctx, (res or {}).get("tasks", [])):   # same scope gate as the kanban section
            cards[(board, t.get("id"))] = _card_row(t, board)
    out = []
    for w in found:
        row: dict[str, Any] = {"id": w["id"], "last_seen": w["last_seen"], "runs": [], "cards": []}
        hidden_cards = 0                                      # per workstream: a member card this key could not list
        for m in w["members"]:
            if m["kind"] == "run" and runs_on and ctx.principal.scopes.profile_allowed(m["profile"] or m["scope"]):
                row["runs"].append({"run_id": m["ref"], "profile": m["profile"] or m["scope"],
                                    "session_id": m["session_id"], "status": m["status"], "done": bool(m["done"])})
            elif m["kind"] == "card" and cards_on:
                # A card this key could not list is counted, not named: its id and board are the foreign card's
                # data, and the member row belongs to the key's own workstream, not to the card's owner.
                hit = cards.get((m["board"], m["ref"]))
                if hit is None:
                    hidden_cards += 1
                else:
                    row["cards"].append(hit)
        if hidden_cards:
            row["hidden_cards"] = hidden_cards                 # counted, never named
        if row["runs"] or row["cards"] or row.get("hidden_cards"):
            out.append(row)
    return out


@reg.tool("workboard", toolset="status", core=True, descriptor_meta=workboard_card.TOOL_META,
          description=(
              "One overview of the work in progress, shown as a side panel by clients with MCP Apps: each profile's "
              "\"Bot Chat\", the live agents, recent sessions, your key's workstreams with their runs and Kanban "
              "cards, and the open cards of a board, plus `health` (the ledger verdict) and what is failing "
              "(`failed_cron`, `failed_runs`). Read-only, bounded (6 profiles, 20 sessions, 30 cards, 10 failures). A "
              "section whose tool your key may not call is named in `hidden`. For the short digest use `ledger`."),
          properties={"board": {"type": "string", "description": "Kanban board slug; default: the current board"}})
def workboard(ctx, board=None):
    src = _Sections(ctx)
    served = served_info()["served"]
    names = _allowed_profiles(ctx)          # the key's scope, already clamped by _allowed_profiles
    names.sort(key=lambda n: (n not in served, n != "default", n))
    profiles = names[:MAX_PROFILES]
    out: dict[str, Any] = {"generated_at": time.time(), "profiles": {"shown": len(profiles), "total": len(names)}}
    if names[MAX_PROFILES:]:
        out["profiles"]["not_shown"] = names[MAX_PROFILES:]

    def section(key: str, tool: str, build):
        if src.may(tool):
            out[key] = build()
        else:
            src.hidden.append(key)

    section("health", "ledger", lambda: {k: v for k, v in (src.call("health", "ledger") or {}).items()
                                         if k in ("verdict", "profiles", "attention")})
    section("failed_cron", "cron_list", lambda: _cron_failures(src, names))   # all profiles, not only the shown six
    section("failed_runs", "inbox_list", lambda: _run_failures(src))
    section("bot_chats", "chat_named_chats", lambda: _bot_chats(src, profiles))
    section("live", "agents_live", lambda: _live(src))
    skip = {(c["profile"], c["session_id"]) for c in out.get("bot_chats", [])}
    section("sessions", "sessions_list", lambda: _sessions(src, profiles, skip))
    section("kanban", "kanban_list", lambda: _kanban(src, board))
    out["workstreams"] = _workstreams(src)

    # Which chat is busy: the runs of hermcp and the gateway's live units, by native session id.
    busy: dict[tuple, str] = {}
    if src.may("runs_active"):
        for run in (src.call("running", "runs_active") or {}).get("runs", []):
            busy[(run.get("profile"), run.get("session_id"))] = run.get("status") or "running"
    for unit in out.get("live", []):
        busy.setdefault((unit.get("profile"), unit.get("session_id")), "running")
    linked: dict[tuple, list] = {}
    for w in out["workstreams"]:
        for run in w["runs"]:
            key = (run["profile"], run["session_id"])
            if run["session_id"] and w["id"] not in linked.setdefault(key, []):
                linked[key].append(w["id"])
    for row in out.get("bot_chats", []) + out.get("sessions", []):
        key = (row["profile"], row["session_id"])
        if key in busy:
            row["running"] = busy[key]
        if key in linked:
            row["workstreams"] = linked[key]
    if src.hidden:
        out["hidden"] = src.hidden
    if src.errors:
        out["errors"] = src.errors
    return out
