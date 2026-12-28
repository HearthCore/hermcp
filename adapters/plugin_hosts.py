"""Plugin hosts that keep dying, read from Hermes' own `logs/errors.log`.

Hermes runs a profile's plugins in a host process and restarts it when it exits. The gateway state file says
nothing about it: the warning in `errors.log` is the only trace another process can see (hermcp #242). Read-only.
Only profile names and counts come out, never log text.

One bounded snapshot of the open file is read per observation. Log coverage can be partial on busy
logs or unknown during rotation. A complete line has to fall in the closed ten-minute time window.
"""
from __future__ import annotations

import os
import re
import stat
import time
from datetime import datetime

from .. import meta
from ..settings import hermes_home

WINDOW_S = 600.0        # 10 minutes; both bounds enforced, never implied
MIN_EXITS = 3           # one exit after a reload is normal; a loop is not
TAIL_BYTES = 512 * 1024

_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (?:WARNING|ERROR)\b[^:]*hermes_cli\.plugins: "
    r"Plugin host for (.+?) (exited \(|died \d+ times)")


def _tail_snapshot(path) -> tuple[bytes, str]:
    """Return complete lines and coverage of the sampled file, using at most TAIL_BYTES."""
    try:
        # Nonblocking open keeps a replaced log (for example a FIFO) from stalling health.
        with open(path, "rb", buffering=0, opener=_open_log) as fh:
            before = os.fstat(fh.fileno())
            if not stat.S_ISREG(before.st_mode):
                return b"", "unknown"
            start = max(0, before.st_size - TAIL_BYTES)
            fh.seek(start)
            data = fh.read(before.st_size - start)
            after = path.stat()
    except OSError:
        return b"", "unknown"
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino) or len(data) != before.st_size - start:
        return b"", "unknown"
    if after.st_size < before.st_size or (after.st_size == before.st_size and after.st_mtime_ns != before.st_mtime_ns):
        return b"", "unknown"
    meta.note_file(path)
    partial = start > 0 or after.st_size > before.st_size or bool(data and not data.endswith(b"\n"))
    if start:
        # The first byte is a boundary witness within the same read budget.
        _, _, data = data.partition(b"\n")
    return data[:data.rfind(b"\n") + 1], "partial" if partial else "complete"


def _open_log(path, flags):
    return os.open(path, flags | os.O_NONBLOCK)


def observe(names: list[str], now: float | None = None) -> dict:
    """Scoped lower-bound crash evidence from complete lines in the selected window."""
    sampled = time.time()
    home = hermes_home()
    homes = {str(home if n == "default" else home / "profiles" / n): n for n in names}
    text, evidence = _tail_snapshot(home / "logs" / "errors.log")
    end = sampled if now is None else now
    since, until = end - WINDOW_S, end
    exits: dict[str, int] = {}
    for line in text.decode("utf-8", "replace").split("\n"):
        hit = _LINE.match(line)
        if not hit or hit.group(2) not in homes:
            continue
        try:
            at = datetime.strptime(hit.group(1), "%Y-%m-%d %H:%M:%S").timestamp()   # log time is host local time
        except ValueError:
            continue
        if since <= at <= until:
            name = homes[hit.group(2)]
            exits[name] = exits.get(name, 0) + (MIN_EXITS if hit.group(3).startswith("died") else 1)
    return {"crashing": sorted(n for n, count in exits.items() if count >= MIN_EXITS), "evidence": evidence}


def crashing(names: list[str], now: float | None = None) -> list[str]:
    return observe(names, now)["crashing"]
