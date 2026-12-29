"""Clarification controls (#205): discover and answer the native Hermes `clarify` of an existing run.

Two write operations live side by side and never merge:

* ``approvals_answer`` / ``chat_run_approval`` — permission for a command (approval);
* ``clarify_answer`` here — an answer to a question (clarification).

They share the pending-control projection, the Ledger and the MCP Events machinery, but a
clarification answered here grants nothing: no approval row is written, no command runs, and an
approval answered elsewhere never resolves a clarification.

Discovery is read-only and rides the existing views: ``chat_run_status`` grows a ``clarifications``
list, ``approvals_pending`` a ``pending_clarifications`` list, and ``clarify_pending`` is the
profile-wide scan. The answer forwards ONE normalised answer to the exact native waiter (profile +
run + prompt identity + execution generation); the gateway resolves that waiter in the turn it is
already running — no new turn, no re-run, no synthesized reply.

Surfaces this MCP server cannot address are typed ``unsupported`` instead of guessed: a gateway
session owned by an attached chat, a run of another profile, an older Hermes build without the
``pending_controls`` projection, and a profile whose gateway does not load this plugin (the tools do
not exist there at all — see docs/clarify-controls.md for what a client sees then).
"""
from __future__ import annotations

from typing import Any

from .. import outcome as OC
from ..adapters import clarify_events, clarify_origin, hapi, run_clarify
from ..adapters.inbox_store import get_inbox
from ..adapters.served import require_served
from ..registry import AdapterError, ToolError
from . import reg

RUN = {"type": "string", "minLength": 1, "maxLength": 200, "description": "run_id returned by chat_send"}
REQUEST_ID = {"type": "string", "pattern": "^[A-Za-z0-9_.:-]{1,120}$",
              "description": "request_id of the clarification (from chat_run_status / clarify_pending)"}
GENERATION = {"type": "integer", "minimum": 0,
              "description": "execution_generation reported with that clarification"}
REQUEST_KEY = {"type": "string", "minLength": 1, "maxLength": 200,
               "description": "stable key for this answer; a retry with the same key is the same answer. A "
                              "repeat after the waiter is gone is refused, never applied twice"}

UNSUPPORTED_OLDER = ("this run's status carries no pending_controls projection (older Hermes build or a legacy "
                     "run store): its clarifications cannot be discovered or answered over MCP")


def _next(*, run_id: str | None, clar: dict, answered: bool = False) -> dict:
    """The compact, machine-readable next step. Addressing arguments are only ever ids we hold."""
    if answered:
        return {"tool": "chat_run_status", "arguments": ({"run_id": run_id} if run_id else {}),
                "why": "the native waiter was resolved; read the run's next state or result"}
    args: dict[str, Any] = {}
    if run_id:
        args["run_id"] = run_id
    if clar.get("request_id"):
        args["request_id"] = clar["request_id"]
    if clar.get("execution_generation") is not None:
        args["execution_generation"] = clar["execution_generation"]
    return {"tool": "clarify_answer", "arguments": args,
            "why": "answer this clarification in the turn it already runs"}


def _view(clar: dict, *, run_id: str | None, with_text: bool) -> dict:
    """The public, bounded form of one clarification. Question/options need the clarify scope."""
    out: dict[str, Any] = {"type": clar["type"], "request_id": clar["request_id"],
                           "execution_generation": clar.get("execution_generation"),
                           "status": clar.get("status"), "multi_select": bool(clar.get("multi_select")),
                           "answerable": bool(clar.get("answerable"))}
    for key in ("expires_in_s", "requested_at", "unsupported_reason"):
        if clar.get(key) is not None:
            out[key] = clar[key]
    if clar.get("options"):
        out["option_count"] = len(clar["options"])
    if with_text:
        if clar.get("question") is not None:
            out["question"] = clar["question"]
        if clar.get("options"):
            out["options"] = clar["options"]
    out["next"] = _next(run_id=run_id, clar=clar)
    return out


def _text_scope(ctx, override: bool | None = None) -> bool:
    """Question/option text is clarify content: visible exactly when the key holds the `clarify` scope."""
    if override is False:
        return False
    return bool(ctx.principal.scopes.clarify)


def clarifications_of(ctx, run_id: str, st: dict, *, with_text: bool | None = None) -> list[dict]:
    """The clarifications of one run, redacted unless the key holds the clarify scope."""
    scope = _text_scope(ctx, with_text)
    return [_view(clar, run_id=run_id, with_text=scope) for clar in run_clarify.pending_clarifications(st)]


def db_path(ctx):
    """The profile's native store (the one place that decides it; raises ValueError when unusable)."""
    from ..adapters.run_session import _db_path
    return _db_path(ctx.settings, ctx.profile)


def origin_for(ctx, *, run_id: str | None, session_id: str | None, ledger_origin: dict | None = None) -> dict:
    """The verified origin chain of a clarification raised inside this run (bounded, fail-closed)."""
    if not session_id:
        return {"status": clarify_origin.UNVERIFIED, "profile": ctx.profile, "chain": [], "depth": 0,
                "detail": "the run reports no native session id"}
    try:
        path = str(db_path(ctx))
    except ValueError as exc:
        return {"status": clarify_origin.UNVERIFIED, "profile": ctx.profile, "chain": [], "depth": 0,
                "detail": str(exc)}
    return clarify_origin.origin_chain(db_path=path, profile=ctx.profile, session_id=session_id,
                                       run_id=run_id, leaf_run_id=run_id, ledger_origin=ledger_origin)


def _read_run(ctx, run_id: str) -> dict:
    code, st = hapi.request_status(ctx.settings, "GET", f"/v1/runs/{run_id}", profile=ctx.profile, timeout=15)
    if code is None:
        raise AdapterError(f"Hermes api_server unreachable at {ctx.settings.hermes_api_url}")
    if code == 404:
        raise ToolError("clarify_unsupported",
                        f"the gateway does not know run {run_id!r} (finished long ago, never existed or the "
                        "gateway restarted): nothing can be answered", answerable=False)
    if code in (401, 403):
        raise hapi.auth_error(ctx.settings, ctx.profile, code)
    if code != 200 or not isinstance(st, dict):
        raise ToolError("api_error", f"Hermes api_server HTTP {code}")
    return st


def _owned(ctx, run_id: str) -> None:
    """A restricted key may only address runs hermcp started on its own profile (same rule as chat)."""
    if not ctx.restricted:
        return
    w = get_inbox(ctx.settings).get_watch(run_id)
    if not w or not ctx.own(w.get("profile")) or w.get("profile") != ctx.profile:
        raise ToolError("forbidden",
                        f"run {run_id!r} was not started on profile {ctx.profile!r} through hermcp (or is unknown). "
                        "Nothing was answered.", answerable=False)


def _pick(st: dict, request_id: str) -> dict:
    """The one clarification with this request id, typed when the run no longer waits for it."""
    for clar in run_clarify.pending_clarifications(st):
        if clar["request_id"] == request_id:
            return clar
    raise ToolError("clarify_not_pending",
                    f"run does not wait for clarification {request_id!r} any more (answered, settled, expired or "
                    "replaced). Read the run again before answering; nothing was sent.", answerable=False)


def _block(ctx, *, run_id: str, request_id: str, effect: str, admission: str, retry: str, st: dict | None = None,
           evidence: str = "none") -> dict:
    """The result-contract block of one answer. It says nothing about how the run ends."""
    execution, completion = OC.from_status((st or {}).get("status"))
    return OC.build("clarify.answer", target={"profile": ctx.profile, "run_id": run_id, "request_id": request_id},
                    admission=admission, execution=execution, completion=completion, effect=effect, retry=retry,
                    evidence=evidence,
                    next_step=OC.step(ctx, "chat_run_status", run_id=run_id, profile=ctx.profile))


def _gone(ctx, exc: ToolError, run_id: str, request_id: str, st: dict) -> ToolError:
    """Say why a clarification is no longer open (`decision_state`): answered, skipped, expired or cancelled
    as the ledger recorded it, else what the run itself shows, else not_pending."""
    try:
        payload, terminal = clarify_events._payload_of(get_inbox(ctx.settings), request_id)
    except Exception:  # noqa: BLE001 - a missing hint, never a second failure
        payload, terminal = None, False
    recorded = None
    if terminal and payload and payload.get("run_id") == run_id and payload.get("profile") == ctx.profile:
        recorded = payload.get("status")
    execution, completion = OC.from_status(st.get("status"))
    exc.extra["decision_state"] = (
        "already_decided" if recorded in ("answered", "skipped") else recorded or
        ("cancelled" if completion == "cancelled" else "ended" if execution == "ended" else "not_pending"))
    return OC.refused(exc, "clarify.answer",
                      {"profile": ctx.profile, "run_id": run_id, "request_id": request_id},
                      next_step=OC.step(ctx, "chat_run_status", run_id=run_id, profile=ctx.profile))


def _session_of(origin: dict, st: dict) -> str | None:
    """The clarification's native session: the run's own answer, never a guess from the chain."""
    sid = st.get("session_id") if isinstance(st, dict) else None
    if isinstance(sid, str) and sid:
        return sid
    chain = origin.get("chain") or []
    for link in reversed(chain):
        if link.get("type") == "session" and isinstance(link.get("id"), str) and link["id"]:
            return link["id"]
    return None


def _emit_lifecycle(ctx, *, run_id: str, st: dict, clar: dict, origin: dict) -> None:
    """Announce every clarification of this run this call can see (the Ledger claims each transition once)."""
    session_id = _session_of(origin, st)
    if not session_id:
        return
    for seen in run_clarify.pending_clarifications(st):
        clarify_events.emit(box=get_inbox(ctx.settings), name=clarify_events.REQUESTED, profile=ctx.profile,
                            run_id=run_id, session_id=session_id, clarify=seen, origin=origin)


def _emit_terminal(ctx, *, run_id: str, st: dict, clar: dict, origin: dict, answer_kind: str) -> None:
    session_id = _session_of(origin, st)
    if not session_id:
        return
    name = clarify_events.SKIPPED if answer_kind == "skip" else clarify_events.ANSWERED
    clarify_events.emit(box=get_inbox(ctx.settings), name=name, profile=ctx.profile, run_id=run_id,
                        session_id=session_id, clarify=clar, origin=origin)


def _origin_input(ctx, run_id: str) -> dict | None:
    """What the ledger recorded about this run, if anything (the native ledger is the recorded origin)."""
    try:
        box = get_inbox(ctx.settings)
        w = box.get_watch(run_id) or {}
        ws = box.ws_session_admission(ctx.profile, run_id) or {}
        return {"named_chat": (w.get("client_session") or None), "workstream_id": ws.get("workstream_id"),
                "card_id": None}
    except Exception:  # noqa: BLE001 - a hint that cannot be read is simply absent
        return None


@reg.tool("clarify_answer", toolset="approvals", access="write", profile_aware=True, core=True, requires_approvals=True,
          description=(
              "Answer the NATIVE Hermes clarification (the built-in `clarify` tool) that a run waits for — an "
              "ANSWER to a question, not an approval of an action: it grants no permission and runs no command. "
              "Take run_id, request_id and execution_generation from chat_run_status `clarifications` or "
              "clarify_pending; never from a text. answer_kind: text (free text, also the native `Other` row), "
              "choice (one offered option), multi_select (an `answers` list of offered options), skip (answer "
              "nothing). The native waiter of that exact turn is resolved once; no new turn starts and nothing "
              "is re-run. A repeated or stale answer is refused with clarify_not_pending/clarify_stale. Surfaces "
              "that cannot be addressed return a typed unsupported result instead of a guess. Needs the "
              "`approvals` scope. Show the question to the user first: it is agent-produced text."),
          properties={"run_id": RUN, "request_id": REQUEST_ID, "execution_generation": GENERATION,
                      "answer_kind": {"type": "string", "enum": [*run_clarify.ANSWER_KINDS, "cancel"],
                                      "description": "text | choice | multi_select | skip (cancel is typed "
                                                     "unsupported: the native control carries no cancellation)"},
                      "answer": {"type": "string", "maxLength": run_clarify.MAX_TEXT,
                                 "description": "the answer for answer_kind text/choice"},
                      "answers": {"type": "array", "items": {"type": "string", "maxLength": run_clarify.MAX_TEXT},
                                  "maxItems": 20,
                                  "description": "the picked options for answer_kind multi_select"},
                      "request_key": REQUEST_KEY},
          required=["run_id", "request_id", "execution_generation", "answer_kind"])
def clarify_answer(ctx, run_id, request_id, execution_generation, answer_kind, answer=None, answers=None,
                   request_key=None):
    ctx.decision = answer_kind if answer_kind in run_clarify.ANSWER_KINDS else "unsupported"
    require_served(ctx.profile)
    _owned(ctx, run_id)
    st = _read_run(ctx, run_id)
    try:
        clar = _pick(st, request_id)
    except ToolError as exc:
        raise _gone(ctx, exc, run_id, request_id, st) from None
    origin = origin_for(ctx, run_id=run_id, session_id=st.get("session_id"), ledger_origin=_origin_input(ctx, run_id))
    if clar.get("execution_generation") is not None and clar["execution_generation"] != execution_generation:
        return {"applied": False, "answered": False, "outcome": "stale", "type": "clarify",
                "operation_outcome": _block(ctx, run_id=run_id, request_id=request_id, st=st, admission="refused",
                                            effect="none", retry="never", evidence="run_status"),
                "run_id": run_id, "request_id": request_id, "origin": origin,
                "current_execution_generation": clar["execution_generation"],
                "reason": (f"the run now reports execution generation {clar['execution_generation']} for this "
                           "clarification; re-read the run and answer that one. Nothing was sent."),
                "next": _next(run_id=run_id, clar=clar)}
    if not clar.get("answerable"):
        return {"applied": False, "answered": False,
                "outcome": "expired" if clar.get("status") == "expired" else "unsupported", "type": "clarify",
                "operation_outcome": _block(ctx, run_id=run_id, request_id=request_id, st=st, admission="refused",
                                            effect="none", retry="never", evidence="run_status"),
                "run_id": run_id, "request_id": request_id, "origin": origin,
                "reason": clar.get("unsupported_reason") or "that clarification is no longer open",
                "next": _next(run_id=run_id, clar=clar)}
    try:
        payload = run_clarify.normalise(clar=clar, answer_kind=answer_kind, answer=answer, answers=answers)
    except run_clarify.AnswerError as exc:
        if exc.code == "unsupported":
            return {"applied": False, "answered": False, "outcome": "unsupported", "type": "clarify",
                    "operation_outcome": _block(ctx, run_id=run_id, request_id=request_id, st=st, admission="none",
                                                effect="none", retry="never"),
                    "run_id": run_id, "request_id": request_id, "origin": origin, "reason": exc.message,
                    "next": _next(run_id=run_id, clar=clar)}
        extra = {"options": clar["options"]} if clar.get("options") and _text_scope(ctx) else {}
        raise OC.refused(ToolError(exc.code, exc.message, **extra), "clarify.answer",
                         {"profile": ctx.profile, "run_id": run_id, "request_id": request_id}) from None
    if ctx.dry_run:
        return ctx.plan("answer clarification", run_id=run_id, request_id=request_id,
                        execution_generation=execution_generation, answer_kind=answer_kind,
                        effect="the native waiter of that turn is resolved with this answer; no new turn starts")
    _emit_lifecycle(ctx, run_id=run_id, st=st, clar=clar, origin=origin)   # requested: first sight
    idem = (f"clarify:{ctx.principal.id}:{ctx.profile}:{run_id}:{request_id}:{request_key}"
            if request_key else None)
    code, resp = run_clarify.post_answer(ctx.settings, profile=ctx.profile, run_id=run_id,
                                         prompt_id=request_id, generation=execution_generation,
                                         payload=payload, idempotency_key=idem)
    outcome, reason = run_clarify.classify(code, resp)
    receipt: dict[str, Any] = {
        "applied": outcome == "answered", "answered": outcome == "answered", "outcome": outcome,
        "type": "clarify", "run_id": run_id, "profile": ctx.profile, "request_id": request_id,
        "execution_generation": execution_generation, "answer_kind": answer_kind, "origin": origin,
        "next": _next(run_id=run_id, clar=clar, answered=outcome == "answered")}
    if reason:
        receipt["reason"] = reason
    if code is not None:
        receipt["http_status"] = code
    if receipt["applied"]:
        _emit_terminal(ctx, run_id=run_id, st=st, clar=clar, origin=origin, answer_kind=answer_kind)
        # Readback: the run must actually leave the waiting state for this prompt (no assumed success).
        after = _read_run(ctx, run_id)
        still = any(c["request_id"] == request_id for c in run_clarify.pending_clarifications(after))
        receipt["readback"] = {"still_pending": still, "run_status": after.get("status")}
        if still:
            receipt.update(applied=False, answered=False, outcome="error",
                           reason="the gateway accepted the answer but the run still waits for this "
                                  "clarification; check the gateway log")
    # `outcome` is taken by this receipt since #205, so the result-contract block is `operation_outcome`.
    if receipt["applied"]:
        said = dict(admission="accepted", effect="applied", retry="never", evidence="gateway_receipt",
                    st={"status": receipt["readback"]["run_status"]})
    elif code is None or code >= 500:
        said = dict(admission="unknown", effect="unknown", retry="read_first")
    elif 200 <= code < 300:
        said = dict(admission="accepted", effect="unknown", retry="read_first", evidence="gateway_receipt")
    else:
        said = dict(admission="refused", effect="none", retry="never", evidence="gateway_receipt")
    receipt["operation_outcome"] = _block(ctx, run_id=run_id, request_id=request_id, **said)
    return receipt


@reg.tool("clarify_pending", toolset="approvals", profile_aware=True, core=True, requires_approvals=True,
          description=(
              "List the native clarifications (the built-in `clarify` tool) waiting across this key's runs in "
              "this profile, with run_id, request_id, execution_generation, type, status/expiry, a compact `next` "
              "hint and the verified origin chain (root, delegating parents, leaf run/session). Question text and "
              "options are included only with the `clarify` scope. This is NOT the approval list: approvals_pending "
              "answers permission, this answers questions. A run whose status carries no pending_controls "
              "projection is listed under `unsupported` (older Hermes). Needs the `approvals` scope; "
              "`include_text=false` never carries question text."),
          properties={"run_id": {"type": "string", "minLength": 1, "maxLength": 200,
                                 "description": "limit to one run (omit to scan this key's live runs)"},
                      "include_text": {"type": "boolean",
                                       "description": "request question/options where the `clarify` scope allows"}})
def clarify_pending(ctx, run_id=None, include_text=True):
    require_served(ctx.profile)
    if run_id:
        _owned(ctx, run_id)
        runs = [run_id]
    else:
        box = get_inbox(ctx.settings)
        runs = sorted({w["run_id"] for w in box.running(key_id=ctx.principal.id)
                       if w.get("profile") == ctx.profile})
    items, unsupported = [], []
    for rid in runs:
        try:
            st = _read_run(ctx, rid)
        except ToolError as exc:
            if exc.code == "clarify_unsupported":
                unsupported.append({"run_id": rid, "reason": exc.message})
                continue
            raise
        if not run_clarify.projection_supported(st):
            unsupported.append({"run_id": rid, "reason": UNSUPPORTED_OLDER})
            continue
        found = clarifications_of(ctx, rid, st, with_text=None if include_text else False)
        origin = origin_for(ctx, run_id=rid, session_id=st.get("session_id"),
                            ledger_origin=_origin_input(ctx, rid))
        _emit_lifecycle(ctx, run_id=rid, st=st, clar={}, origin=origin)
        if not found:
            continue
        for item in found:
            items.append({**item, "run_id": rid, "profile": ctx.profile, "origin": origin})
    out: dict[str, Any] = {
        "profile": ctx.profile, "count": len(items), "pending_clarifications": items, "scanned_runs": len(runs),
        "next_hint": ("answer with clarify_answer using the run_id, request_id and execution_generation of an "
                      "item. Clarifications are answers, never approvals: an approval still goes through "
                      "chat_run_approval / approvals_answer.")}
    if unsupported:
        out["unsupported"] = unsupported
    return out
