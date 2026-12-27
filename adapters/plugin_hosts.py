"""Plugin hosts that keep dying, read from Hermes' own `logs/errors.log`.

Hermes runs a profile's plugins in a host process and restarts it when it exits. The gateway state file says
nothing about it: the warning in `errors.log` is the only trace another process can see (hermcp #242). Read-only,
bounded to the tail of the log; only profile names come out, never log text.
"""
from __future__ import annotations

import re
import time
from datetime import datetime

from .. import meta
from ..settings import hermes_home

WINDOW_S = 600.0        # Hermes' own restart window
MIN_EXITS = 3           # one exit after a reload is normal; a loop is not
TAIL_BYTES = 512 * 1024

_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (?:WARNING|ERROR)\b[^:]*hermes_cli\.plugins: "
    r"Plugin host for (.+?) (exited \(|died \d+ times)")


def crashing(names: list[str], now: float | None = None) -> list[str]:
    """The profiles among `names` whose plugin host exited `MIN_EXITS` times within the window, or that Hermes
    gave up restarting in it. No log, or one that cannot be read, reports nothing."""
    home = hermes_home()
    homes = {str(home if n == "default" else home / "profiles" / n): n for n in names}
    path = home / "logs" / "errors.log"
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - TAIL_BYTES))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    meta.note_file(path)
    since = (time.time() if now is None else now) - WINDOW_S
    exits: dict[str, int] = {}
    for line in text.splitlines():
        hit = _LINE.match(line)
        if not hit or hit.group(2) not in homes:
            continue
        try:
            at = datetime.strptime(hit.group(1), "%Y-%m-%d %H:%M:%S").timestamp()   # log time is host local time
        except ValueError:
            continue
        if at >= since:
            name = homes[hit.group(2)]
            exits[name] = exits.get(name, 0) + (MIN_EXITS if hit.group(3).startswith("died") else 1)
    return sorted(n for n, count in exits.items() if count >= MIN_EXITS)
