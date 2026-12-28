"""tools toolset: list / enable / disable tools and toolsets per platform (via `hermes tools`)."""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict

from .. import config_policy, meta
from ..adapters.common import cli_text, profile_home
from ._cli import run_write
from . import reg

PLATFORM = {"type": "string", "pattern": "^[a-z0-9_-]{1,40}$", "default": "cli",
            "description": "Platform: cli, telegram, discord, api_server, ..."}
NAMES = {"type": "array", "items": {"type": "string", "pattern": "^[A-Za-z0-9_.:-]{1,100}$"}, "minItems": 1,
         "description": "Toolset names (e.g. web) or MCP tools as server:tool"}


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


# `hermes tools list` is a cold start of the Hermes CLI and takes many seconds on a host with many plugins. The
# answer only changes with the profile's config or its installed plugins, so it is kept until one of those changes,
# and at most LISTING_TTL.
#
# What the stamp WATCHES, exactly — nothing more is claimed: mtime and size of `config.yaml`, of `.env`, and of the
# profile's and the root `plugins` DIRECTORIES. A change nested deeper is caught when that directory's own mtime
# moves (adding or removing a plugin does) and in any case no later than LISTING_TTL. A coarse invalidation signal,
# not a content hash.
#
# Concurrency: one CLI run per (profile, platform) at a time — a second caller waits for the run in flight instead
# of starting its own. A result is published only when its flight token is still the newest for the key *and* the
# stamp is unchanged, so a slow run that started before a config change can never overwrite the newer answer.
# The CLI never runs while the lock is held: a 60 s cold start would otherwise stall every other profile.
LISTING_TTL = 600.0
WAIT_S = 120.0                                                 # how long a waiter holds for the run in flight
LISTING_LIMIT = 15000
MAX_CACHE = 32                                                 # bounded; a profile x platform matrix is small
_CACHE: OrderedDict[tuple[str, str], tuple[tuple, float, str]] = OrderedDict()   # key -> (stamp, taken, text)
_FLIGHT: dict[tuple[str, str], int] = {}                       # key -> token allowed to publish its result
_RUNNING: dict[tuple[str, str], threading.Event] = {}          # key -> set when the run in flight finishes
_NEXT_TOKEN = 0                                               # monotonic, never reset: tokens are never recycled
_LOCK = threading.Lock()


def _stamp(profile: str) -> tuple:
    """(mtime_ns, size) of the watched paths, fixed order; `None` marks an absent path so its later arrival counts."""
    home = profile_home(profile)
    out = []
    for path in (home / "config.yaml", home / ".env", home / "plugins", profile_home("default") / "plugins"):
        try:
            st = path.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _fresh(hit, stamp: tuple) -> bool:
    return hit is not None and hit[0] == stamp and time.monotonic() - hit[1] < LISTING_TTL


def _store(key: tuple[str, str], stamp: tuple, text: str, token: int) -> None:
    """Publish only when `token` still is the newest flight for the key; otherwise discard instead of clobbering."""
    with _LOCK:                                                # short critical section: no I/O under the lock
        if _FLIGHT.get(key) != token:
            meta.note_source("cache_discarded")
            return
        _CACHE[key] = (stamp, time.monotonic(), text)
        _CACHE.move_to_end(key)
        while len(_CACHE) > MAX_CACHE:                          # evict least recently used
            _CACHE.popitem(last=False)


def _begin(key: tuple[str, str]) -> tuple[int, threading.Event]:
    """Start a flight for `key` under a fresh, unique token. Caller holds `_LOCK`.

    Tokens come from a monotonic global counter that is never reset or recycled, so a token can never be reissued to
    a later flight (no ABA): a flight that lost the race is discarded by number. `_FLIGHT` holds only live flights,
    so it shrinks back to nothing as flights finish — no separate pruning needed.
    """
    global _NEXT_TOKEN
    _NEXT_TOKEN += 1
    token = _NEXT_TOKEN
    event = threading.Event()
    displaced = _RUNNING.get(key)
    _RUNNING[key] = event
    _FLIGHT[key] = token
    if displaced is not None:
        # Taking the key from a live flight retires it: its own cleanup is now owner-aware and will never signal
        # this event, so the wake-up is owed here — otherwise its waiters would sit out the whole timeout.
        displaced.set()
    return token, event


def _release(key: tuple[str, str]) -> None:
    """Drop the publishing right for `key`. Caller holds the lock."""
    _FLIGHT.pop(key, None)


def _run(profile: str, platform: str) -> str:
    """The CLI call itself. Runs with NO lock held — it can take a minute and must never stall other profiles."""
    return cli_text(["tools", "list", "--platform", platform], None if profile == "default" else profile,
                    60)[-(LISTING_LIMIT + 1):]


def _listing(profile: str, platform: str, refresh: bool) -> tuple[str, float]:
    """(listing text, age in seconds). One CLI run per profile and platform while nothing changed.

    Rules, in order:
      1. a fresh cache hit is returned without touching the CLI;
      2. otherwise this caller owns a flight (unique token) and runs the CLI *outside* the lock;
      3. a caller that finds a flight in progress waits for it, then re-validates the entry against the *current*
         stamp — a cache hit is never returned merely because the wait ended, and a caller that still has no fresh
         answer runs for itself. Every flight releases its key and wakes its waiters in a `finally`, error or not.
    """
    key = (str(profile_home(profile)), platform)
    try:
        stamp = _stamp(profile)
    except OSError:
        # Cannot even establish the stamp: no flight to hand to anyone, and nothing may wait on a key we never
        # registered. Run directly; the error surfaces to this caller as it should.
        return _run(profile, platform), 0.0
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and not refresh and _fresh(hit, stamp):
            _CACHE.move_to_end(key)
            age = round(time.monotonic() - hit[1], 1)
            meta.note_source("cache")
            return hit[2], age
        in_flight = None if refresh else _RUNNING.get(key)
        if in_flight is not None:
            token = None
        else:
            token, in_flight = _begin(key)

    if token is None:
        finished = in_flight.wait(timeout=WAIT_S)
        if not finished:
            meta.note_source("cache_waiter_timeout")
        with _LOCK:
            hit = _CACHE.get(key)
        try:
            now_stamp = _stamp(profile)
        except OSError:
            return _run(profile, platform), 0.0
        if finished and hit is not None and _fresh(hit, now_stamp):
            return hit[2], round(time.monotonic() - hit[1], 1)
        with _LOCK:
            if key in _RUNNING:                      # someone else took over: run unjoined, never loop
                own = None
            else:
                own, in_flight = _begin(key)
        if own is None:
            return _run(profile, platform), 0.0
        token = own

    # Own the flight from here. The CLI runs with no lock held.
    try:
        text = _run(profile, platform)
        try:
            after = _stamp(profile)
        except OSError:
            after = None
        if after is not None and after == stamp:
            _store(key, stamp, text, token)
        else:
            with _LOCK:
                if _FLIGHT.get(key) == token:
                    _release(key)                # the answer is already stale: nothing may publish it
        return text, 0.0
    finally:
        # Cleanup is owner-aware: a superseded flight must not be able to pop or signal the flight that replaced
        # it — doing so would remove B's event, strand B's waiters for the whole timeout and let a third caller
        # start while B is still live. Only our own event is ever popped and only our own event is ever set.
        with _LOCK:
            mine = _RUNNING.get(key) is in_flight
            if mine:
                _RUNNING.pop(key, None)
            if _FLIGHT.get(key) == token:
                _release(key)
        if mine:
            in_flight.set()                          # always wake OUR waiters: even a failure must not strand them


_HEADER = re.compile(r"(Built-in toolsets|Plugin toolsets) \([a-z0-9_-]+\):")
_ROW = re.compile(r" +([✓✗]) (enabled|disabled) {2,}(\S+) {2,}(\S.*)")
_NOTE = re.compile(r" +⚠ (.+ removed by agent\.disabled_toolsets: .+ \(.*\))")
_MCP_ROW = re.compile(r" +(\S+) {2,}(all tools enabled|\[(?:include only|excluded): [^\[\]]+\])")
_SECTIONS = {"Built-in toolsets": "builtin", "Plugin toolsets": "plugin"}


def _parse_listing(text: str) -> dict:
    """Parse only the native CLI grammar. Preserve the bounded text when rows were omitted."""
    clipped = len(text) > LISTING_LIMIT
    listing = text[-LISTING_LIMIT:]
    clean = _ANSI.sub("", listing)
    if clipped:
        clean = clean.partition("\n")[2]  # the first retained row may start in the middle of a line
    lines = clean.splitlines()
    torn = bool(lines and not clean.endswith("\n"))
    if torn:
        lines.pop()
    toolsets: list[dict] = []
    servers: list[dict] = []
    sections: set[str] = set()
    section = None
    previous = None
    malformed = unknown = 0
    for line in lines:
        if not line.strip():
            previous = None
            continue
        header = _HEADER.fullmatch(line)
        if header or line == "MCP servers:":
            section = _SECTIONS[header[1]] if header else "mcp"
            if section in sections:
                malformed += 1
            sections.add(section)
            previous = None
            continue
        if section == "mcp" and (server := _MCP_ROW.fullmatch(line)):
            servers.append({"name": server[1], "tools": server[2].strip("[]")})
            continue
        if section in ("builtin", "plugin"):
            if (row := _ROW.fullmatch(line)) and (row[1] == "✓") == (row[2] == "enabled"):
                previous = {"name": row[3], "label": row[4], "enabled": row[2] == "enabled", "source": section}
                toolsets.append(previous)
                continue
            if previous and previous["enabled"] and (note := _NOTE.fullmatch(line)) and "note" not in previous:
                previous["note"] = note[1]
                continue
        previous = None
        if section and line.startswith(" "):
            malformed += 1
        else:
            unknown += 1
            section = None
    if not sections:
        status = "unparsed"
    elif clipped or torn or malformed or unknown or "builtin" not in sections:
        status = "partial"
    else:
        status = "complete"
    result = {"parse_status": status}
    if sections:
        result.update(toolsets=toolsets, mcp_servers=servers)
    if status != "complete":
        result.update(listing=listing.strip(), malformed_rows=malformed, unknown_rows=unknown,
                      truncated=clipped or torn)
    return result


@reg.tool("tools_list", toolset="tools", profile_aware=True, core=True,
          description=("Toolsets and MCP servers of a profile and whether each is enabled for a platform (default "
                       "api_server, the surface chat_send uses; also cli, telegram, discord, ...). Read it before "
                       "delegating a job that needs certain tools. parse_status is complete, partial, or unparsed; non-complete "
                       "results include the native listing fallback. A repeated call is answered from a cache "
                       "(`age_s`) until the profile's config or plugin directories change, and at most 10 minutes; "
                       "that check is coarse (mtime/size of config.yaml, .env and the two plugins directories), not a "
                       "content hash. refresh=true asks Hermes again and supersedes a run already in flight."),
          properties={"platform": {**PLATFORM, "default": "api_server"},
                      "refresh": {"type": "boolean", "default": False}})
def tools_list(ctx, platform="api_server", refresh=False):
    text, age = _listing(ctx.profile, platform, refresh)
    return {"platform": platform, **_parse_listing(text), "age_s": age}


@reg.tool("tools_summary", toolset="tools", profile_aware=True,
          description="Enabled tools per platform (`hermes tools --summary`).")
def tools_summary(ctx):
    p = None if ctx.profile == "default" else ctx.profile
    return {"summary": cli_text(["tools", "--summary"], p, 60).strip()[-15000:]}


def _toggle(name, verb, desc):
    @reg.tool(name, toolset="tools", access="write", profile_aware=True, description=desc,
              properties={"names": NAMES, "platform": PLATFORM}, required=["names"])
    def _fn(ctx, names, platform="cli"):
        if verb == "enable":
            config_policy.authorize_tools_enable(ctx, names)
        return run_write(ctx, f"{verb} {', '.join(names)} on {platform}",
                         ["tools", verb, *names, "--platform", platform])
    return _fn


_toggle("tools_enable", "enable", ("Enable toolsets or MCP tools for a platform; affects which tools the agent can use in new "
                                   "sessions. Below admin only toolsets that cannot run code or change the system (web, "
                                   "vision, tts, ...)."))
_toggle("tools_disable", "disable", ("Disable toolsets or MCP tools for a platform; affects which tools the agent can use in new "
                                     "sessions."))
