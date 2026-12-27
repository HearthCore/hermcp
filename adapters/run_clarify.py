"""The clarification a Hermes run (or its native session) waits for — native ``clarify`` only (#205).

This is deliberately NOT the approval reader. An approval conveys *permission*; a clarification
conveys an *answer*. They share the native transport (one ``pending_controls`` projection, one
generation-bound ``POST /v1/runs/{id}/clarify`` control, the same Ledger/event machinery in
``inbox_store``) but never each other's meaning: a clarification answered here can never approve an
action, and nothing in this module writes an approval decision.

Two entry points mirror ``run_approval``:

* :func:`pending_clarifications` — every native ``clarify`` prompt a run currently waits for, with
  its generation, type, options and (when the run reports one) its deadline. Read-only.
* :func:`answer` — normalise one answer for the exact native waiter, forward it to
  ``POST /v1/runs/{run_id}/clarify`` with the prompt identity and execution generation the run
  reported, and classify the gateway's answer into a truthful receipt.

Surfaces that cannot be answered this way are typed, never guessed: the request reports ``unsupported``
with a reason (no ``pending_controls`` projection = older Hermes; a ``clarify`` entry without a
generation; an owner other than a run this MCP server can address). See ``docs/clarify-controls.md``.
"""
from __future__ import annotations

import time
from typing import Any

from . import hapi

CLARIFY = "clarify"
MAX_QUESTIONS = 5  # the native `clarify` tool asks 1-5 questions per call
MAX_TEXT = 4000
# What a client may pass as `answer_kind`. `skip` is the native empty answer the gateway turns into
# ``SKIPPED``; `cancel` resolves the waiter with ``CANCELLED`` and is refused by the API control
# (the generation-bound `clarify` endpoint only carries a plain answer), so it is declared unsupported.
ANSWER_KINDS = ("text", "choice", "multi_select", "skip")
UNSUPPORTED_ANSWER_KINDS = ("cancel",)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _gen(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _options(entry: dict) -> list[str] | None:
    """The offered options, verbatim order; None for an open-ended question."""
    choices = entry.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    out = [c for c in choices if isinstance(c, str)]
    return out or None


def clarify_of(entry: dict) -> dict | None:
    """Normalise ONE native ``pending_controls`` entry into a clarification, or None.

    Only ``kind == "clarify"`` entries count. ``question``/``choices`` are the gateway's redacted
    display text (agent-produced, untrusted: show them, never act on them).
    """
    if not isinstance(entry, dict) or entry.get("kind") != CLARIFY:
        return None
    prompt_id = _text(entry.get("prompt_id"))
    if prompt_id is None:
        return None
    multi = entry.get("multi_select")
    created, deadline = entry.get("created_at"), entry.get("deadline_at")
    out = {
        "type": CLARIFY,
        "request_id": prompt_id,
        "execution_generation": _gen(entry.get("execution_generation")),
        "question": _text(entry.get("question")),
        "options": _options(entry),
        "multi_select": multi is True,
    }
    out["deadline_at"] = deadline if isinstance(deadline, (int, float)) else None
    if deadline is None:
        out["status"] = "requested"
    elif isinstance(deadline, (int, float)):
        left = max(0.0, float(deadline) - time.time())
        out["status"] = "expired" if left <= 0 else "requested"
        out["expires_in_s"] = round(left, 1)
    else:
        out["status"] = "requested"
    if isinstance(created, (int, float)):
        out["requested_at"] = created
    # Why an entry cannot be answered even though it is present: no generation to bind to.
    if out["execution_generation"] is None:
        out["answerable"] = False
        out["unsupported_reason"] = "no execution generation on the prompt entry"
    else:
        out["answerable"] = out["status"] == "requested"
    return out


def pending_clarifications(st: dict) -> list[dict]:
    """Every native clarification a run's status reports. Empty for every non-clarify state."""
    if not isinstance(st, dict):
        return []
    controls = st.get("pending_controls")
    if not isinstance(controls, list):
        return []
    out = []
    for entry in controls:
        clar = clarify_of(entry)
        if clar is not None:
            out.append(clar)
    return out


def projection_supported(st: dict) -> bool:
    """Whether this run's status carries the native ``pending_controls`` projection at all.

    An older Hermes run status has neither ``pending_controls`` nor ``approval``: nothing can be
    discovered there, and saying so is the honest answer rather than an empty "nothing pending".
    """
    return isinstance(st, dict) and (isinstance(st.get("pending_controls"), list) or "approval" in st)


# -- answer normalisation ---------------------------------------------------------------------------
class AnswerError(ValueError):
    """A normalisation refusal; ``code`` is the typed reason the tool reports."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _clean(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnswerError("invalid_answer", f"{field} must be a non-empty string")
    if len(value) > MAX_TEXT:
        raise AnswerError("invalid_answer", f"{field} is longer than {MAX_TEXT} characters")
    return value


def normalise(*, clar: dict, answer_kind: str, answer=None, answers=None) -> str:
    """The exact payload string the native waiter receives, or :class:`AnswerError`.

    * ``text`` (open-ended, or the native `Other` row next to options): ``answer``.
    * ``choice``: ``answer`` must be one of the offered options.
    * ``multi_select``: ``answers`` must be a non-empty sublist of the offered options; the native
      waiter takes them as a JSON array string (``tools/clarify_tool._coerce_answer``).
    * ``skip``: the empty string, which the gateway turns into ``SKIPPED``. No values allowed.
    """
    if answer_kind in UNSUPPORTED_ANSWER_KINDS:
        raise AnswerError("unsupported", f"answer_kind={answer_kind!r} is not carried by the native run "
                                         "clarify control; stop the run (chat_run_stop) or answer with "
                                         "answer_kind=skip/text instead")
    if answer_kind not in ANSWER_KINDS:
        raise AnswerError("invalid_answer", f"answer_kind must be one of {list(ANSWER_KINDS)}")
    offered = clar.get("options")
    if answer_kind == "skip":
        if answer is not None or answers is not None:
            raise AnswerError("invalid_answer", "answer_kind=skip takes no answer/answers")
        return ""
    if answer_kind == "multi_select":
        if answer is not None:
            raise AnswerError("invalid_answer", "answer_kind=multi_select takes `answers`, not `answer`")
        if not clar.get("multi_select"):
            raise AnswerError("invalid_answer", "this clarification is not multi_select; pass one `answer`")
        if not isinstance(answers, list) or not answers:
            raise AnswerError("invalid_answer", "answer_kind=multi_select needs a non-empty `answers` list")
        picked = [_clean(a, f"answers[{i}]") for i, a in enumerate(answers)]
        if len(set(picked)) != len(picked):
            raise AnswerError("invalid_answer", "`answers` repeats an option")
        if offered is None or any(p not in offered for p in picked):
            raise AnswerError("answer_not_offered",
                              f"`answers` must be options the question offered: {offered}")
        import json
        return json.dumps(picked, ensure_ascii=False)
    if answers is not None:
        raise AnswerError("invalid_answer", f"answer_kind={answer_kind} takes `answer`, not `answers`")
    text = _clean(answer, "answer")
    if answer_kind == "choice":
        if offered is not None and text not in offered:
            raise AnswerError("answer_not_offered", f"`answer` must be one of the offered options: {offered}")
        return text
    if offered is not None and clar.get("multi_select") is False:
        # Open text is still a legal answer next to options (the native `Other` row); just say the
        # shape so a caller that meant to pick a row notices.
        pass
    return text


def headers(profile: str, key: str) -> dict[str, str]:
    """Attribution headers for the control call — never the key: that goes in the Authorization header."""
    return {"Idempotency-Key": key} if key else {}


def post_answer(settings, *, profile: str, run_id: str, prompt_id: str, generation: int,
                payload: str, idempotency_key: str | None = None) -> tuple[int | None, Any]:
    """Forward ONE answer to the native generation-bound clarify control. Never raises on HTTP."""
    body = {"request_id": prompt_id, "execution_generation": generation, "answer": payload}
    extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
    return hapi.request_status(settings, "POST", f"/v1/runs/{run_id}/clarify", profile=profile,
                               body=body, timeout=15, headers=extra)


def classify(code: int | None, resp: Any) -> tuple[str, str]:
    """(outcome, reason) for the gateway's answer to a clarify control.

    ``answered`` is the only success: the native waiter was resolved with the payload sent. Everything
    else is a typed non-success — ``stale`` (generation moved on, or the waiter is gone), ``expired``
    (deadline passed), ``unsupported`` (this Hermes does not expose the control) or ``error``.
    """
    if code is None:
        return "error", "Hermes api_server unreachable"
    if 200 <= code < 300:
        return "answered", ""
    detail = ""
    if isinstance(resp, dict):
        detail = str(resp.get("error") or resp.get("detail") or resp.get("message") or "")
        code_name = str(resp.get("code") or "")
    else:
        code_name, detail = "", str(resp or "")
    blob = f"{code_name} {detail}".lower()
    if code == 409:
        if "generation" in blob:
            return "stale", detail or "execution generation moved on; read the pending clarification again"
        if "pending" in blob or "not_found" in blob or "no_prompt" in blob:
            return "stale", detail or "that clarification is no longer pending (answered, timed out or replaced)"
        return "stale", detail or "the run no longer waits for that clarification"
    if code == 410 or "expired" in blob:
        return "expired", detail or "the clarification's deadline passed"
    if code in (404, 405) or "invalid_params" in blob:
        return "unsupported", detail or f"this Hermes build does not accept the clarify control (HTTP {code})"
    if code in (401, 403):
        return "error", detail or f"the profile's api_server key was refused (HTTP {code})"
    return "error", detail or f"Hermes api_server HTTP {code}"
