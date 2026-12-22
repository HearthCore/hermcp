"""Which toolset owns which piece of data, and who may see it (issue #159, layer 2).

A key holds a list of toolsets. `*` stands for every toolset except `approvals`, which is a
separate explicit flag (`Scopes.approvals`) on purpose. Data that belongs to a toolset therefore
appears in **no** output of another toolset's tool unless the key holds that toolset: status,
inbox, orchestration and ledger answers are built without it, not redacted after the fact.

Two functions carry the whole decision:

* :func:`holds` -- does this key hold that toolset?
* :func:`scope_view` -- the profile-narrowed view the data is built from, per toolset.

The profile rule is the key's own profile scope, for every toolset and every number of toolsets: a key
reads the rows of all the profiles it is authorized for, and the same rows in every view (status,
inbox, orchestration, ledger). A key without a toolset reads nothing of that toolset's source.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

# Toolsets whose content appears in another toolset's output (see the module docstring).
KNOWN = ("cron", "kanban", "sessions", "plugins", "mcp", "skills", "providers")


def holds(scopes: Any, toolset: str) -> bool:
    """Does this key hold ``toolset``?

    `*` covers every toolset except `approvals`; nothing else is implied. An unreadable scope object
    holds nothing (fail closed).
    """
    try:
        toolsets = getattr(scopes, "toolsets", None)
        if not isinstance(toolsets, (list, tuple)) or not toolsets:
            return False
        if toolset == "approvals":
            return getattr(scopes, "approvals", False) is True
        return "*" in toolsets or toolset in toolsets
    except Exception:  # noqa: BLE001 - an unreadable scope grants nothing
        return False


def named(scopes: Any) -> list[str]:
    """The toolsets a key names explicitly (`*` is not a name)."""
    toolsets = getattr(scopes, "toolsets", None)
    if not isinstance(toolsets, (list, tuple)):
        return []
    return [t for t in toolsets if isinstance(t, str) and t and t != "*"]


@dataclass(frozen=True)
class View:
    """What one key may read for one toolset.

    ``profiles``: the profiles whose rows may be read (already narrowed to the key's own profiles).
    ``native``: whether the source is reachable at all -- a toolset the key does not hold gets no
    reading of its source, so the answer cannot carry its content by accident.
    """

    profiles: list[str]
    native: bool


def scope_view(scopes: Any, toolset: str, profiles: Iterable[str] | None) -> View:
    """The read view for ``toolset``, derived from the same profiles the caller already collected.

    ``profiles`` is what the caller gathered under the key's profile scope; it is reused, never
    widened and never narrowed further by the number of toolsets the key names.
    """
    base = [p for p in (profiles or []) if isinstance(p, str) and p]
    if not holds(scopes, toolset):
        return View(profiles=[], native=False)
    return View(profiles=base, native=True)


def hidden_toolsets(scopes: Any) -> list[str]:
    """The toolsets this key does not hold -- reported so a client knows what is missing, not seen."""
    return [name for name in KNOWN if not holds(scopes, name)]
