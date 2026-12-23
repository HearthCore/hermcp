"""Test helper (#150): write the gateway roster a running gateway publishes, so the Ledger aggregate has a served set.

Lives next to the tests; imported by name (the tests directory is on sys.path, as for test_approvals_multiplex).
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def serve_profiles(home, names) -> None:
    """A live gateway_state.json (this process is the gateway) naming exactly these served profiles."""
    (Path(home) / "gateway_state.json").write_text(json.dumps(
        {"pid": os.getpid(), "gateway_state": "running", "served_profiles": list(names)}))
