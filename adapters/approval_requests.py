"""On-demand approval of one refused call, decided by the owner on the Ledger page.

A tool that needs admin calls `config_policy.require_admin`; with requests switched on that records a request here
and refuses with `approval_pending`. After the owner approves, repeating the exact same call passes once.

Requests are kept in a 0600 file in the data dir, so a restart keeps what is open, with its original deadlines.
No argument value is written there: only keyed digests and the redacted copies the card shows.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..redact import redact
from ..registry import ToolError

log = logging.getLogger("hermcp.approvals")

REQUEST_TTL = 15 * 60        # an unanswered request counts as denied
GRANT_TTL = 10 * 60          # an approval must be used within this time
DENY_COOLDOWN = 60 * 60      # no new request for a call that was just denied
MAX_PENDING_PER_KEY = 3
PAGE_PATH = "/approvals"
# Where the page lived before the approvals surface moved onto its own base. Kept as a redirect
# only; see LedgerApprovalsPage.legacy_redirect.
LEGACY_PAGE_PATH = "/ledger/approvals"
_ENV_REF = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


@dataclass
class Request:
    id: str
    key_id: str
    key_name: str
    profile: str
    tool: str
    call: str                      # digest of key, profile, tool and every argument
    state: str                     # digest of the value the call would replace
    shown: dict[str, str]          # redacted arguments, for the card
    old: str | None                # redacted current value (config changes only)
    reasons: str
    warning: bool                  # the call contains a ${VAR} reference
    created: float
    expires: float
    status: str = "pending"        # pending | approved | denied | used
    decided: float = 0.0
    decided_by: str = ""
    grant_expires: float = field(default=0.0)


def visible(text: str) -> str:
    """Show invisible and direction-changing characters as escapes, so a card cannot read differently
    from what it approves."""
    return "".join(c if c in "\n\t" or unicodedata.category(c)[0] != "C" else f"\\u{ord(c):04x}" for c in text)


def _text(value: Any) -> str:
    return visible(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))


def _shown(ctx) -> dict[str, str]:
    args = ctx.args
    if ctx.tool.secrets:                       # never the value; a bare ${NAME} reference is not a secret
        return {k: _text(v) if k == "name" or (isinstance(v, str) and _ENV_REF.fullmatch(v)) else "(hidden)"
                for k, v in args.items()}
    safe = redact(args, strict=True, partial=True)
    key = _config_key(ctx)
    if key and "value" in args:                # judge the value under its config key, not under "value"
        from . import hconfig
        safe["value"] = hconfig.mask(key, args["value"])
    if key and "key" in args:                  # the name of the setting, not a secret: the card must say which
        safe["key"] = args["key"]
    return {k: _text(v) for k, v in safe.items()}


def _config_key(ctx) -> str | None:
    if ctx.tool.name in ("config_set", "config_unset"):
        return str(ctx.args.get("key") or "") or None
    if ctx.tool.name == "models_auxiliary_set":
        return f"auxiliary.{ctx.args.get('task')}.{ctx.args.get('field')}"
    return None


def _current(ctx) -> tuple[str, str | None]:
    """(exact current value, redacted current value) of the config key this call changes."""
    key = _config_key(ctx)
    if not key:
        return "", None
    from . import hconfig
    raw, shown = hconfig.current_value(ctx.profile, key)
    return raw, _text(shown) if shown is not None else "(not set)"


class ApprovalStore:
    def __init__(self, path: Path, public_origin: str = ""):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._salt, self._requests = self._load()
        self.url = f"{public_origin.rstrip('/')}{PAGE_PATH}" if public_origin else PAGE_PATH

    def _load(self) -> tuple[bytes, dict[str, Request]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return bytes.fromhex(data["salt"]), {r["id"]: Request(**r) for r in data["requests"]}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:   # unreadable: start empty, which refuses more
            log.warning("approval requests in %s are unreadable and dropped: %s", self.path, type(exc).__name__)
        return secrets.token_bytes(32), {}

    def _save(self) -> None:
        """Replace the file. Lock held. A failure raises, so nothing passes that could pass again after a restart."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump({"salt": self._salt.hex(), "requests": [asdict(r) for r in self._requests.values()]}, f)
        os.replace(tmp, self.path)

    def _digest(self, value: Any) -> str:
        data = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")
        return hmac.new(self._salt, data, hashlib.sha256).hexdigest()

    def _prune(self, now: float) -> None:
        """Drop what can no longer matter. Lock held."""
        for rid, r in list(self._requests.items()):
            if ((r.status == "pending" and now >= r.expires)
                    or (r.status == "approved" and now >= r.grant_expires)
                    or (r.status in ("denied", "used") and now >= r.decided + DENY_COOLDOWN)):
                del self._requests[rid]

    def gate(self, ctx, action: str, reason: str) -> None:
        """Return (once) for an approved call; otherwise record a request and refuse."""
        if ctx.dry_run:
            raise ToolError("approval_required", f"{action} needs the owner's approval: {reason}. A dry run does not "
                                                 "ask; make the call without dry_run to request it.")
        who = ctx.principal
        call = self._digest([who.id, who.key_fingerprint, ctx.profile, ctx.tool.name, ctx.args])
        raw, old = _current(ctx)
        state = self._digest(raw)
        now = time.time()
        with self._lock:
            self._prune(now)
            pending = None
            for rid, r in list(self._requests.items()):
                if r.call != call:
                    continue
                if r.status == "denied":
                    raise ToolError("approval_denied", f"{action} was denied by the owner",
                                    guidance="Do not retry or work around this. Tell the user.")
                if r.status == "used":
                    continue
                if r.state != state:                    # the value changed since: what was asked no longer holds
                    del self._requests[rid]
                elif r.status == "approved":
                    r.status, r.decided = "used", now
                    self._save()
                    ctx.approval_id = r.id
                    return
                else:
                    pending = r
            if pending is None:
                if sum(1 for r in self._requests.values()
                       if r.key_id == who.id and r.status == "pending") >= MAX_PENDING_PER_KEY:
                    raise ToolError("approval_limit", f"{MAX_PENDING_PER_KEY} requests of this key are already waiting "
                                                      "for the owner", guidance="Wait until they are decided.")
                pending = Request(
                    id=secrets.token_hex(8), key_id=who.id, key_name=visible(who.name), profile=ctx.profile,
                    tool=ctx.tool.name, call=call, state=state, shown=_shown(ctx), old=old,
                    reasons=visible(f"{action}: {reason}"), warning="${" in json.dumps(ctx.args, default=str),
                    created=now, expires=now + REQUEST_TTL)
                self._requests[pending.id] = pending
                self._save()
        raise ToolError("approval_pending", f"{action} waits for the owner's approval: {reason}",
                        request_id=pending.id, approve_at=self.url,
                        expires_in_s=max(0, int(pending.expires - now)),
                        guidance="Tell the user to open the page and decide. After approval, repeat exactly the same "
                                 "call once. Do not change the arguments and do not work around this.")

    def pending(self) -> list[Request]:
        with self._lock:
            self._prune(time.time())
            return sorted((r for r in self._requests.values() if r.status == "pending"), key=lambda r: r.created)

    def decide(self, request_id: str, approve: bool, by: str) -> Request | None:
        """Decide a pending request. None when it is gone, expired or already decided."""
        now = time.time()
        with self._lock:
            self._prune(now)
            r = self._requests.get(request_id)
            if r is None or r.status != "pending":
                return None
            r.status, r.decided, r.decided_by = ("approved" if approve else "denied"), now, by
            if approve:
                r.grant_expires = now + GRANT_TTL
            self._save()
            return r
