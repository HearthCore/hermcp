"""Verified origin chain for a native clarification (#205, contract comment "nested provenance").

A clarification is raised inside ONE native run. That run belongs to a session, the session is
itself possibly a delegate child of another one (``delegate_task``), several levels deep, and the
whole chain may be rooted in a Named Bot Chat, a workstream, a Kanban card. A parent-chat observer
must be able to tell a deeply nested clarification apart from one of its own roots without ever
receiving an ancestor's transcript.

The chain is therefore *read*, level by level, from the profile's own native store
(``state.db``), with the same fail-closed reader the session-lineage slice already uses
(:mod:`adapters.session_lineage`):

* a level is **verified** only when the child's ``model_config`` names the parent it also has as
  ``parent_session_id`` via ``_delegate_from`` (or the couple is the row and its proven compression
  continuation — that is the same conversation, not a nested level);
* levels above the top-most verified parent are only reported as **root hints** when a recorded
  origin (workstream / Kanban / named chat in the ledger, native ``source``/``model_config`` markers)
  points at them; the native store offers no edge, so nothing is invented;
* a cycle, an unreadable store, a store that is not there, or any reader that is not the local
  profile's store makes the chain ``unverified`` with no ids at all.

Only ids and types travel (``session``, ``run``, ``named_chat``, ``workstream``, ``card``); no
question text, no transcript, no ancestor content.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from . import session_lineage as SL

DEPTH = 8               # delegated levels read upward (each costs a handful of bounded reads)
MAX_ID = 256
TYPES = ("session", "run", "named_chat", "workstream", "card", "profile")

VERIFIED = "verified"
UNVERIFIED = "unverified"
PARTIAL = "partial"

# Native `source` values that mean the session was started by something other than a person.
_SOURCE_LABELS = {"delegation": "delegation", "delegate": "delegation", "kanban": "kanban",
                  "cron": "cron", "workstream": "workstream"}


def _ident(value: Any) -> str | None:
    if isinstance(value, str) and 0 <= len(value) <= MAX_ID and value and "*" not in value:
        return value
    return None


def _link(kind: str, ident: str, **extra: Any) -> dict:
    """One chain level. ``verified`` is set by the caller that proved the edge into it."""
    return {"type": kind, "id": ident, **{k: v for k, v in extra.items() if v is not None}}


def _delegator(con, row) -> str | None:
    """The verified delegating parent of ``row``, or None. Uses the S6 marker rules, never a guess."""
    parent_id = row.parent_session_id
    if not parent_id or row.source == "tool":
        return None
    parent = SL.read_row(con, parent_id)
    if parent is None or not parent.config_ok or not row.config_ok:
        return None
    if not SL.is_delegate_child(row, parent_id):
        return None
    return parent_id


def _same_conversation(con, child_id: str, parent_id: str) -> bool:
    """Whether ``parent_id`` is the same native conversation as ``child_id`` (compression continuation)."""
    res = SL._resolve(con, parent_id)
    return res.status == SL.OK and child_id in res.segments


def _root_hints(row, ledger_origin: dict | None) -> list[dict]:
    """Ancestors the native store cannot prove, taken from records that CAN name them.

    Native markers are facts the row itself carries: the ``model_config`` keys of the run that
    delegated, and of the run everything started from. The ledger origin (the workstream or Kanban
    binding hermcp recorded when a run was admitted) is a record of an edge that existed. Neither is
    a native edge, so both are only ever hints.
    """
    hints: list[dict] = []
    markers = getattr(row, "markers", {}) or {}
    for kind, marker in (("named_chat", "_named_chat"), ("workstream", "_workstream_id"),
                         ("card", "_kanban_card"), ("run", "_root_run")):
        value = _ident(markers.get(marker))
        if value:
            hints.append(_link(kind, value, verified=False))
    if ledger_origin:
        for kind, key in (("workstream", "workstream_id"), ("card", "card_id"), ("named_chat", "named_chat")):
            value = _ident(ledger_origin.get(key))
            if value and not any(h["type"] == kind and h["id"] == value for h in hints):
                hints.append(_link(kind, value, verified=False))
    return hints


def _open(db_path: str | None):
    if not db_path:
        return None
    return SL.open_readonly(db_path)


def origin_chain(*, db_path: str | None, profile: str, session_id: str | None, run_id: str | None,
                 leaf_run_id: str | None = None, ledger_origin: dict | None = None) -> dict:
    """The bounded, verified chain of one clarification.

    Shape::

        {"status": "verified" | "partial" | "unverified",
         "profile": "default",
         "chain": [{"type": "run", "id": "...", "verified": true},       # leaf, always last
                   {"type": "session", "id": "...", "verified": true},
                   {"type": "session", "id": "...", "verified": true},   # delegating parent
                   ...],                                                 # root first
         "depth": 2,                                                     # nested levels proven
         "root_hint": {...} | absent,                                    # only when the store stops
         "detail": "..."}                                                # why unverified/partial
    """
    out: dict[str, Any] = {"status": UNVERIFIED, "profile": profile, "chain": [], "depth": 0}
    leaf_session = _ident(session_id)
    if leaf_session is None:
        out["detail"] = "the clarification has no native session id"
        return out
    con = _open(db_path)
    if con is None:
        out["detail"] = "this profile's native store is not readable here"
        return out
    try:
        con.execute("BEGIN")
        return _walk(con, out, leaf_session, run_id, leaf_run_id, ledger_origin)
    except Exception as exc:  # noqa: BLE001 - fail closed: an unreadable walk is no chain
        out.update(status=UNVERIFIED, chain=[], depth=0, detail=f"chain read failed: {type(exc).__name__}")
        return out
    finally:
        con.close()


def _walk(con, out: dict, leaf_session: str, run_id: str | None, leaf_run_id: str | None,
          ledger_origin: dict | None) -> dict:
    row = SL.read_row(con, leaf_session)
    chain: list[dict] = []
    if row is None:
        out.update(detail="the clarification's session is not in this profile's store")
        return out
    if not row.config_ok:
        out.update(detail="the session's model_config is unreadable")
        return out
    # The leaf run id is what the caller asked about; it is a run of the leaf session only when the
    # gateway said so (run_id from the run status), never from text.
    leaf = {"type": "session", "id": leaf_session, "verified": True}
    if _ident(leaf_run_id or run_id):
        leaf = {"type": "run", "id": leaf_run_id or run_id, "verified": True}
    chain.append(leaf)
    chain.append({"type": "session", "id": leaf_session, "verified": True})

    current, seen, depth = row, {leaf_session}, 0
    top = row
    while depth < DEPTH:
        parent_id = _delegator(con, current)
        if parent_id is None:
            # A compression continuation of the leaf is the same conversation, not a level: it is
            # reported inside the session link only when the store proves it.
            break
        if parent_id in seen:
            out.update(status=UNVERIFIED, chain=[], depth=0, detail="delegation cycle in the native store")
            return out
        seen.add(parent_id)
        parent = SL.read_row(con, parent_id)
        chain.append({"type": "session", "id": parent_id, "verified": True})
        current, top, depth = parent, parent, depth + 1
    else:
        out.update(status=PARTIAL, chain=chain, depth=depth, detail=f"delegation chain longer than {DEPTH}")

    if depth == 0 and top.source == "tool":
        out.update(detail="the session is a tool-run row; no delegating parent is recorded for it")
    hints = _root_hints(top, ledger_origin)
    if hints:
        out["root_hint"] = hints[0] if len(hints) == 1 else hints
        if out.get("status") != PARTIAL:
            out["status"] = PARTIAL
            out["detail"] = out.get("detail") or "top-most delegating session has no native edge above it"
    elif out.get("status") != PARTIAL:
        out["status"] = VERIFIED
        label = _SOURCE_LABELS.get(str(top.source or ""))
        if label:
            out["origin_label"] = label
    out["chain"] = chain
    out["depth"] = depth
    return out


def named_root(chain: dict) -> dict | None:
    """The named root of a chain: the top-most verified link, plus what records say it belongs to.

    An ``unverified`` chain has no root — unknown stays unknown.
    """
    if not isinstance(chain, dict) or chain.get("status") == UNVERIFIED:
        return None
    links = chain.get("chain") or []
    if not links:
        return None
    root = dict(links[0]) if links[0].get("type") != "run" else (dict(links[1]) if len(links) > 1 else dict(links[0]))
    root["profile"] = chain.get("profile")
    hints = chain.get("root_hint")
    if isinstance(hints, dict):
        root["belongs_to"] = hints
    elif isinstance(hints, list) and hints:
        root["belongs_to"] = hints[0]
    if chain.get("origin_label"):
        root["origin_label"] = chain["origin_label"]
    return root


def matches(chain: dict, selector: dict) -> bool | None:
    """Whether a chain provably contains a selector's link.

    True when every key of ``selector`` names the same verified link; False when the store proves the
    chain does NOT contain it (a verified chain and the link is absent); None when the store cannot
    say (unverified chain, or every key is a hint rather than an edge).
    """
    if not isinstance(chain, dict) or not isinstance(selector, dict) or not selector:
        return None
    links = chain.get("chain") or []
    for link in links:
        if all(link.get(k) == v for k, v in selector.items()):
            return True
    return None if chain.get("status") == UNVERIFIED or not links else False


# -- subscription matching -------------------------------------------------------------------------
def selector_kind(session_keys: dict) -> str | None:
    """The exact selector kind a session-source subscription names, or None when it is malformed.

    This is only about *which* selector a subscription is; authorization stays in the per-source
    slice's own ``authorize_subscribe``/``authorize_delivery`` and is never widened here.
    """
    if set(session_keys) == {"session_id"} and _ident(session_keys["session_id"]):
        return "session_source"
    return None


def chain_as_text(chain: dict) -> str:
    """One human-readable line for docs/tests: ``run r1 <- session s1 <- session s0 (verified)``."""
    if not isinstance(chain, dict):
        return "<none>"
    parts = [f"{link['type']} {link['id']}" for link in chain.get("chain") or []]
    return (" <- ".join(parts) or "<none>") + f" [{chain.get('status')}]"


def quote_id(ident: str) -> str:
    """Percent-encode an id for reuse in a relative link (no escaping surprises in payloads)."""
    return quote(ident, safe="")