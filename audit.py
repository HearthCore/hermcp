"""Append-only JSONL audit log with secret redaction. Never records secret values.

One record per tool call, and one shape for every entry point that writes here (`tools/call`, `POST /inbox`,
`hermes_call` via the registry, the approvals bridge):

  ts, key_id, key_name, tool, arg_keys, profile, status, duration_ms, access, via, dry_run
  optional: client, client_session, detail

`arg_keys` is never the raw argument object. Argument *values* stay out of the record: only the argument
*names* travel, as a bounded list, so an audit reader can see which operation ran without receiving prompts,
file bodies, tokens or personal data through the audit sink. Two exceptions, both shaped and truncated:
`client_session` (a handle the client chose, sanitized at the call gate) and `detail` (a sink-failure
diagnostic). Every string in a record goes through `redact_diagnostic`, which removes a serialized secret
entirely rather than showing its edge characters.

An approval is recorded by its *decision*: `decision` is one value of `DECISIONS` (a closed vocabulary, never
caller text) and `resolved` says whether a pending item was settled. The `session_key`/`request_id` an answer
was about are withheld — both as values and from `arg_keys` — because `audit_tail` is readable by every admin
key and those handles belong to one conversation. See docs/DESIGN.md, "What an approval decision records".

A sink failure never reaches the tool result, the request or the bridge answer: the record is dropped, a
bounded diagnostic is emitted at most once per window, and the call proceeds as if the log were healthy.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from .redact import MARK as REDACTED, redact as _central_redact, redact_diagnostic, redact_text  # noqa: F401

MAX_STR = 500
MAX_ARG_KEYS = 50            # argument names are a small, fixed vocabulary per tool; the cap keeps a hostile one bounded
MAX_DETAIL = 300             # a diagnostic line, not a payload
_META_KEYS = ("access", "via", "dry_run")   # the only caller-supplied fields a record accepts
DECISIONS = ("once", "session", "always", "deny", "invalid",
             "approval_not_pending", "refused")   # every value a decision record can carry, refusals included
# Argument values are never stored, with one exception: these two name the *thing a decision was about*.
# They are opaque, per-request identifiers belonging to the caller's own conversation, so an approvals
# record does not name them either -- an unrelated admin key tailing the log must not learn which of
# another user's conversations asked for what. See docs/DESIGN.md, "Audit".
_WITHHELD_ARG_NAMES = ("session_key", "request_id")
_FAILURE_LOG_EVERY = 300.0   # seconds between two sink-failure diagnostics (never per call, never per record)

log = logging.getLogger("hermcp.audit")


def redact(obj: Any, _depth: int = 0) -> Any:
    """Audit-log style: WRITE masking (no secret characters at all), lists capped at 50 items, strings at 500."""
    def _cap(o: Any, d: int = 0) -> Any:
        if d > 8:
            return "[DEPTH]"
        if isinstance(o, dict):
            return {k: _cap(v, d + 1) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [_cap(v, d + 1) for v in list(o)[:50]]
        if isinstance(o, str) and len(o) > MAX_STR:
            return o[:MAX_STR] + f"...[+{len(o) - MAX_STR}]"
        return o
    return _cap(_central_redact(obj, "", strict=True))


def _short(value: Any, limit: int = MAX_STR) -> str:
    """One fully masked, truncated string. Shared by names, handles and diagnostics so the shape cannot drift.

    Uses the diagnostic masker, which drops a serialized secret entirely instead of keeping four characters
    at each edge: the audit sink is a log, not a place where a credential's edges are acceptable.
    """
    text = redact_diagnostic(value if isinstance(value, str) else str(value), limit)
    return text if isinstance(text, str) else str(text)


def arg_keys(args: Any) -> list[str]:
    """The argument *names* of a call: masked, ordered, deduplicated and capped. Never the values.

    A name can still carry a secret in the `secret=abc` sense (a client naming its own argument), so every
    name goes through the same strict masker as any other string. No committed schema has 50 arguments;
    beyond that the list is cut, not the record.
    """
    if not isinstance(args, dict):
        return []
    out: list[str] = []
    for raw in args:
        name = _short(raw, 64)
        if name and name not in out and name not in _WITHHELD_ARG_NAMES:
            out.append(name)
        if len(out) >= MAX_ARG_KEYS:
            break
    return out


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._failed_at: float | None = None   # last sink-failure diagnostic, for the once-per-window rule
        self._dropped = 0                      # records lost since the last diagnostic (reported once, bounded)

    def build(self, *, key_id: str, key_name: str, tool: str, args: Any, profile: str | None,
              status: str, duration_ms: float, detail: str = "", client: str = "",
              client_session: str = "", meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """The bounded record as it would be written. Pure: no I/O, so callers and tests can inspect it."""
        rec: dict[str, Any] = {
            "ts": round(time.time(), 3), "key_id": _short(key_id, 64), "key_name": _short(key_name, 64),
            "tool": _short(tool, 80), "arg_keys": arg_keys(args), "profile": profile, "status": status,
            "duration_ms": round(duration_ms, 1),
        }
        if client:                                  # who called (header-derived label) and the handle it chose
            rec["client"] = _short(client, 64)
        if client_session:
            rec["client_session"] = _short(client_session)
        if detail:
            rec["detail"] = _short(detail, MAX_DETAIL)
        for key in _META_KEYS:                      # closed allowlist: a caller cannot slip a payload in
            value = (meta or {}).get(key)
            if isinstance(value, bool):
                rec[key] = value
            elif key in ("access", "via") and isinstance(value, str):
                rec[key] = _short(value, 16)
        decision = (meta or {}).get("decision")     # a fixed enum, so it bounds itself
        if isinstance(decision, str) and decision in DECISIONS:
            rec["decision"] = decision
        resolved = (meta or {}).get("resolved")     # how many pending approvals this answer settled (0 or 1)
        if isinstance(resolved, int) and not isinstance(resolved, bool) and 0 <= resolved <= 1:
            rec["resolved"] = resolved
        return rec

    def wants_arg_keys(self, tool: "Any") -> bool:
        """Whether this tool's record carries argument names.

        Only a `secrets`-class tool loses them entirely: a call whose whole purpose is to write a value
        should not even name the parameter it wrote, because the name is derived from the secret's owner
        (`FOO_API_KEY`). Every other class records names, never values.
        """
        return not (tool is not None and getattr(tool, "secrets", False))

    def write(self, *, key_id: str, key_name: str, tool: str, args: Any, profile: str | None,
              status: str, duration_ms: float, detail: str = "", client: str = "",
              client_session: str = "", meta: dict[str, Any] | None = None) -> None:
        """Append one bounded record. A sink failure is swallowed after at most one bounded diagnostic.

        `meta` adds the caller's fixed facts about this call (access class, door, dry_run) so all entry
        points write the same shape; its keys are not arbitrary — `build` keeps a closed allowlist.
        """
        try:
            rec = self.build(key_id=key_id, key_name=key_name, tool=tool, args=args, profile=profile,
                             status=status, duration_ms=duration_ms, detail=detail, client=client,
                             client_session=client_session, meta=meta)
            line = json.dumps(rec, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:           # unencodable record: same handling as a dead sink
            self._report_failure(exc)
            return
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                new = not self.path.exists()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                if new:
                    self.path.chmod(0o600)
        except OSError as exc:                            # a broken sink must never break the call it audits
            self._report_failure(exc)
            return
        if self._failed_at is not None or self._dropped:
            with self._lock:
                self._failed_at, self._dropped = None, 0

    def _report_failure(self, exc: BaseException) -> None:
        """One bounded line per window on the process log — never in a tool result, never per call."""
        now = time.monotonic()
        with self._lock:
            self._dropped += 1
            last = self._failed_at
            if last is not None and now - last < _FAILURE_LOG_EVERY:
                return
            self._failed_at = now
            dropped, self._dropped = self._dropped, 0
        kind = type(exc).__name__
        what = _short(str(exc) or kind, MAX_DETAIL)
        try:
            log.warning("audit sink write failed (%s: %s); %d record(s) dropped since last diagnostic; auditing continues",
                        kind, what, dropped)
        except Exception:  # noqa: BLE001 - logging must not raise into a tool call either
            pass

    def tail(self, n: int = 50, tool: str | None = None, key: str | None = None) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict] = []
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if tool and rec.get("tool") != tool:
                continue
            if key and key not in (rec.get("key_id"), rec.get("key_name")):
                continue
            out.append(rec)
            if len(out) >= max(1, min(n, 500)):
                break
        return list(reversed(out))
