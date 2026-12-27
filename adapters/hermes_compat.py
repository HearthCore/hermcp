"""Import shims for symbols whose module path moves in Hermes Core.

Hermes Core is not pinned by the plugin; the CI and host install whatever the Core checkout
provides. Upstream has moved the usage-anchor helpers out of ``agent.usage_anchor`` into
``agent.compaction.usage_anchor`` (commit 44ae71fdb, "refactor(compaction): move anchors,
image_token_cost, usage_anchor, context_pin, context_breakdown into agent/compaction").
They have since moved again, into ``agent.compaction.context_accounting``, leaving a forwarding module behind.
Resolve the symbol from the newest path first, then the older ones, so the same code works against an older
and a newer Core without a skip, a pin, or a Core change. If no path provides it the import
raises loudly -- silence here would hide a genuine incompatibility.
"""
from __future__ import annotations

# Candidate module paths for the usage-anchor helpers, newest first.
_USAGE_ANCHOR_MODULES = ("agent.compaction.context_accounting", "agent.compaction.usage_anchor", "agent.usage_anchor")


def _resolve(attr: str):
    import importlib

    last_error: ModuleNotFoundError | None = None
    for module_path in _USAGE_ANCHOR_MODULES:
        try:
            module = importlib.import_module(module_path)
        except ModuleNotFoundError as exc:
            last_error = exc
            continue
        return getattr(module, attr)
    # No location has the module: surface the original error instead of masking it.
    raise last_error or ModuleNotFoundError(f"no module provides {attr}")


def capture_usage_anchor(*args, **kwargs):
    return _resolve("capture_usage_anchor")(*args, **kwargs)


def anchored_reading(*args, **kwargs):
    return _resolve("anchored_reading")(*args, **kwargs)
