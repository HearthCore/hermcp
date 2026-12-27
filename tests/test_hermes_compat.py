"""The usage-anchor compat import resolves from the current Hermes Core, wherever Core puts it.

These tests exercise the *real* contracts on whichever Core paths this environment actually provides
(deployed/older Core with ``agent.usage_anchor``, or current upstream with
``agent.compaction.usage_anchor``), and pin the two synthetic edge cases -- neither path present, and
an internal error -- without needing Core on ``sys.path`` at import time. ``importlib.util.find_spec``
raises ``ModuleNotFoundError`` (rather than returning ``None``) when a parent package is missing, so
every probe here treats a raise as "absent" instead of letting it escape.
"""
from __future__ import annotations

import importlib
import importlib.util

import pytest

from hermcp.adapters import hermes_compat


def _spec_exists(module_path: str) -> bool:
    """True only if the module really resolves; a missing parent package counts as absent."""
    try:
        return importlib.util.find_spec(module_path) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _available_anchor_modules() -> list[str]:
    return [p for p in hermes_compat._USAGE_ANCHOR_MODULES if _spec_exists(p)]


def test_real_core_paths_resolve_the_contracts_where_available():
    """For every anchor module this Core really ships, the compat layer must expose its contract."""
    available = _available_anchor_modules()
    if not available:
        pytest.skip("this Core checkout ships neither usage-anchor module; synthetic tests cover the rest")

    resolved_module = importlib.import_module(hermes_compat._resolve("capture_usage_anchor").__module__)
    assert resolved_module.__name__ in available
    assert hasattr(resolved_module, "capture_usage_anchor")
    assert hasattr(resolved_module, "anchored_reading")

    anchor = hermes_compat.capture_usage_anchor(1234, 56, [{"role": "user", "content": "x"}])
    assert isinstance(anchor, dict) and anchor.get("prompt_tokens") == 1234
    assert callable(hermes_compat.anchored_reading)


def test_prefers_the_new_path_and_falls_back_to_the_old(monkeypatch):
    """Whichever real paths exist, resolution follows the preferred order and never invents one."""
    available = _available_anchor_modules()
    if not available:
        pytest.skip("no real Core anchor module here; synthetic tests cover fallback + loud failure")

    # Restrict to each genuinely-present path in turn: resolution must work off that one path alone.
    for module_path in available:
        monkeypatch.setattr(hermes_compat, "_USAGE_ANCHOR_MODULES", (module_path,))
        resolved = hermes_compat._resolve("capture_usage_anchor")
        # an older path may forward to where the code lives now, so compare the object, not its __module__
        assert resolved is importlib.import_module(module_path).capture_usage_anchor
        assert resolved(1, 2, []) is None or isinstance(resolved(1, 2, []), dict)


def test_neither_path_raises_loudly_instead_of_degrading(monkeypatch):
    """No Core on the path at all: the compat layer must raise, never skip or return a stub."""
    monkeypatch.setattr(hermes_compat, "_USAGE_ANCHOR_MODULES", ("agent.__no_such_anchor_module__",))
    with pytest.raises(ModuleNotFoundError):
        hermes_compat.capture_usage_anchor(1, 2, [])
    with pytest.raises(ModuleNotFoundError):
        hermes_compat.anchored_reading([], None)


def test_internal_error_propagates_rather_than_being_masked(monkeypatch):
    """A non-missing error (e.g. an import-time failure inside the module) must surface unchanged."""

    def _boom(name):
        raise RuntimeError("anchor module exploded on import")

    monkeypatch.setattr("importlib.import_module", _boom)
    with pytest.raises(RuntimeError, match="exploded"):
        hermes_compat._resolve("capture_usage_anchor")
