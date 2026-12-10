"""Per-key call budget for tool dispatch: one sliding window per key, plus one per access class.

Why these numbers (measured, not guessed — HearthCore/hermcp#108): the service's own seven-day audit
log, 2,744 key-minutes over four keys, peaks at 12 calls in one wall-clock minute and 14 in one
rolling 60 s window on a single key — read 9/11, write 3/3, admin 0. The ceilings sit far above that
(120/min overall, read 60 / write 20 / admin 5), so no client we have ever measured loses a call; a
key that does hit them is the runaway or the leaked key this exists for.

Two properties shape the answer more than the numbers do:

- a refused call costs nothing and is audited with ``status = rate_limited`` (``registry.invoke``
  logs every outcome), so the log keeps telling the truth about what was turned away;
- ``retry_after`` stays short (``RETRY_AFTER_CAP_S``). Three error results in a row make the Hermes
  MCP client pause the entire server for 60 s, so a "retry in 47 s" would cost the client a full
  outage instead of a pause. That cap exists for that client only: a caller without the breaker (the
  Ledger page, whose notice a browser draws and whose poll simply retries) passes ``cap=None`` to
  ``check`` and gets the honest wait until the window frees a slot.

In memory, like ``FailLimiter``: a restart forgets the counters. Acceptable for a throttle, not for
an auth control.
"""
from __future__ import annotations

import collections
import math
import threading
import time
from typing import Callable

WINDOW_S = 60.0
# Issue #108 proposal 3: the hint is capped, because the client's circuit breaker (three error
# results in a row) is the expensive part of a long wait. The honest wait is computed from the
# oldest hit in the window and only ever shortened by this cap.
RETRY_AFTER_CAP_S = 5


class RateLimited(Exception):
    """A call was refused by a budget. ``retry_after`` is a hint in whole seconds (at least 1)."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.message, self.retry_after = message, retry_after


class RateLimiter:
    """Sliding-window call budget per key: an overall window and one window per access class.

    ``0`` disables a layer. A class ceiling that is above the overall one is clamped to it, so a
    mistyped environment variable cannot make a class looser than the key limit. Thread-safe: the
    dispatch path runs ``invoke`` in a worker thread.
    """

    def __init__(self, per_min: int = 120, read_per_min: int = 60, write_per_min: int = 20,
                 admin_per_min: int = 5, *, window: float = WINDOW_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.window = float(window)
        self.clock = clock
        self.overall = max(0, int(per_min))
        limits = {"read": read_per_min, "write": write_per_min, "admin": admin_per_min}
        self.classes = {name: max(0, int(value)) for name, value in limits.items()}
        if self.overall:
            for name, value in self.classes.items():
                if value > self.overall:      # settings.py clamps and says so; this is the belt to it
                    self.classes[name] = self.overall
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], collections.deque[float]] = {}

    @property
    def enabled(self) -> bool:
        """Whether any layer is on at all (every ceiling 0 = the limiter costs one attribute read)."""
        return bool(self.overall or any(self.classes.values()))

    def limits(self) -> dict[str, int]:
        """The effective ceilings per minute, for diagnostics and tests."""
        return {"all": self.overall, **self.classes}

    def spent(self, key_id: str) -> int:
        """How many calls ``key_id`` has spent inside the current window (all classes together).

        Counts the overall bucket, the one every billed call fills — so the answer is what the key's
        minute has cost so far, which is what a client and a page both need to see. With the overall
        layer off (``0``) there is no such bucket and the answer is ``0``: a class bucket alone would
        not say how much of the minute is gone.
        """
        if not self.overall:
            return 0
        now = self.clock()
        with self._lock:
            return len(self._trim((key_id, ""), now))

    def check(self, key_id: str, access: str = "", tool: str = "",
              cap: "int | None" = RETRY_AFTER_CAP_S) -> None:
        """Count one call for ``key_id``, or raise :class:`RateLimited` before it runs.

        Called after the scope gate, so a call the key may not make spends nothing. Counting happens
        only when *every* applicable budget still has room: a call refused by its class does not fill
        the overall window either, and a refused call never counts at all.

        ``cap`` shortens the announced ``retry_after``; ``None`` sends the honest wait (see the
        module docstring). The refusal itself is the same either way.
        """
        if not self.enabled:
            return
        budgets = [("", self.overall)]
        if access in self.classes:
            budgets.append((access, self.classes[access]))
        now = self.clock()
        with self._lock:
            windows = []
            for bucket, limit in budgets:
                if not limit:
                    continue
                q = self._trim((key_id, bucket), now)
                if len(q) >= limit:
                    wait = self._retry_after(q[0], now, cap)
                    where = f" {access}" if bucket else ""
                    raise RateLimited(f"{tool or 'call'}{where} limit reached ({limit}/min per key); "
                                      f"retry in {wait}s", wait)
                windows.append((key_id, bucket, q))
            for key_id, bucket, q in windows:
                self._hits.setdefault((key_id, bucket), q).append(now)

    def _trim(self, bucket: tuple[str, str], now: float) -> collections.deque[float]:
        """The hits of ``bucket`` still inside the window; an empty bucket is dropped from the map."""
        q = self._hits.get(bucket)
        if q is None:
            return collections.deque()
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            self._hits.pop(bucket, None)
            return collections.deque()
        return q

    def _retry_after(self, oldest: float, now: float, cap: "int | None" = RETRY_AFTER_CAP_S) -> int:
        """Seconds until the oldest hit leaves the window, shortened to ``cap`` when one is given."""
        wait = math.ceil(self.window - (now - oldest))
        return max(1, wait if cap is None else min(cap, wait))
