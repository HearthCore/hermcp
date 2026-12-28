"""tools toolset: list / enable / disable tools and toolsets per platform (via `hermes tools`)."""
from __future__ import annotations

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
# of starting its own. A result is published only when its generation is still the newest for the key *and* the
# stamp is unchanged, so a slow run that started before a config change can never overwrite the newer answer.
LISTING_TTL = 600.0
WAIT_S = 120.0                                                 # how long a waiter holds for the run in flight
MAX_CACHE = 32                                                 # bounded; a profile x platform matrix is small
_CACHE: OrderedDict[tuple[str, str], tuple[tuple, float, str]] = OrderedDict()   # key -> (stamp, taken, text)
_GEN: dict[tuple[str, str], int] = {}                          # key -> generation allowed to publish
_RUNNING: dict[tuple[str, str], threading.Event] = {}          # key -> set when the run in flight finishes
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


def _store(key: tuple[str, str], stamp: tuple, text: str, generation: int) -> None:
    """Publish only when this still is the newest run for the key; otherwise discard instead of clobbering."""
    with _LOCK:
        if _GEN.get(key) != generation:
            meta.note_source("cache_discarded")
            return
        _CACHE[key] = (stamp, time.monotonic(), text)
        _CACHE.move_to_end(key)
        while len(_CACHE) > MAX_CACHE:                          # evict least recently used
            _CACHE.popitem(last=False)


def _listing(profile: str, platform: str, refresh: bool) -> tuple[str, float]:
    """(listing text, age in seconds). One CLI run per profile and platform while nothing changed.

    A caller either takes ownership of a run or waits for the one in flight, and then decides for itself. Waiting is
    never a reason to hand back a cache hit: after the wait the entry is revalidated against the *current* stamp,
    and if it is not fresh the caller runs — which re-raises whatever the CLI raises.
    """
    key = (str(profile_home(profile)), platform)
    stamp = _stamp(profile)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and not refresh and _fresh(hit, stamp):
            _CACHE.move_to_end(key)
            age = round(time.monotonic() - hit[1], 1)
            meta.note_source("cache")
            return hit[2], age
        running = None if refresh else _RUNNING.get(key)
        if running is not None:
            generation = None
        else:
            generation, running = _begin(key)

    if generation is None:
        # Join the run in flight. If it finished, revalidate; otherwise run under our own generation.
        finished = running.wait(timeout=WAIT_S)
        if not finished:
            meta.note_source("cache_waiter_timeout")
        with _LOCK:
            hit = _CACHE.get(key)
            if finished and hit is not None and _fresh(hit, _stamp(profile)):
                return hit[2], round(time.monotonic() - hit[1], 1)
            # Never recurse: claim a generation only if the key is free, else run unjoined (worst case duplicate work
            # for one call, never a loop and never a stale answer).
            if key in _RUNNING:
                return _run_cli(profile, platform)
            generation, running = _begin(key)
    return _run_and_publish(profile, platform, key, generation, running)


def _run_cli(profile: str, platform: str) -> tuple[str, float]:
    """The CLI call itself; errors propagate unchanged."""
    text = cli_text(["tools", "list", "--platform", platform], None if profile == "default" else profile,
                    60).strip()[-15000:]
    return text, 0.0


def _begin(key: tuple[str, str]) -> tuple[int, threading.Event]:
    """Start a run for `key` under a new generation. Caller holds `_LOCK`. The bookkeeping dictionaries are pruned
    of keys that are neither cached nor running, so they cannot grow past the cache's own bound."""
    _GEN[key] = _GEN.get(key, 0) + 1
    event = _RUNNING[key] = threading.Event()
    if len(_GEN) > MAX_CACHE * 4:                              # prune leftovers of long-gone profiles
        live = set(_CACHE) | set(_RUNNING)
        for stale in [k for k in _GEN if k not in live]:
            _GEN.pop(stale, None)
    return _GEN[key], event


def _run_and_publish(profile: str, platform: str, key: tuple[str, str], generation: int,
                     running: threading.Event) -> tuple[str, float]:
    """One CLI run, published only if it is still the newest for the key and the stamp did not move meanwhile."""
    stamp = _stamp(profile)
    try:
        text = cli_text(["tools", "list", "--platform", platform], None if profile == "default" else profile,
                        60).strip()[-15000:]
        # Stamp AFTER the run too: if config changed while the CLI ran, its answer describes the old state and must
        # not be cached under the new stamp (it would then look fresh until the next change).
        if _stamp(profile) == stamp:
            _store(key, stamp, text, generation)
        else:
            with _LOCK:
                if _GEN.get(key) == generation:
                    _GEN[key] = generation + 1                 # already stale: nothing may publish it
        return text, 0.0
    finally:
        with _LOCK:
            if _RUNNING.get(key) is running:
                del _RUNNING[key]
        running.set()


@reg.tool("tools_list", toolset="tools", profile_aware=True, core=True,
          description=("Show all tools/toolsets and whether each is enabled for a platform (default cli; use api_server "
                       "or telegram for those surfaces). Free text. A repeated call is answered from a cache "
                       "(`age_s`) until the profile's config or plugin directories change, and at most 10 minutes; "
                       "that check is coarse (mtime/size of config.yaml, .env and the two plugins directories), not a "
                       "content hash. refresh=true asks Hermes again and supersedes a run already in flight."),
          properties={"platform": PLATFORM, "refresh": {"type": "boolean", "default": False}})
def tools_list(ctx, platform="cli", refresh=False):
    text, age = _listing(ctx.profile, platform, refresh)
    return {"platform": platform, "listing": text, "age_s": age}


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
