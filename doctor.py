"""`hermes hermcp doctor`: installation checks. Read-only; exit 1 when a hard check fails."""
from __future__ import annotations

import importlib
import os
import socket
import sys
from pathlib import Path

from . import _yaml
from .keys import KeyStore
from .settings import (hermes_home, ledger_sso_error, ledger_warnings, load_settings, oidc_error,
                       scope_errors)

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _mode_ok(path: Path) -> bool:
    return path.stat().st_mode & 0o077 == 0


def run() -> int:
    s = load_settings(strict=False)        # a bad HERMCP_*SYSTEMD_SCOPE is reported below, never a traceback here
    problems = 0

    def row(ok: bool, label: str, detail: str = "") -> None:
        nonlocal problems
        problems += 0 if ok else 1
        print(f"[{'ok' if ok else 'FAIL'}] {label}{(': ' + detail) if detail else ''}")

    def warn(label: str, detail: str = "") -> None:
        print(f"[warn] {label}{(': ' + detail) if detail else ''}")

    row(sys.version_info >= (3, 11), "python", sys.version.split()[0])
    # -- systemd scopes (gateway_restart / hermcp_restart): invalid values are a hard FAIL with the fix spelled out
    bad = s.invalid_scopes or scope_errors(s)
    for msg in bad:
        row(False, "systemd scope", f"{msg}; fix: set it to system or user in .env / the unit environment "
                                    "(until then hermcp serve refuses to start and the ops tools assume system)")
    if not bad:
        print(f"[info] systemd scope: gateway={s.systemd_scope}, hermcp={s.self_systemd_scope}")
    pp = os.environ.get("PYTHONPATH", "")
    if pp and "site-packages" in pp:
        warn("PYTHONPATH points at a site-packages dir", f"{pp[:80]} -- it can shadow the Hermes venv (mcp import)")
    for mod in ("starlette", "uvicorn", "mcp.server.auth.provider"):
        try:
            __import__(mod)
            row(True, f"import {mod}")
        except Exception as exc:  # noqa: BLE001 - a broken native ext raises more than ImportError
            row(False, f"import {mod}", f"{type(exc).__name__}: {exc}")
    # The yaml shim is our own module, so its absolute name is whatever the host mounted us as:
    # `hermcp._yaml` for `python -m hermcp`, `hermes_plugins.hermcp._yaml` when Hermes loads the
    # plugin (hermes_cli.plugins_loader). Resolve it through __package__ like tools/__init__.py does —
    # a hard-coded `hermcp._yaml` FAILs wherever no top-level `hermcp` exists, though the shim imported
    # fine as part of this package.
    shim = f"{__package__}._yaml" if __package__ else _yaml.__name__
    try:
        importlib.import_module(shim)
        row(True, f"import {shim}")
    except Exception as exc:  # noqa: BLE001
        row(False, f"import {shim}", f"{type(exc).__name__}: {exc}")
    print(f"[info] yaml backend: {_yaml.BACKEND} (PyYAML when installed, ruamel.yaml otherwise)")
    row(hermes_home().is_dir(), "HERMES_HOME", str(hermes_home()))
    try:
        from .adapters.common import ensure_hermes_importable, hermes_bin, list_profile_names, profile_home
        ensure_hermes_importable()
        import hermes_cli.config  # noqa: F401
        row(True, "hermes_cli importable")
        row(True, "hermes binary", hermes_bin())
    except Exception as exc:  # noqa: BLE001
        row(False, "hermes internals", f"{type(exc).__name__}: {exc}")
        list_profile_names = lambda: ["default"]  # noqa: E731
        profile_home = lambda p: hermes_home()    # noqa: E731

    # -- keys / data files ---------------------------------------------------------------
    ks = KeyStore(s.data / "keys.json")
    keys = ks.list()
    row(True, "key store", f"{len(keys)} key(s) at {ks.path}")
    if not keys:
        warn("no keys yet", "python -m hermcp keys create --name admin --access admin")
    for name in ("keys.json", "audit.jsonl", "oauth-client.json", "oauth-tokens.json"):
        p = s.data / name
        if p.exists():
            row(_mode_ok(p), f"{name} permissions", oct(p.stat().st_mode & 0o777))

    # -- network / public exposure -------------------------------------------------------
    row(bool(s.public_url), "HERMCP_PUBLIC_URL", s.public_url or "unset (needed for OAuth/Claude.ai)")
    if s.public_url:
        from urllib.parse import urlparse
        host = urlparse(s.public_url).netloc
        row(host in s.allowed_hosts or "*" in s.allowed_hosts, "public host in HERMCP_ALLOWED_HOSTS", host)
        if not s.public_url.startswith("https://"):
            warn("HERMCP_PUBLIC_URL is not https", "Claude.ai needs TLS at the proxy")
    if s.host not in LOOPBACK:
        warn(f"bound to {s.host}", "expose only behind the TLS proxy; loopback (127.0.0.1) is the safe default")
    if "*" in s.allowed_hosts:
        warn("HERMCP_ALLOWED_HOSTS contains *", "disables the Host (DNS-rebinding) check")
    if s.public_url and not s.trusted_proxies:
        warn("HERMCP_TRUSTED_PROXIES is empty",
             "behind a proxy the failed-auth limiter will see only the proxy's IP")
    if s.trust_proxy:
        warn("HERMCP_TRUST_PROXY is deprecated", "it widens nothing; set HERMCP_TRUSTED_PROXIES=<proxy address>")
    # -- Ledger exposure -------------------------------------------------------------------
    # `HERMCP_LEDGER_AUTH=none` has no key: its only guard is the network rule, so a non-loopback
    # bind serves the page to every host that can reach the port. Valid config, worth saying.
    if s.ledger:
        exposure = ledger_warnings(s)
        for msg in exposure:
            warn("Ledger exposure", msg)
        if not exposure:
            print(f"[info] Ledger: /ledger served, auth={s.ledger_auth}")
        if not s.ledger_sso_enabled:
            print("[info] Ledger SSO off (opt-in: HERMCP_LEDGER_SSO)")
        elif why := ledger_sso_error(s):
            warn("Ledger SSO unusable", why)
        else:
            print("[info] Ledger SSO configured (provider compatibility checked on login)")
    try:
        with socket.create_connection((s.host if s.host != "0.0.0.0" else "127.0.0.1", s.port), timeout=1):
            print(f"[info] something is listening on {s.host}:{s.port}")
    except OSError:
        print(f"[info] nothing listening on {s.host}:{s.port}")

    # -- OAuth ---------------------------------------------------------------------------
    from . import oauth
    client = oauth.load_client(s.data)
    if client:
        row(True, "OAuth client", client["client_id"])
        if not s.public_origin:
            warn("OAuth client exists but HERMCP_PUBLIC_URL is unset", "endpoints stay disabled")
    elif s.public_url:
        warn("no OAuth client", "Claude.ai connectors need: python -m hermcp oauth init")
    else:
        print("[info] OAuth not configured (bearer keys only)")

    if s.oidc_enabled:
        error = oidc_error(s)
        if error:
            warn("OIDC disabled", error)
        elif not client:
            warn("OIDC disabled", "initialize an OAuth client first")
        else:
            print("[info] OIDC identity mappings configured (provider compatibility checked on login)")
    else:
        print("[info] OIDC login disabled (opt-in)")

    # -- approvals bridge (agent half) per profile -----------------------------------------
    try:
        cfg = _yaml.safe_load((hermes_home() / "config.yaml").read_text(encoding="utf-8")) or {}
        enabled = ((cfg.get("plugins") or {}).get("enabled")) or []
        if "hermcp" in enabled:
            row(True, "plugins.enabled contains hermcp")
        else:
            warn("hermcp not in plugins.enabled", "agent half (cross-session approvals) will not load")
    except Exception as exc:  # noqa: BLE001
        warn("could not read plugins.enabled", f"{type(exc).__name__}")
    from . import bridge
    root_home = hermes_home()
    root_sock = bridge.socket_path(root_home)
    served = bridge.served_profiles(root_home, known_profiles=list_profile_names())
    root_hit = bridge.ping(root_sock)
    if served is not None and root_hit is not None:
        # ONE multiplex gateway serves every profile and publishes exactly one socket in its launch home.
        row(True, "approvals bridge", f"shared multiplex socket ok (gateway pid {root_hit.get('pid')}, "
                                      f"serves {len(served)} profiles)")
        print("[info] approvals bridge: every profile's approvals are filtered out of that socket by the "
              "session key's profile namespace")
        for prof in list_profile_names():
            try:
                path = bridge.socket_path(profile_home(prof))
            except Exception:  # noqa: BLE001
                continue
            if path == root_sock or not (path.exists() or path.is_symlink()):
                continue
            hit = bridge.ping(path)
            if hit is not None:
                print(f"[info] approvals bridge [{prof}]: its own per-home gateway socket (pid {hit.get('pid')})")
            else:
                warn(f"approvals bridge [{prof}] stale socket file",
                     f"{path} is not served by the multiplex gateway; delete that file if it is left over "
                     f"(hermcp never deletes it)")
    else:
        for prof in list_profile_names():
            try:
                path = bridge.socket_path(profile_home(prof))
            except Exception:  # noqa: BLE001
                continue
            if not path.exists():
                print(f"[info] approvals bridge [{prof}]: not running (needs plugins.enabled + gateway restart)")
                continue
            try:
                r = bridge.call(path, {"op": "ping"}, timeout=1.0)
                row(bool(r.get("ok")), f"approvals bridge [{prof}]", f"gateway pid {r.get('pid')}")
            except OSError as exc:
                warn(f"approvals bridge [{prof}] stale socket",
                     f"{path} ({exc}); delete that file if it is left over (hermcp never deletes it)")

    # -- service / lock --------------------------------------------------------------------
    unit = Path("/etc/systemd/system/hermcp.service")
    print(f"[info] systemd unit: {'installed' if unit.exists() else 'not installed'} ({unit})")
    from .lock import InstanceLock
    hold = InstanceLock.holder(s.data)
    if hold and not hold.get("stale"):
        print(f"[info] instance lock: pid {hold.get('pid')} role={hold.get('role')}")
    else:
        print("[info] instance lock: free")

    try:
        import urllib.request
        urllib.request.urlopen(s.hermes_api_url + "/health", timeout=2)
        row(True, "Hermes api_server", s.hermes_api_url)
        api_up = True
    except Exception as exc:  # noqa: BLE001
        api_up = False
        warn(f"Hermes api_server {s.hermes_api_url} not reachable ({type(exc).__name__})", "chat tools need it")

    # -- per-profile api_server keys -------------------------------------------------------
    # The api_server checks /p/<profile>/... against the profile's OWN API_SERVER_KEY, so a key
    # that is missing or shared across profiles shows up as HTTP 401 in the chat tools.
    from . import profile_keys as pkeys
    for st in pkeys.statuses(s, profiles=pkeys.known_profiles(), do_probe=api_up, timeout=2.0):
        label = f"api_server key [{st.profile}]"
        if not st.present:
            warn(f"{label} missing", f"no {pkeys.ENV_VAR} in {st.path}; "
                                     "fix: python -m hermcp profile-keys setup (or --dry-run to preview)")
        elif st.shared_with:
            warn(f"{label} shared with {', '.join(st.shared_with)}",
                 "every profile needs its own key; fix: python -m hermcp profile-keys setup")
        elif st.probed and st.probe_code is not None and st.probe_code != 200:
            row(False, label, f"rejected by the api_server (HTTP {st.probe_code}, fingerprint "
                              f"{st.fingerprint}); fix: python -m hermcp profile-keys setup")
        elif st.probed:
            row(True, label, f"{st.source} fingerprint {st.fingerprint}")
        else:
            print(f"[info] {label}: {st.source} fingerprint {st.fingerprint} (api_server not probed)")
    print(f"doctor: {'ALL OK' if not problems else str(problems) + ' problem(s)'}")
    return 1 if problems else 0
