"""Which toolset owns which piece of data, and who may see it (issue #159, layer 2).

A key holds a list of toolsets. `*` stands for every toolset except `approvals`, which is a
separate explicit flag (`Scopes.approvals`) on purpose. Data that belongs to a toolset therefore
appears in **no** output of another toolset's tool unless the key holds that toolset: status,
inbox, orchestration and ledger answers are built without it, not redacted after the fact.

Two functions carry the whole decision:

* :func:`holds` -- does this key hold that toolset?
* :func:`scope_view` -- the profile-narrowed view the data is built from, per toolset.

The contract per toolset is deliberately coarse and matches the callers' own rule: an `*` key sees
everything, a key with several named toolsets sees the profiles it may see, and a key with exactly one
named toolset is *pinned* -- it sees only its own profile. That is the state a producer key is in
(`profiles=[one], toolsets=[one]`, e.g. a cron-watch or kanban key), and it is the state in which the
other toolsets' content must not leak. A read-only Ledger view (`toolsets=['*']`) is unaffected.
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


def pinned_profile(scopes: Any) -> str | None:
    """The one profile a key with exactly ONE named toolset is confined to, or None.

    `*` keys and multi-toolset keys keep the profile rule they already had; only the single-toolset
    key is narrowed, because that key exists for exactly that toolset's work and nothing else. A key
    that names one toolset but no profile (`profiles=['*']`) is restricted by neither and stays None.
    """
    try:
        profiles = getattr(scopes, "profiles", None)
        if not isinstance(profiles, (list, tuple)) or not profiles or "*" in profiles:
            return None
        if len(named(scopes)) != 1 or not isinstance(profiles[0], str) or not profiles[0]:
            return None
        return profiles[0]
    except Exception:  # noqa: BLE001
        return None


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
    widened. A pinned key (see :func:`pinned_profile`) is cut down to its own profile.
    """
    base = [p for p in (profiles or []) if isinstance(p, str) and p]
    if not holds(scopes, toolset):
        return View(profiles=[], native=False)
    own = pinned_profile(scopes)
    if own is not None:
        base = [p for p in base if p == own]
    return View(profiles=base, native=True)


def hidden_toolsets(scopes: Any) -> list[str]:
    """The toolsets this key does not hold -- reported so a client knows what is missing, not seen."""
    return [name for name in KNOWN if not holds(scopes, name)]
