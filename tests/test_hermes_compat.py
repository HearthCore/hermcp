"""The usage-anchor compat import resolves from the current Hermes Core, wherever Core puts it."""
from __future__ import annotations

import importlib
import importlib.util

import pytest

from hermcp.adapters import hermes_compat


def test_capture_usage_anchor_resolves_and_normalises_to_a_dict():
    anchor = hermes_compat.capture_usage_anchor(1234, 56, [{"role": "user", "content": "x"}])
    # The symbol must come from *some* Core module, old or new path, not a local stub.
    module = importlib.import_module("agent.compaction.usage_anchor") if importlib.util.find_spec(
        "agent.compaction.usage_anchor") else importlib.import_module("agent.usage_anchor")
    assert hasattr(module, "capture_usage_anchor")
    assert isinstance(anchor, dict) and anchor.get("prompt_tokens") == 1234


def test_anchored_reading_resolves_and_is_callable():
    assert callable(hermes_compat.anchored_reading)


def test_missing_module_raises_instead_of_silently_degrading(monkeypatch):
    """If neither Core path provides the module, the import must fail loudly, never skip."""
    monkeypatch.setattr(hermes_compat, "_USAGE_ANCHOR_MODULES", ("agent.__no_such_anchor_module__",))
    with pytest.raises(ModuleNotFoundError):
        hermes_compat.capture_usage_anchor(1, 2, [])
