"""tools toolset: list / enable / disable tools and toolsets per platform (via `hermes tools`)."""
from __future__ import annotations

import threading
import time

from .. import config_policy, meta
from ..adapters.common import cli_text, profile_home
from ._cli import run_write
from . import reg

PLATFORM = {"type": "string", "pattern": "^[a-z0-9_-]{1,40}$", "default": "cli",
            "description": "Platform: cli, telegram, discord, api_server, ..."}
NAMES = {"type": "array", "items": {"type": "string", "pattern": "^[A-Za-z0-9_.:-]{1,100}$"}, "minItems": 1,
         "description": "Toolset names (e.g. web) or MCP tools as server:tool"}


# `hermes tools list` is a cold start of the Hermes CLI and takes many seconds on a host with many plugins. The
# answer only changes with the profile's config or its installed plugins, so it is kept until one of those
# changes, and at most LISTING_TTL (bundled plugins change with a Hermes update, which no stamp here sees).
LISTING_TTL = 600.0
_listings: dict[tuple[str, str], tuple[tuple, float, str]] = {}
_listing_lock = threading.Lock()


def _stamp(profile: str) -> tuple:
    home = profile_home(profile)
    out = []
    for path in (home / "config.yaml", home / ".env", home / "plugins", profile_home("default") / "plugins"):
        try:
            st = path.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _listing(profile: str, platform: str, refresh: bool) -> tuple[str, float]:
    """(listing text, age in seconds). One CLI run per profile and platform while nothing changed."""
    key, stamp = (str(profile_home(profile)), platform), _stamp(profile)
    with _listing_lock:
        hit = _listings.get(key)
    if hit and not refresh and hit[0] == stamp and time.monotonic() - hit[1] < LISTING_TTL:
        meta.note_source("cache")
        return hit[2], round(time.monotonic() - hit[1], 1)
    text = cli_text(["tools", "list", "--platform", platform], None if profile == "default" else profile,
                    60).strip()[-15000:]
    with _listing_lock:
        _listings[key] = (stamp, time.monotonic(), text)
    return text, 0.0


@reg.tool("tools_list", toolset="tools", profile_aware=True, core=True,
          description=("Show all tools/toolsets and whether each is enabled for a platform (default cli; use api_server "
                       "or telegram for those surfaces). Free text. A repeated call is answered from a cache "
                       "(`age_s`) until config or plugins change; refresh=true asks Hermes again."),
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
