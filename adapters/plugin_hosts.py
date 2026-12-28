"""Plugin hosts that keep dying, read from Hermes' own `logs/errors.log`.

Hermes runs a profile's plugins in a host process and restarts it when it exits. The gateway state file says
nothing about it: the warning in `errors.log` is the only trace another process can see (hermcp #242). Read-only.
Only profile names and counts come out, never log text.

Two things this module is careful about, because the log is appended to by other processes while it is read:

* **A line written during the read.** The tail is read as a series of snapshots. A chunk is accepted only up to
  its last complete newline, so a line a writer is still appending is never half-parsed. After a snapshot the file
  is stat'ed again and the read *resumes from where the last complete line ended*, so lines appended in between
  are picked up instead of being lost. If the file got *shorter* than the snapshot (rotation or truncation), the
  chunks already collected belong to a different file and are dropped, and the read starts again once from the new
  end. After `MAX_ATTEMPTS` the read settles for what it has.
* **The window.** `[now - WINDOW_S, now]` is enforced on both bounds from a single `now` sampled *before* the
  read, so a slow read cannot widen the window at either end.
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime

from .. import meta
from ..settings import hermes_home

WINDOW_S = 600.0        # 10 minutes; both bounds enforced, never implied
MIN_EXITS = 3           # one exit after a reload is normal; a loop is not
TAIL_BYTES = 512 * 1024
MAX_ATTEMPTS = 3        # one retry per detected rewrite, then settle for what the last snapshot held

_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (?:WARNING|ERROR)\b[^:]*hermes_cli\.plugins: "
    r"Plugin host for (.+?) (exited \(|died \d+ times)")


def _tail_resumable(path) -> tuple[str, float]:
    """(complete-line text from the tail, the `now` the window is measured against).

    Never returns a torn line. Resumes after appended data; restarts when the file shrank under the read.
    """
    now = time.time()
    chunks: list[str] = []
    offset: int | None = None
    seen_size: int | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            st = os.stat(path)
        except OSError:
            return "".join(chunks), now
        if seen_size is not None and st.st_size < seen_size:      # rewritten under us
            chunks.clear()
            offset = None
        start = offset if offset is not None else max(0, st.st_size - TAIL_BYTES)
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            return "".join(chunks), now
        seen_size = st.st_size
        if data:
            cut = data.rfind(b"\n")
            if cut == -1:                                        # one unfinished line: nothing usable yet
                offset = start + len(data)
            else:
                chunks.append(data[: cut + 1].decode("utf-8", "replace"))
                offset = start + cut + 1
        if offset is not None and offset >= seen_size:            # nothing new since the snapshot
            break
    return "".join(chunks), now


def crashing(names: list[str], now: float | None = None) -> list[str]:
    """The profiles among `names` whose plugin host exited `MIN_EXITS` times in `[now-WINDOW_S, now]`, or that
    Hermes gave up restarting in it. No log, or one that cannot be read, reports nothing."""
    home = hermes_home()
    homes = {str(home if n == "default" else home / "profiles" / n): n for n in names}
    path = home / "logs" / "errors.log"
    try:
        if not path.is_file():
            return []
        text, sampled = _tail_resumable(path)
    except OSError:
        return []
    meta.note_file(path)
    end = sampled if now is None else now
    since, until = end - WINDOW_S, end
    exits: dict[str, int] = {}
    for line in text.splitlines():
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
    return sorted(n for n, count in exits.items() if count >= MIN_EXITS)
