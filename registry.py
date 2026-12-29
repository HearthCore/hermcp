"""Tool registry: toolsets, scope filtering, schema validation, dry_run, audit, meta tools."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import annotations as _annotations
from . import guide as _guide
from .audit import DECISIONS, AuditLog
from .client_id import clean_handle
from .ratelimit import RateLimited, RateLimiter
from .scopes import Scopes
from .settings import Settings, ignored_profiles
from . import validation
from . import meta as _meta
from .redact import redact, redact_result, redact_text

PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_RESULT_CHARS = 120_000


class ToolError(Exception):
    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


class AdapterError(ToolError):
    def __init__(self, message: str, **extra: Any):
        super().__init__("adapter_error", message, **extra)


@dataclass
class Principal:
    id: str
    name: str
    scopes: Scopes
    client: str = ""        # coarse label from request headers (client_id.derive_client); attribution only
    native_session: str = ""   # the client's own session id when a header carries one (client_profiles); usually empty
    key_fingerprint: str = field(default="", repr=False)  # authenticated key generation, never a bearer


@dataclass
class CallContext:
    principal: Principal
    settings: Settings
    registry: "Registry"
    tool: "Tool"
    profile: str = "default"
    dry_run: bool = False
    audit: "AuditLog | None" = None
    limiter: "RateLimiter | None" = None   # the app's per-key call budget; `hermes_call` hands it on
    decision: str = ""                     # set by a tool whose call IS a decision (approvals): a fixed option name
    args: dict[str, Any] = field(default_factory=dict)   # the validated tool arguments (without profile/dry_run)
    approvals: Any = None                  # adapters.approval_requests.ApprovalStore, or None when switched off
    approval_id: str = ""                  # set once an owner's approval let this call through

    @property
    def bound(self) -> str | None:
        """The one profile a profile-bound key is limited to (None for unrestricted keys)."""
        return self.principal.scopes.bound_profile()

    @property
    def restricted(self) -> bool:
        return self.principal.scopes.restricted

    def own(self, profile: str | None) -> bool:
        """May this key act on `profile`? (unrestricted keys: always)"""
        return bool(profile) and self.principal.scopes.profile_allowed(profile)

    def plan(self, summary: str, **details: Any) -> dict[str, Any]:
        """Standard dry-run payload: what *would* change, nothing applied."""
        return {"dry_run": True, "applied": False, "summary": summary, **details}


@dataclass
class Tool:
    name: str
    toolset: str
    access: str
    description: str
    handler: Callable[..., Any]
    properties: dict[str, Any] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    profile_aware: bool = False
    core: bool = False
    secrets: bool = False          # needs secrets_write scope; args fully redacted in audit
    meta: bool = False             # meta tools: always advertised, not budgeted, not audited unless `audited`
    audited: bool = False          # a meta tool that does leave an audit record (usage of the guide, #239)
    requires_approvals: bool = False  # needs the explicit `approvals` scope (never implied by '*')
    dangerous: bool = False        # exfiltration/irreversible: needs the explicit `dangerous` scope
    requires_inbox_push: bool = False  # needs the explicit `inbox_push` scope (never implied by '*')
    meta_opt_in: bool = False      # `_meta` only when the call asks for it (args `provenance: true`); the registry adds it
    suppress_meta: bool = False    # never attach the registry provenance block, not even on an explicit `_meta: true`
    annotations: "_annotations.ToolAnnotations | None" = None  # title + MCP hints; filled in Registry.add
    descriptor_meta: dict[str, Any] | None = None   # the descriptor's `_meta` (MCP Apps: which view renders it)

    def input_schema(self) -> dict[str, Any]:
        props = dict(self.properties)
        if self.profile_aware:
            props.setdefault("profile", {"type": "string",
                                         "description": "Hermes profile name. Defaults to the key's only profile if the key is "
                                                        "pinned to one profile, else 'default'. Chat tools need a profile "
                                                        "with reachable=true (see profiles_list)."})
        if self.access != "read":
            props.setdefault("dry_run", {"type": "boolean", "default": False,
                                         "description": "Return the planned change without applying it"})
        schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return schema

    def descriptor(self) -> dict[str, Any]:
        tag = {"read": "", "write": " [write]", "admin": " [admin]"}[self.access]
        if self.dangerous:
            tag += " [dangerous]"
        ann = self.annotations or _annotations.annotations_for(self)
        return {"name": self.name, "title": ann.title, "description": f"{self.description}{tag}",
                "inputSchema": self.input_schema(), "annotations": ann.as_dict(),
                **({"_meta": self.descriptor_meta} if self.descriptor_meta else {})}


class Registry:
    def __init__(self) -> None:
        self.tools: dict[str, Tool] = {}

    # -- registration -------------------------------------------------------------------
    def add(self, t: Tool) -> Tool:
        if t.name in self.tools:
            raise ValueError(f"duplicate tool {t.name}")
        if t.annotations is None:
            # derived from the registry tier plus annotations.OVERRIDES — see that module
            t.annotations = _annotations.annotations_for(t)
        self.tools[t.name] = t
        return t

    def tool(self, name: str, *, toolset: str, access: str = "read", description: str,
             properties: dict | None = None, required: list[str] | None = None,
             profile_aware: bool = False, core: bool = False, secrets: bool = False, meta: bool = False,
             requires_approvals: bool = False, dangerous: bool = False, requires_inbox_push: bool = False,
             meta_opt_in: bool = False, suppress_meta: bool = False, audited: bool = False,
             descriptor_meta: dict[str, Any] | None = None):
        def deco(fn):
            self.add(Tool(name=name, toolset=toolset, access=access, description=description, handler=fn,
                          properties=properties or {}, required=required or [], profile_aware=profile_aware,
                          core=core, secrets=secrets, meta=meta, requires_approvals=requires_approvals,
                          dangerous=dangerous, requires_inbox_push=requires_inbox_push, meta_opt_in=meta_opt_in,
                          suppress_meta=suppress_meta, audited=audited, descriptor_meta=descriptor_meta))
            return fn
        return deco

    # -- visibility ---------------------------------------------------------------------
    def visible(self, scopes: Scopes) -> list[Tool]:
        return [t for t in self.tools.values() if scopes.tool_allowed(t)[0]]

    def advertised(self, scopes: Scopes) -> list[Tool]:
        """tools/list: meta tools + core tools within scope (everything else via hermes_call)."""
        return [t for t in self.visible(scopes) if t.core or t.meta]

    def toolsets(self, scopes: Scopes) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.visible(scopes):
            if not t.meta:
                out[t.toolset] = out.get(t.toolset, 0) + 1
        return out

    # -- invocation ---------------------------------------------------------------------
    def invoke(self, name: str, args: dict[str, Any] | None, principal: Principal,
               settings: Settings, audit: AuditLog | None, via: str = "",
               limiter: RateLimiter | None = None, approvals: Any = None) -> dict[str, Any]:
        """Run one tool. Always returns a dict: {"ok": True, "result": …} or {"ok": False, "error": {…}}.

        `limiter` is the process's per-key call budget (#108). It is counted here, after the scope
        gate and before the handler, because this method is the one door every door goes through:
        `tools/call`, `POST /inbox` and `hermes_call`. Meta tools are not counted — `hermes_call`
        dispatches into this method again with the same limiter, so the call it makes is billed once,
        with the class of the tool that actually runs.
        """
        args = dict(args or {})
        t0 = time.monotonic()
        started = time.time()
        col, col_token = _meta.begin()
        tool = self.tools.get(name)
        profile: str | None = None
        status, detail = "ok", ""
        dry = False                          # set once the tool's class allows it; a refused call stays False
        decision = ""                        # set by a tool whose call IS a decision, success or refused
        audit_meta: dict[str, Any] = {}     # fixed facts of this call's path, filled as the gate decides them
        try:
            if tool is not None:
                audit_meta["access"] = tool.access
            if tool is None:
                raise ToolError("unknown_tool", f"unknown tool {name!r}")
            ok, why = principal.scopes.tool_allowed(tool)
            if not ok:
                raise ToolError("forbidden", f"{name}: {why}")
            # `_meta` is the protocol's name, not an argument of any tool: some client wrappers put their
            # metadata object into `arguments` (#266). Dropped unread. The boolean `_meta` that `ledger`
            # used to declare still works as `provenance`.
            if isinstance(args.get("_meta"), (dict, type(None))):
                args.pop("_meta", None)
            elif tool.meta_opt_in and isinstance(args["_meta"], bool):
                args["provenance"] = args.pop("_meta") or args.get("provenance", False)
            # `dry_run` is accepted on every tool: models attach it habitually. A read tool applies
            # nothing either way, so there it is a no-op — dropped before validation (its schema does
            # not advertise the flag) and never passed to the handler.
            if tool.access == "read":
                args.pop("dry_run", None)
            try:
                validation.validate(args, tool.input_schema())
            except validation.ValidationError as exc:
                raise ToolError("invalid_arguments", exc.message, path=list(exc.absolute_path)) from None
            dry = bool(args.pop("dry_run", False)) if tool.access != "read" else False
            if tool.profile_aware:
                profile = args.pop("profile", None) or principal.scopes.default_profile()
                if not PROFILE_RE.match(profile):
                    raise ToolError("invalid_arguments", f"bad profile name {profile!r}")
                if profile in ignored_profiles():   # host-wide ignore list, checked before key scope
                    from .adapters.common import ignored_error
                    raise ignored_error(profile)
                if not principal.scopes.profile_allowed(profile):
                    bound = principal.scopes.bound_profile()
                    raise ToolError("forbidden", (f"this key is bound to profile {bound!r}; requested profile {profile!r}. "
                                                  "No data returned.") if bound else
                                    f"profile {profile!r} not in key scope (allowed: {', '.join(principal.scopes.profiles)})")
            if not tool.meta and limiter is not None:
                # Budget check last, after every static and argument check: an unknown, forbidden or
                # malformed call spends nothing, and a refused call does not count either (the limiter
                # only appends when every applicable window has room).
                try:
                    limiter.check(principal.id, tool.access, tool.name)
                except RateLimited as exc:
                    raise ToolError("rate_limited", exc.message, retry_after=exc.retry_after) from None
            ctx = CallContext(principal=principal, settings=settings, registry=self, tool=tool,
                              profile=profile or "default", dry_run=dry, audit=audit, limiter=limiter,
                              args=dict(args), approvals=approvals)
            call_args = {**args, **({"profile": profile} if profile else {})}
            result = redact_result(tool.toolset, tool.name, tool.handler(ctx, **args), call_args, tool.access)   # output only, never data
            decision = ctx.decision      # a tool whose call IS a decision recorded which one; local, not ctx
            out_meta = None
            # `meta_opt_in` (the compact `ledger` digest, #152) gets the block from HERE only when its `provenance`
            # argument is true: this call's collector and start, so the sources and duration are the real ones.
            # A per-tool flag, not a wrapper around every tool.
            want_meta = not tool.meta and not tool.suppress_meta and (
                not tool.meta_opt_in or args.get("provenance") is True)
            if want_meta and result is not None and not (isinstance(result, dict) and "_meta" in result):
                from . import __version__
                # added AFTER redaction (nothing in it is secret) and as an extra field: old clients ignore it
                out_meta = _meta.build(profile if tool.profile_aware else None, col, started, version=__version__)
                if isinstance(result, dict):
                    result = {**result, "_meta": out_meta}
                    out_meta = None
            # a list result keeps its shape (old clients); its provenance travels beside it as `meta` in the
            # same rendered JSON — the server sends one content block per call (`server.call_tool`)
            return {"ok": True, "result": result, **({"meta": out_meta} if out_meta else {})}
        except ToolError as exc:
            # A refused approval attempt still made a decision: `ctx.decision` holds the option it asked for.
            # Same closed enum as the success path, so refused `always` and refused `deny` stay distinguishable.
            if "ctx" in locals() and ctx.decision:
                decision = ctx.decision if ctx.decision in DECISIONS else "refused"
            # The error *code* is the record's detail. The message stays in the client's response only: it
            # names scoped resources ("profile 'x' not in key scope", a list of allowed profiles), which is
            # text the caller is entitled to and the log does not need.
            status, detail = exc.code, ""
            return {"ok": False, "error": {"code": exc.code, "message": redact_text(exc.message),
                                           **redact(exc.extra, "", strict=True)}}
        except Exception as exc:  # noqa: BLE001 - adapters must never crash the server
            status, detail = "internal_error", f"{type(exc).__name__}"
            return {"ok": False, "error": {"code": "internal_error", "message": redact_text(f"{type(exc).__name__}: {exc}")}}
        finally:
            _meta.end(col_token)
            if "ctx" in locals() and ctx.approval_id:      # the approval was used, however the call ended
                detail = f"approved:{ctx.approval_id} {detail}".strip()
            if audit is not None and not (tool and tool.meta and not tool.audited):
                # Fixed facts about this call's path, so every entry point (`tools/call`, `POST /inbox`,
                # `hermes_call`, a bridge) writes the same record shape. Booleans and a small vocabulary
                # only; `AuditLog.build` keeps a closed allowlist over these keys.
                # Argument VALUES stay out of a secrets-class record by policy and out of every other record
                # by shape: `AuditLog.write` records argument names only (see audit.py).
                path_meta = {**audit_meta, "via": via or "tools_call", "dry_run": dry}
                if decision:
                    path_meta["decision"] = decision
                args_meta = args if audit.wants_arg_keys(tool) else {}
                try:
                    audit.write(key_id=principal.id, key_name=principal.name,
                                tool=name if tool else f"?{name}"[:80], args=args_meta, profile=profile,
                                status=status, duration_ms=(time.monotonic() - t0) * 1000,
                                detail=detail,
                                client=principal.client, client_session=clean_handle(args.get("client_session")) or "",
                                meta=path_meta)
                except Exception:  # noqa: BLE001 - auditing never changes the outcome of the call it audits
                    pass


def render(result: dict[str, Any]) -> str:
    text = json.dumps(result, ensure_ascii=False, indent=1, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = json.dumps({"ok": result.get("ok"), "truncated": True, "original_chars": len(text),
                           "preview": text[:MAX_RESULT_CHARS - 500]}, ensure_ascii=False)
    return text


# ----------------------------------------------------------------------------------------
# Meta tools (bound to a registry instance)
# ----------------------------------------------------------------------------------------
# Words an agent searches for that the tool texts do not carry (search only; never sent in tools/list).
SEARCH_KEYWORDS: dict[str, str] = {
    "orchestration_overview": "orchestrate orchestrator orchestrating delegate dispatch coordinate setup who",
    "clients_overview": "ledger orchestrate orchestrator orchestration who started attribution",
    "session_card_set": "ledger register handle orchestrator orchestration claim recover takeover",
    "session_cards_list": "ledger handle orchestrator orchestration who",
    "runs_active": "ledger orchestration progress running delegate",
    "inbox_list": "ledger history events",
    "inbox_poll": "ledger events notifications",
    "approval_detail": "ledger decision protocol history",
    "agents_live": "orchestration workers running delegate",
    "chat_send": "delegate orchestrate orchestration task prompt ask agent",
    "chat_run_status": "result output answer delegate",
    "kanban_create": "delegate dispatch orchestrate orchestration orchestrator worker hand over job",
    "kanban_show": "worker result orchestration follow",
    "kanban_log": "worker output orchestration follow",
    "kanban_assignees": "workers dispatch orchestration who",
    "kanban_list": "orchestration board backlog dispatch",
}


def _score(tool: Tool, terms: list[str]) -> int:
    hay = f"{tool.name} {tool.toolset} {tool.description}".lower()
    extra = SEARCH_KEYWORDS.get(tool.name, "").split()
    s = 0
    for term in terms:
        if term in extra:
            s += 2
        if term in tool.name.lower():
            s += 3
        if term == tool.toolset:
            s += 3
        if term in hay:
            s += 1
    return s


def install_meta_tools(reg: Registry) -> None:
    @reg.tool("hermes_search_tools", toolset="meta", meta=True,
              description="Search all tools available to this key by keyword (name, toolset, description and "
                          "a few concept words such as orchestration, delegate, ledger). Any word may match; best "
                          "matches first. An empty query with `toolset` lists that toolset. "
                          "Use hermes_describe_tool for the schema, hermes_call to run.",
              properties={"query": {"type": "string", "description": "One or more keywords, e.g. 'cron model' or 'ledger'"},
                          "toolset": {"type": "string", "description": "Only this toolset (names: see `toolsets` in any result)"},
                          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}})
    def search(ctx: CallContext, query: str = "", toolset: str | None = None, limit: int = 20):
        terms = [w for w in re.split(r"\W+", query.lower()) if w]
        out = []
        for t in ctx.registry.visible(ctx.principal.scopes):
            if t.meta or (toolset and t.toolset != toolset):
                continue
            sc = _score(t, terms) if terms else 1
            if sc:
                out.append((sc, t))
        out.sort(key=lambda p: (-p[0], p[1].name))
        res = {"count": len(out), "tools": [
            {"name": t.name, "title": (t.annotations or _annotations.annotations_for(t)).title,
             "toolset": t.toolset, "access": t.access, "description": t.description,
             "annotations": (t.annotations or _annotations.annotations_for(t)).as_dict()}
            for _, t in out[:limit]], "toolsets": ctx.registry.toolsets(ctx.principal.scopes)}
        if not out:
            res["hint"] = ("no tool in your scope matches; try a single word, or pass one of `toolsets` as toolset "
                           "with an empty query to list it")
        elif len(out) > limit:
            res["hint"] = f"showing the best {limit} of {len(out)}; narrow with `toolset` or raise `limit`"
        return res

    @reg.tool("hermes_describe_tool", toolset="meta", meta=True,
              description="Description, access level and JSON input schema of one tool in your scope. Read it "
                          "before using a tool you have not called yet, especially write/admin tools.",
              properties={"name": {"type": "string"}}, required=["name"])
    def describe(ctx: CallContext, name: str):
        t = ctx.registry.tools.get(name)
        if t is None or not ctx.principal.scopes.tool_allowed(t)[0]:
            raise ToolError("unknown_tool", f"no such tool in your scope: {name!r}")
        return {**t.descriptor(), "toolset": t.toolset, "access": t.access, "profile_aware": t.profile_aware}

    @reg.tool("hermes_call", toolset="meta", meta=True,
              description="Run any tool in your scope by name, e.g. name='chat_run_approval', args={...}. Put "
                          "`profile` and `dry_run` inside `args`. Returns the tool's result, or its error code and "
                          "message plus detail fields (for example pending_request_id, offered, reachable_profiles, "
                          "retry_after).",
              properties={"name": {"type": "string"}, "args": {"type": "object"}}, required=["name"])
    def call(ctx: CallContext, name: str, args: dict | None = None):
        if name in ("hermes_call",):
            raise ToolError("invalid_arguments", "hermes_call cannot call itself")
        res = ctx.registry.invoke(name, args or {}, ctx.principal, ctx.settings, ctx.audit, via="hermes_call",
                                  limiter=ctx.limiter, approvals=ctx.approvals)
        if not res["ok"]:
            err = dict(res["error"])       # keep the detail fields (pending_request_id, offered, retry_after, ...)
            raise ToolError(err.pop("code"), err.pop("message"), **err)
        return res["result"]

    @reg.tool("hermes_guide", toolset="meta", meta=True, audited=True,
              description="Roadmaps for this key's workflows (delegate a job, kanban, watch, decide, resume, "
                          "schedule, operate). Without `workflow`: the index. With it: ordered steps with the tool, "
                          "its required parameters, whether it is listed or runs through hermes_call (then with its "
                          "parameters), and when to stop. Read it before a multi-step job.",
              properties={"workflow": {"type": "string", "enum": list(_guide.WORKFLOWS)},
                          "client_kind": _guide.CLIENT_KIND})
    def guide(ctx: CallContext, workflow: str | None = None, client_kind: str | None = None):
        if workflow is None:
            return {"workflows": _guide.index(ctx.registry, ctx.principal.scopes)}
        if not _guide.runnable(ctx.registry, ctx.principal.scopes, workflow):
            raise ToolError("forbidden", f"this key cannot run workflow {workflow!r}; call hermes_guide() for its list")
        return _guide.plan(ctx.registry, ctx.principal.scopes, workflow, client_kind)

    @reg.tool("hermes_whoami", toolset="meta", meta=True,
              description="Show the calling key's name, scopes and visible toolsets.")
    def whoami(ctx: CallContext):
        p = ctx.principal
        return {"key_id": p.id, "key_name": p.name, "scopes": p.scopes.to_dict(),
                "bound_profile": p.scopes.bound_profile(),
                "profile_restricted": p.scopes.restricted,
                "toolsets": ctx.registry.toolsets(p.scopes),
                "visible_tool_count": len([t for t in ctx.registry.visible(p.scopes) if not t.meta])}
