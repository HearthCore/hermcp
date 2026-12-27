"""Settings: process env > .env next to the package > defaults. Paths resolve via HERMES_HOME."""
from __future__ import annotations

import ipaddress
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
log = logging.getLogger("hermcp.settings")

# Which `.env` is "the plugin's .env". The tests point it at an empty temp dir, so a developer's
# real install (Ledger on, a LAN bind, a public URL) cannot leak into them.
ENV_FILE_VAR = "HERMCP_ENV_FILE"


class ConfigError(ValueError):
    """A hermcp setting has an invalid value. Readable message, no traceback needed (ValueError for compatibility)."""


SCOPES = ("system", "user")


def hermes_home() -> Path:
    """The Hermes home for this process *or this request's bound profile*.

    The native HTTP grant binds the authenticated profile as a context-local home override
    (``hermes_constants.set_hermes_home_override``, driven by ``grant_home_scope``). Reading only
    ``os.environ["HERMES_HOME"]`` silently ignored that, so a request authenticated for a secondary
    profile resolved the *process's* data root instead of its own. ``get_hermes_home`` consults the
    override first and falls back to the environment, which is the behaviour every other Hermes
    subsystem already has.
    """
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def data_dir(home: Path | str | None = None) -> Path:
    """`<HERMES_HOME>/plugin-data/hermcp`, created on demand.

    Without an argument this resolves the *process* environment. Callers that hold a Settings
    object must pass ``settings.hermes_home`` instead: an instance built from an explicit env
    (tests, doctor runs, an embedded server) points at its own home, and must never fall back
    to whatever the surrounding process happens to have set — that mismatch once made a test
    delete the live key store.
    """
    base = Path(home).expanduser() if home else hermes_home()
    d = base / "plugin-data" / "hermcp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def _csv(v: str) -> list[str]:
    return [p.strip() for p in v.split(",") if p.strip()]


def env_file() -> Path:
    """The `.env` that is read as the plugin's own: `HERMCP_ENV_FILE` when set, else the one next to the package.

    The override exists so a caller can run against a different file without editing the install —
    the test suite uses it to point at an empty temp dir, because a developer machine that serves
    the Ledger (or binds a LAN address) must not change what the default-behaviour tests see.
    """
    override = os.environ.get(ENV_FILE_VAR, "").strip()
    return Path(override).expanduser() if override else PKG_DIR / ".env"


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 9230
    public_url: str = ""
    allowed_hosts: list[str] = field(default_factory=list)
    hermes_api_url: str = "http://127.0.0.1:8642"
    hermes_api_key: str = ""
    hermes_bin: str = ""
    trust_proxy: bool = False          # DEPRECATED: does not widen anything; use trusted_proxies
    trusted_proxies: list[str] = field(default_factory=list)  # peers whose forwarding headers are believed
    call_timeout: float = 60.0
    auth_fail_limit: int = 10          # failures per window per IP
    auth_fail_window: float = 60.0
    max_batch: int = 20                # JSON-RPC messages in one batch
    ops_units: list[str] = field(default_factory=list)  # systemd units besides the gateway for ops tools
    oauth_redirect_uris: list[str] = field(default_factory=list)
    oauth_dcr: bool = False
    oidc_enabled: bool = False
    oidc_identities: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    oidc_config_error: str = ""
    inbox_max_events: int = 2000       # hard cap on stored events (oldest acked go first)
    inbox_retention_days: float = 14.0  # acked events older than this are dropped
    inbox_rate_per_min: int = 60       # pushes per key per minute
    inbox_join_window_min: float = 30.0  # a consumer's first poll delivers only events this young (0 = none)
    inbox_watcher: bool = True         # run watcher: observes runs started via chat_send
    inbox_watch_interval: float = 2.0  # seconds between polls of the Hermes api_server
    inbox_watch_max_per_key: int = 50  # active watched runs per key
    session_max_runs: int = 8          # open runs per registered client session (0 = no limit)
    rate_per_min: int = 120            # tool calls per key per minute, all tools (0 = off)
    rate_read_per_min: int = 60        # read-class calls per key per minute (0 = off; never above rate_per_min)
    rate_write_per_min: int = 20       # write-class calls per key per minute (0 = off; never above rate_per_min)
    rate_admin_per_min: int = 5        # admin-class calls per key per minute (0 = off; never above rate_per_min)
    auth_session_max_age: float = 1800.0   # provider auth: drop a finished PTY session after this idle time
    auth_session_hard_cap: float = 3600.0  # provider auth: close a session after this, running or not
    auth_session_max: int = 8              # provider auth: concurrent sessions; the oldest is closed first
    inbox_run_max_events: int = 20     # watcher events per run
    inbox_watch_ttl_hours: float = 24.0  # a watch that never saw a terminal state expires silently
    mcp_events: bool = False           # explicit opt-in for signed outbound terminal run events
    inbox_approvals: bool = True       # approval hooks: mirror pending/resolved approvals into the inbox
    debug_capture: bool = False        # discovery aid: record what MCP clients send (capture.py); off by default
    debug_capture_max: int = 300       # newest records kept in capture.jsonl
    debug_capture_hours: float = 12.0  # recording stops by itself this long after start
    events_reject_diag: bool = False   # record categorical shape facts for rejected events/subscribe; off by default
    events_reject_diag_per_min: int = 30  # bounded: at most this many reject records per minute, then coalesced
    systemd_scope: str = "system"      # "system" | "user": manager of the Hermes gateway unit (gateway_restart)
    self_systemd_scope: str = "system"  # "system" | "user": manager of hermcp.service itself (hermcp_restart)
    ledger: bool = False             # serve the read-only situation page at /ledger; off by default
    ledger_auth: str = "key"         # "key" (default) | "none" (only from private/loopback addresses)
    approval_requests: bool = False  # let the owner approve refused calls on the Ledger page; off by default
    ledger_base_url: str = ""        # where session links point (desktop app); empty = from Hermes config
    ledger_kanban_url: str = ""      # opt-in: where the page's Kanban link points (e.g. the desktop app's board view)
    ledger_poll_seconds: int = 15    # page polling interval
    ledger_window_hours: int = 24    # cron ledger / failed-run window
    ledger_cache_ttl: float = 8.0    # server-side cache per payload
    ledger_cache_max: int = 64       # hard bound on cached payloads; the least recently used go first
    ledger_view_key: str = ""        # key ID (never a token) whose view the page renders; empty = read-only page principal
    ledger_list_limit: int = 10      # how many rows a growing list shows before "show more"
    ledger_cron_limit: int = 10      # per-list override for the cron runs
    ledger_sessions_limit: int = 10  # per-list override for the sessions table
    ledger_runs_limit: int = 10      # per-list override for the run lists (failed/interrupted runs)
    ledger_desktop_url: str = ""     # template with {session_id}/{profile} for the "In Desktop-App" button
    ledger_web_url: str = ""         # template with {session_id}/{profile} for the "In Web-App" button
    # -- Ledger browser SSO (#206): opt-in, off by default, on top of the MCP OIDC adapter (#120) --
    ledger_sso_enabled: bool = False  # HERMCP_LEDGER_SSO: offer browser sign-in on the Ledger page
    ledger_oidc_identities: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    ledger_oidc_identities_error: str = ""
    ledger_oidc_label: str = "Sign in with SSO"   # bounded, escaped display text only
    ledger_session_ttl: float = 28800.0  # browser session lifetime in seconds (8 h); never beyond the key

    # "Ask Claude": a template with {prompt}. `claude` is the documented default web entry point;
    # the Desktop scheme differs per install, so it is only a template and has no default.
    ledger_ask_claude_url: str = "https://claude.ai/new?q={prompt}"
    ledger_ask_claude_desktop_url: str = ""

    profiles_ignore: list[str] = field(default_factory=list)  # host-wide: profiles hermcp leaves out (not a key scope)

    # Resolved at load time from the same env this instance was built with. Never re-read from
    # the process at use time: `Settings.data` must describe *this* instance's home.
    hermes_home: str = ""

    invalid_scopes: list[str] = field(default_factory=list)   # set by load_settings(strict=False) only

    @property
    def public_origin(self) -> str:
        """Scheme+host of `public_url`, without the endpoint path.

        OAuth metadata documents live at the ORIGIN (`/.well-known/...`), never under the
        MCP endpoint path. `public_url` points at the endpoint (e.g. `https://host/mcp`),
        so every well-known URL must be built from this property, not from `public_url`.
        """
        if not self.public_url:
            return ""
        from urllib.parse import urlparse
        u = urlparse(self.public_url)
        if not u.scheme or not u.netloc:
            return ""
        return f"{u.scheme}://{u.netloc}"

    @property
    def data(self) -> Path:
        return data_dir(self.hermes_home or None)


LEDGER_AUTH_MODES = ("key", "none")
# The Ledger's growing lists show a window of rows; a value outside this range is a config mistake,
# not a preference (a limit of 1 hides rows, 1000 defeats the purpose of the window).
LEDGER_LIST_MIN = 3
LEDGER_LIST_MAX = 100
# How many payloads the server-side Ledger cache may hold. The keys embed caller-controlled values
# (query strings, ids, profiles), so the cache needs a hard bound, not just a TTL (issue #65).
LEDGER_CACHE_DEFAULT = 64
LEDGER_CACHE_LIMIT_MAX = 10000
# Provider auth sessions hold a PTY and a child process (`hermes auth add`). A hung login waits on
# stdin forever, so the age of the session — not the state of its process — has to decide when it
# goes (issue #68). Defaults: 30 min idle for a finished process, 1 h absolute, 8 at a time.
AUTH_SESSION_MAX_AGE = 1800.0
AUTH_SESSION_HARD_CAP = 3600.0
AUTH_SESSION_MAX = 8
# Per-key call budget (HearthCore/hermcp#108). The numbers are measured, not picked: our own 7-day
# audit log peaks at 12 calls per wall-clock minute and 14 per rolling 60 s on one key (read 9/11,
# write 3/3, admin 0), so 120/min overall and read 60 / write 20 / admin 5 leave every client we have
# measured ~5x to ~8x headroom. `0` turns a layer off. The class ceilings are clamped to the overall
# one (`_class_rate`), so a mistyped env var cannot make a class looser than the key limit.
RATE_PER_MIN = 120
RATE_READ_PER_MIN = 60
RATE_WRITE_PER_MIN = 20
RATE_ADMIN_PER_MIN = 5


def _ledger_limit(raw: str | None, default: int, name: str) -> int:
    """One positive int inside [LEDGER_LIST_MIN, LEDGER_LIST_MAX], else the default — and say so.

    A bad value must not take the page down: the list falls back to its default and the log names
    the setting and the value, so the operator sees it instead of wondering why the limit "ignores" them.
    """
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        log.warning("%s: %r is not a number; using the default %d", name, raw, default)
        return default
    if not LEDGER_LIST_MIN <= value <= LEDGER_LIST_MAX:
        log.warning("%s: %d is outside %d..%d; using the default %d",
                    name, value, LEDGER_LIST_MIN, LEDGER_LIST_MAX, default)
        return default
    return value


def _ledger_cache_max(raw: str | None) -> int:
    """How many payloads the Ledger cache may hold: a positive int, else the default — and say so.

    A bad value must not take the page down, and it must never mean "unbounded": the cache is what
    keeps several open tabs cheap, not a place to keep every query string a caller ever sent.
    """
    if raw is None or str(raw).strip() == "":
        return LEDGER_CACHE_DEFAULT
    try:
        value = int(str(raw).strip())
    except ValueError:
        log.warning("HERMCP_LEDGER_CACHE_MAX: %r is not a number; using the default %d",
                    raw, LEDGER_CACHE_DEFAULT)
        return LEDGER_CACHE_DEFAULT
    if not 1 <= value <= LEDGER_CACHE_LIMIT_MAX:
        log.warning("HERMCP_LEDGER_CACHE_MAX: %d is outside 1..%d; using the default %d",
                    value, LEDGER_CACHE_LIMIT_MAX, LEDGER_CACHE_DEFAULT)
        return LEDGER_CACHE_DEFAULT
    return value


def _positive(raw: str | None, default, name: str, cast=float):
    """A number >= 1 from the environment, else the default — and say so.

    A limit of 0 or a typo must not silently mean "no limit" (that is the bug this setting exists
    to fix) and must not take `serve` down either: the default stays and the log names the value.
    """
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = cast(str(raw).strip())
    except ValueError:
        log.warning("%s: %r is not a number; using the default %s", name, raw, default)
        return default
    if value < 1:
        log.warning("%s: %s is below 1; using the default %s", name, value, default)
        return default
    return value


def _rate_limit(raw: str | None, default: int, name: str) -> int:
    """A call budget per minute: `0` (layer off) or a positive int, else the default — and say so.

    A typo or a negative number must never silently mean "no limit" (that is the gap the budget
    exists to close) and must not take `serve` down either: the default stays and the log names the
    value. Unlike `_positive`, `0` is a legal value here — it is the documented way to switch a
    layer off.
    """
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        log.warning("%s: %r is not a number; using the default %d", name, raw, default)
        return default
    if value < 0:
        log.warning("%s: %d is negative; using the default %d", name, value, default)
        return default
    return value


def _class_rate(raw: str | None, default: int, name: str, overall: int) -> int:
    """A class budget per minute, never looser than the overall ceiling (#108).

    A class limit above the key limit would be a hole rather than a setting: the same call is already
    refused by the overall window. Clamping keeps the documented order (`class <= overall`) true for
    every configuration, and the log says when a value was cut.
    """
    value = _rate_limit(raw, default, name)
    if overall and value > overall:
        log.warning("%s: %d is above HERMCP_RATE_PER_MIN (%d); clamping to it", name, value, overall)
        return overall
    return value


def proxy_errors(s: "Settings") -> list[str]:
    """One readable line per trusted-proxy entry that is not an address or CIDR."""
    from .client_ip import invalid_networks
    bad = invalid_networks(s.trusted_proxies)
    if not bad:
        return []
    return [f"HERMCP_TRUSTED_PROXIES: not an address or CIDR: {', '.join(bad)}"]


def ledger_errors(s: "Settings") -> list[str]:
    """One readable line per invalid Ledger setting (empty list = fine).

    ``HERMCP_LEDGER_AUTH`` is checked whenever it is set: a typo there would otherwise fall back to
    ``key``/``none`` silently, and the whole point of validating it is that an unknown value is a
    config error rather than a quieter mode. The SSO label is the Ledger page's own display text and
    is checked only when the page exists, so a leftover value cannot stop a plain ``serve``.
    """
    auth = getattr(s, "ledger_auth", "key")
    if auth not in LEDGER_AUTH_MODES:
        return [f"HERMCP_LEDGER_AUTH must be one of {list(LEDGER_AUTH_MODES)}, got {auth!r}"]
    if not getattr(s, "ledger", False):
        return []
    return _oidc_label_errors(getattr(s, "ledger_oidc_label", "") or "")


def approvals_enabled(s: "Settings") -> bool:
    """Approval requests need the Ledger and its key login; anything else leaves them off."""
    return s.approval_requests and s.ledger and s.ledger_auth == "key"


def _is_loopback_host(host: str) -> bool:
    """Whether a bind address reaches loopback only (`127.0.0.1`, `127.0.0.2`, `::1`, `localhost`)."""
    text = (host or "").strip().strip("[]").lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def ledger_warnings(s: "Settings") -> list[str]:
    """One readable line per valid-but-exposed Ledger setting (empty list = fine).

    Not an error, so it never stops `serve`: `HERMCP_LEDGER_AUTH=none` on a LAN address is a
    documented setup, safe only while the port is reachable from a trusted network. The page has
    no key of its own in that mode, so `doctor` says the combination out loud instead of ending
    with ALL OK on a page every host on the network can read.
    """
    off = []
    if s.approval_requests and not approvals_enabled(s):
        off = ["HERMCP_APPROVAL_REQUESTS is ignored: it needs HERMCP_LEDGER=1 and HERMCP_LEDGER_AUTH=key"]
    if not s.ledger or s.ledger_auth != "none" or _is_loopback_host(s.host):
        return off
    return off + [f"HERMCP_LEDGER_AUTH=none on a non-loopback bind ({s.host}): every host that can reach "
            f"port {s.port} reads /ledger without a key; fix: HERMCP_LEDGER_AUTH=key (or bind 127.0.0.1)"]


def scope_errors(s: "Settings") -> list[str]:
    """One readable line per invalid systemd scope value (empty list = fine)."""
    out = []
    for env, val in (("HERMCP_SYSTEMD_SCOPE", s.systemd_scope), ("HERMCP_SELF_SYSTEMD_SCOPE", s.self_systemd_scope)):
        if val not in SCOPES:
            out.append(f"{env} must be 'system' or 'user', got {val!r}")
    return out


def ignored_profiles() -> set[str]:
    """Profiles named in HERMCP_PROFILES_IGNORE (env > .env). `default` can never be ignored.

    Names that do not exist on disk are harmless: the set is only ever used to subtract from what is there.
    """
    return set(load_settings(strict=False).profiles_ignore)


# The adapter's own endpoint check allows HTTPS or loopback; the mapping follows it, so an HTTP
# loopback issuer (development, the synthetic test IdP) is valid and nothing else HTTP is.
_ISSUER_SCHEMES = ("https", "http")


def _issuer_is_loopback(issuer: str) -> bool:
    from urllib.parse import urlsplit as _split
    host = (_split(issuer).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def _oidc_identities(raw: str) -> dict[tuple[str, str], str]:
    """Parse explicit issuer/subject/key-ID bindings; reject ambiguity and invalid entries."""
    from urllib.parse import urlsplit

    if not raw.strip():
        return {}
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise ValueError("OIDC identity mappings must be a JSON list")
    result = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"issuer", "subject", "key_id"}:
            raise ValueError("OIDC identity mapping requires issuer, subject and key_id")
        issuer, subject, key_id = (entry[k] for k in ("issuer", "subject", "key_id"))
        if any(not isinstance(v, str) or not v.strip() for v in (issuer, subject, key_id)):
            raise ValueError("OIDC identity mapping values must be nonempty strings")
        parsed = urlsplit(issuer)
        if (parsed.scheme not in _ISSUER_SCHEMES or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or any(c.isspace() or c == "\\" for c in issuer)):
            raise ValueError("OIDC identity mapping requires an HTTPS issuer")
        if parsed.scheme == "http" and not _issuer_is_loopback(issuer):
            raise ValueError("OIDC identity mapping requires an HTTPS issuer")
        identity = (issuer, subject)
        if identity in result:
            raise ValueError("Duplicate OIDC identity mapping")
        result[identity] = key_id
    return result


def oidc_error(s: Settings) -> str:
    """An incomplete optional OIDC configuration disables OIDC, not legacy OAuth."""
    if not s.oidc_enabled:
        return ""
    if s.oidc_config_error:
        return s.oidc_config_error
    if not s.oidc_identities:
        return "HERMCP_OIDC_IDENTITIES is missing or empty"
    from urllib.parse import urlsplit
    try:
        origin = urlsplit(s.public_origin)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.password is not None
                or any(c.isspace() or c == "\\" for c in s.public_origin)):
            return "OIDC requires an explicit HTTPS HERMCP_PUBLIC_URL"
    except ValueError:
        return "OIDC requires an explicit HTTPS HERMCP_PUBLIC_URL"
    return ""


def _ledger_oidc_identities(raw: str) -> dict[tuple[str, str], str]:
    """``HERMCP_LEDGER_OIDC_IDENTITIES``: same shape as the MCP mapping, own setting.

    The Ledger mapping is deliberately separate (#206): a browser session on the situation page
    and an MCP OAuth client consent are different audiences, so one list cannot grant both.
    """
    return _oidc_identities(raw)


def _ledger_session_ttl(raw: str) -> float:
    """``HERMCP_LEDGER_SESSION_TTL`` in seconds, bounded to 60 s .. 24 h (default 8 h)."""
    try:
        value = float((raw or "").strip() or 28800)
    except ValueError:
        log.warning("HERMCP_LEDGER_SESSION_TTL: %r is not a number; using 28800", raw)
        return 28800.0
    if not 60 <= value <= 86400:
        log.warning("HERMCP_LEDGER_SESSION_TTL: %r is outside 60..86400; using 28800", raw)
        return 28800.0
    return value


def ledger_sso_error(s: Settings) -> str:
    """Why browser SSO on the Ledger page is off (``""`` = usable), never raising.

    An incomplete optional configuration disables SSO only: the configured API-key path stays
    available, exactly as before this setting existed.
    """
    if not s.ledger or not s.ledger_sso_enabled:
        return ""
    if s.ledger_auth == "none":
        return "HERMCP_LEDGER_SSO needs HERMCP_LEDGER_AUTH=key (SSO is not a replacement for auth=none)"
    if not s.oidc_enabled:
        return "OIDC is not enabled (HERMCP_OIDC_ENABLED)"
    if s.ledger_oidc_identities_error:
        return s.ledger_oidc_identities_error
    if not s.ledger_oidc_identities:
        return "HERMCP_LEDGER_OIDC_IDENTITIES is missing or empty"
    from urllib.parse import urlsplit
    try:
        origin = urlsplit(s.public_origin)
    except ValueError:
        origin = None
    if (origin is None or origin.scheme != "https" or not origin.hostname
            or origin.username is not None or origin.password is not None
            or any(c.isspace() or c == "\\" for c in s.public_origin)):
        return "Ledger SSO requires an explicit HTTPS HERMCP_PUBLIC_URL"
    return ""


OIDC_LABEL_MAX = 60


def _oidc_label_errors(label: str) -> list[str]:
    """The configured display label is display text only: bounded, no controls, no markup."""
    if not isinstance(label, str) or not label.strip():
        return ["HERMCP_OIDC_LABEL must be a nonempty label"]
    if len(label) > OIDC_LABEL_MAX:
        return [f"HERMCP_OIDC_LABEL is longer than {OIDC_LABEL_MAX} characters"]
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in label):
        return ["HERMCP_OIDC_LABEL contains control characters"]
    if any(c in "<>&\"'`" for c in label):
        return ["HERMCP_OIDC_LABEL must not contain markup characters"]
    return []


DEFAULT_REDIRECTS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",   # ChatGPT / Codex connector
]


def load_settings(env: dict[str, str] | None = None, strict: bool = True) -> Settings:
    """strict=False (doctor, hooks inside the gateway) never raises for a bad scope: it falls back to `system`
    and `scope_errors(settings)` tells what was wrong."""
    merged = _read_dotenv(env_file())
    # Precedence as documented: process env beats the .env file, an explicit dict beats both
    # (that is how tests and embedded callers pin an instance). Dropping the process env whenever
    # a dict was passed made `load_settings({"X": ...})` silently fall back to the live
    # ~/.hermes — the same class of mistake that once deleted the running key store.
    merged.update(os.environ)
    merged.update(env or {})
    # Deprecated: the page was called "Lagebild" for one day. Old names still work
    # where the new one is unset; the new name always wins.
    for old_name, new_name in (("HERMCP_LAGEBILD", "HERMCP_LEDGER"),
                               ("HERMCP_LAGEBILD_AUTH", "HERMCP_LEDGER_AUTH"),
                               ("HERMCP_LAGEBILD_BASE_URL", "HERMCP_LEDGER_BASE_URL"),
                               ("HERMCP_LAGEBILD_POLL_SECONDS", "HERMCP_LEDGER_POLL_SECONDS"),
                               ("HERMCP_LAGEBILD_WINDOW_HOURS", "HERMCP_LEDGER_WINDOW_HOURS"),
                               ("HERMCP_LAGEBILD_CACHE_TTL", "HERMCP_LEDGER_CACHE_TTL")):
        if old_name in merged and new_name not in merged:
            merged[new_name] = merged[old_name]
    g = merged.get
    default_limit = _ledger_limit(g("HERMCP_LEDGER_LIST_LIMIT"), 10, "HERMCP_LEDGER_LIST_LIMIT")
    rate_per_min = _rate_limit(g("HERMCP_RATE_PER_MIN"), RATE_PER_MIN, "HERMCP_RATE_PER_MIN")
    s = Settings(
        host=g("HERMCP_HOST", "127.0.0.1"),
        port=int(g("HERMCP_PORT", "9230")),
        public_url=g("HERMCP_PUBLIC_URL", "").rstrip("/"),
        hermes_api_url=g("HERMES_API_URL", "http://127.0.0.1:8642").rstrip("/"),
        hermes_api_key=g("HERMES_API_KEY", ""),
        hermes_bin=g("HERMCP_HERMES_BIN", ""),
        trust_proxy=g("HERMCP_TRUST_PROXY", "").lower() in ("1", "true", "yes"),
        trusted_proxies=_csv(g("HERMCP_TRUSTED_PROXIES", "")),
        call_timeout=float(g("HERMCP_CALL_TIMEOUT", "60")),
        max_batch=_positive(g("HERMCP_MAX_BATCH"), 20, "HERMCP_MAX_BATCH", int),
        ops_units=_csv(g("HERMCP_OPS_UNITS", "")),
        oauth_dcr=g("HERMCP_OAUTH_DCR", "").lower() in ("1", "true", "yes"),
        oidc_enabled=g("HERMCP_OIDC_ENABLED", "").lower() in ("1", "true", "yes", "on"),
        inbox_max_events=int(g("HERMCP_INBOX_MAX_EVENTS", "2000")),
        inbox_retention_days=float(g("HERMCP_INBOX_RETENTION_DAYS", "14")),
        inbox_rate_per_min=int(g("HERMCP_INBOX_RATE_PER_MIN", "60")),
        inbox_join_window_min=max(0.0, float(g("HERMCP_INBOX_JOIN_WINDOW_MIN", "30"))),
        inbox_watcher=g("HERMCP_INBOX_WATCHER", "1").lower() not in ("0", "false", "no", "off"),
        inbox_watch_interval=max(0.5, float(g("HERMCP_INBOX_WATCH_INTERVAL", "2"))),
        inbox_watch_max_per_key=int(g("HERMCP_INBOX_WATCH_MAX_PER_KEY", "50")),
        session_max_runs=int(g("HERMCP_SESSION_MAX_RUNS", "8")),
        rate_per_min=rate_per_min,
        rate_read_per_min=_class_rate(g("HERMCP_RATE_READ_PER_MIN"), RATE_READ_PER_MIN,
                                      "HERMCP_RATE_READ_PER_MIN", rate_per_min),
        rate_write_per_min=_class_rate(g("HERMCP_RATE_WRITE_PER_MIN"), RATE_WRITE_PER_MIN,
                                       "HERMCP_RATE_WRITE_PER_MIN", rate_per_min),
        rate_admin_per_min=_class_rate(g("HERMCP_RATE_ADMIN_PER_MIN"), RATE_ADMIN_PER_MIN,
                                       "HERMCP_RATE_ADMIN_PER_MIN", rate_per_min),
        auth_session_max_age=_positive(g("HERMCP_AUTH_SESSION_MAX_AGE"), AUTH_SESSION_MAX_AGE,
                                       "HERMCP_AUTH_SESSION_MAX_AGE"),
        auth_session_hard_cap=_positive(g("HERMCP_AUTH_SESSION_HARD_CAP"), AUTH_SESSION_HARD_CAP,
                                        "HERMCP_AUTH_SESSION_HARD_CAP"),
        auth_session_max=_positive(g("HERMCP_AUTH_SESSION_MAX"), AUTH_SESSION_MAX,
                                   "HERMCP_AUTH_SESSION_MAX", int),
        inbox_run_max_events=int(g("HERMCP_INBOX_RUN_MAX_EVENTS", "20")),
        inbox_watch_ttl_hours=float(g("HERMCP_INBOX_WATCH_TTL_HOURS", "24")),
        mcp_events=g("HERMCP_MCP_EVENTS", "0").strip().lower() in ("1", "true", "yes", "on"),
        inbox_approvals=g("HERMCP_INBOX_APPROVALS", "1").lower() not in ("0", "false", "no", "off"),
        debug_capture=g("HERMCP_DEBUG_CAPTURE", "").lower() in ("1", "true", "yes", "on"),
        debug_capture_max=int(g("HERMCP_DEBUG_CAPTURE_MAX", "300")),
        debug_capture_hours=float(g("HERMCP_DEBUG_CAPTURE_HOURS", "12")),
        events_reject_diag=g("HERMCP_EVENTS_REJECT_DIAG", "").lower() in ("1", "true", "yes", "on"),
        events_reject_diag_per_min=max(1, int(g("HERMCP_EVENTS_REJECT_DIAG_PER_MIN", "30"))),
        systemd_scope=g("HERMCP_SYSTEMD_SCOPE", "system").strip().lower() or "system",
        self_systemd_scope=g("HERMCP_SELF_SYSTEMD_SCOPE", "system").strip().lower() or "system",
        ledger=g("HERMCP_LEDGER", "").lower() in ("1", "true", "yes", "on"),
        ledger_auth=(g("HERMCP_LEDGER_AUTH", "key").strip().lower() or "key"),
        approval_requests=g("HERMCP_APPROVAL_REQUESTS", "").lower() in ("1", "true", "yes", "on"),
        ledger_base_url=g("HERMCP_LEDGER_BASE_URL", "").rstrip("/"),
        ledger_kanban_url=g("HERMCP_LEDGER_KANBAN_URL", "").strip(),
        ledger_poll_seconds=max(5, int(g("HERMCP_LEDGER_POLL_SECONDS", "15"))),
        ledger_window_hours=max(1, int(g("HERMCP_LEDGER_WINDOW_HOURS", "24"))),
        ledger_cache_ttl=max(0.0, float(g("HERMCP_LEDGER_CACHE_TTL", "8"))),
        ledger_cache_max=_ledger_cache_max(g("HERMCP_LEDGER_CACHE_MAX")),
        ledger_view_key=g("HERMCP_LEDGER_VIEW_KEY", "").strip(),
        ledger_sso_enabled=g("HERMCP_LEDGER_SSO", "").lower() in ("1", "true", "yes", "on"),
        ledger_oidc_label=(g("HERMCP_OIDC_LABEL", "").strip() or "Sign in with SSO"),
        ledger_session_ttl=_ledger_session_ttl(g("HERMCP_LEDGER_SESSION_TTL")),
        ledger_list_limit=default_limit,
        ledger_cron_limit=_ledger_limit(g("HERMCP_LEDGER_CRON_LIMIT"), default_limit,
                                        "HERMCP_LEDGER_CRON_LIMIT"),
        ledger_sessions_limit=_ledger_limit(g("HERMCP_LEDGER_SESSIONS_LIMIT"), default_limit,
                                            "HERMCP_LEDGER_SESSIONS_LIMIT"),
        ledger_desktop_url=g("HERMCP_LEDGER_DESKTOP_URL", "").strip(),
        ledger_web_url=g("HERMCP_LEDGER_WEB_URL", "").strip(),
        ledger_ask_claude_url=g("HERMCP_LEDGER_ASK_CLAUDE_URL", "https://claude.ai/new?q={prompt}").strip(),
        ledger_ask_claude_desktop_url=g("HERMCP_LEDGER_ASK_CLAUDE_DESKTOP_URL", "").strip(),
        ledger_runs_limit=_ledger_limit(g("HERMCP_LEDGER_RUNS_LIMIT"), default_limit,
                                        "HERMCP_LEDGER_RUNS_LIMIT"),
        profiles_ignore=[n for n in _csv(g("HERMCP_PROFILES_IGNORE", "")) if n != "default"],
        hermes_home=str(Path(g("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()),
    )
    if s.oidc_enabled:
        try:
            s.oidc_identities = _oidc_identities(g("HERMCP_OIDC_IDENTITIES", ""))
        except (ValueError, TypeError):
            # Do not log raw configuration, which may contain personal identity information.
            s.oidc_config_error = "Invalid HERMCP_OIDC_IDENTITIES"
        try:
            s.ledger_oidc_identities = _ledger_oidc_identities(g("HERMCP_LEDGER_OIDC_IDENTITIES", ""))
        except (ValueError, TypeError):
            # Same reason as above: the raw value may carry personal identity information.
            s.ledger_oidc_identities_error = "Invalid HERMCP_LEDGER_OIDC_IDENTITIES"
    bad = scope_errors(s) + ledger_errors(s) + proxy_errors(s)
    if bad:
        if strict:
            raise ConfigError("; ".join(bad))
        s.invalid_scopes = bad
        for attr in ("systemd_scope", "self_systemd_scope"):
            if getattr(s, attr) not in SCOPES:
                setattr(s, attr, "system")
        if s.ledger_auth not in LEDGER_AUTH_MODES:
            s.ledger_auth = "key"
    hosts = _csv(g("HERMCP_ALLOWED_HOSTS", ""))
    if not hosts:
        hosts = ["127.0.0.1", "localhost", "[::1]"]
        if s.public_url:
            from urllib.parse import urlparse
            h = urlparse(s.public_url).netloc
            if h:
                hosts.append(h)
    s.allowed_hosts = hosts
    s.oauth_redirect_uris = _csv(g("HERMCP_OAUTH_REDIRECT_URIS", "")) or list(DEFAULT_REDIRECTS)
    return s
