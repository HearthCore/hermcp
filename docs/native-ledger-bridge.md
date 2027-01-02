# Native Ledger preview in Hermes WebApp

The [Ledger preview tab](ledger.md#native-hermes-webapp-preview-bounded) checks the standalone Ledger connection. The native route verifies the caller and primary profile first. The local Unix socket then verifies the connecting process and returns limited status information. Neither step starts a standalone browser session.

## How the two reads work

1. The dashboard requests `GET /api/plugins/hermcp/ledger`. A missing identity returns 401, a secondary profile returns 403 and a failed bridge read returns 503.
2. When the Ledger is published, the dashboard requests `GET /api/plugins/hermcp/ledger/projections`. The route checks access again and returns only `window_hours` and `sessions_bound`.

## What #228 got right, and the one thing it did not use

#228 measured the deployment correctly and its refusals are sound. Its conclusion — "not feasible,
needs a gateway change" — holds for every transport built on *forwarding a claim*:

| Attempt | Why it fails | Still true? |
|---|---|---|
| Forward `X-Hermes-Gateway-Ticket` | `TicketStore.redeem` does `del self._entries[key]`: single-use, spent before the plugin runs | yes |
| Read the gateway's `TicketStore` | in-process dict, 30 s TTL, no shared secret | yes |
| Serialise `request.state.native_http_principal` | a dict the middleware put in memory; any local process can post the same body | yes |
| Rely on loopback | every local process satisfies it; a weakening, not a check | yes |
| Add a shared secret / new key | a new credential, and hermcp minting sessions for unverifiable callers widens rights | yes |

What it did not exercise for the *transport* is a host-local Unix socket, where the kernel attests
the connecting process. `bridge.py` already runs that arrangement for approvals; `ledger_bridge.py`
reuses it for Ledger reads and adds no write path to copy.

## What the peer credential is not

`SO_PEERCRED` proves the **gateway's uid** opened the socket. Every local process the gateway
proxies for inherits that. It says nothing about which person is on the browser, so it decides the
transport and never the caller. Identity is decided in the route, from the request principal.

## Identity: what counts and what does not

`web_server._require_token` returns early for **both** `has_plugin_activation_token(request)` and
`request.state.native_http_principal` / `hosted_http_authenticated`. That early return only means
the guard passed. So:

| Signal | Identity? | Why |
|---|---|---|
| `native_http_principal` (a dict with `subject`) | **yes** | the same-user native grant, with its own subject |
| `request.state.session` (with `user_id`) | **yes** | a verified dashboard session |
| loopback + valid session token, app not gated | **yes** | the host owner; mirrors `_require_token`'s own last branch |
| `has_plugin_activation_token` | **no** | admittance, not a person |
| `hosted_http_authenticated` | **no** | under hosted isolation this is a bare `bool` over private IPC (`plugin_host_http_auth.with_hosted_admission`); no principal travels |

The order and the sources are the ones `web_server_sessions._session_mutation_context` already
uses, not a new rule. A request admitted only by the last two is refused with `401`.

## Implementation

| Piece | Role |
|---|---|
| `ledger_bridge.py` | `0600` AF_UNIX socket in hermcp's data dir; `SO_PEERCRED` uid check before any byte is read; two read ops (`status`, `projections`); bounded request **and response** size, per-connection timeout, bounded concurrent handlers; a live socket is never unlinked; no global umask |
| `server.py` lifespan | `publish(settings, registry)` then `start(...)` — the projections are the process's real objects, so there is no separate module that can be missing |
| `dashboard/plugin_api.py` | the route: principal first, bridge second; `401` without a typed principal, `503` when the bridge cannot answer; the blocking socket call is offloaded off the event loop |
| `dashboard/manifest.json` | Registers the `hermcp` plugin, the `/hermcp-ledger` tab, the JavaScript entry point and the API module. |
| `dashboard/ledger-preview.js` | Uses the host SDK's authenticated fetch on open and manual refresh. |

## Modes

| Mode | Route behaviour |
|---|---|
| In-process, Ledger present | principal, then the bridge answers |
| `plugins.isolation: host` | the route runs in the plugin host; a bare `authenticated` bool is **not** a principal → `401` |
| Standalone Ledger with its own SSO | unchanged; `ledger_sso.py` untouched |

No isolation setting is disabled and no principal is synthesised: an absent typed principal is a
refusal, not a default.

## Tests: mounted-Hermes integration, not hand-built routers

`tests/test_ledger_dashboard_route.py` runs Hermes's own `_discover_dashboard_plugins` and
`_mount_one_plugin_api` over the deployed layout and drives the resulting app. It therefore
exercises the real import path (`spec_from_file_location`, so no parent package), the real
`plugins.enabled` gate, and real request state:

| Case | Test |
|---|---|
| manifest name is the plugin directory name | `test_the_manifest_name_is_the_plugin_directory_name` |
| the api imports with no parent package | `test_the_api_imports_without_a_parent_package` |
| no principal → 401 | `test_no_principal_is_refused`, `test_projections_refuse_without_a_principal` |
| activation token alone → 401 | `test_an_activation_token_alone_is_refused` |
| hosted bare bool alone → 401 | `test_a_hosted_authenticated_bool_alone_is_refused` |
| native grant → asked the bridge | `test_a_native_grant_admits_and_the_route_asks_the_bridge` |
| verified session → asked the bridge | `test_a_verified_session_admits` |
| no identity fields in the answer | `test_the_route_never_returns_identity_fields` |
| no invented manifest keys | `test_the_manifest_declares_no_invented_keys` |

`tests/test_ledger_bridge.py` covers the socket contract itself: write ops refused by name, extra
fields refused, a foreign peer uid gets nothing, malformed and oversized input dropped, owner-only
mode, and no write entry point at all.

## Verification limits

The [0.2.9 integration](release-notes-0.2.9.md) was exercised in a native WebApp, including refusal of anonymous requests. The mounted route tests cover tab discovery and reads from the published bridge. [JavaScript tests](../tests/test_ledger_js.mjs) cover the preview states. This evidence does not establish Desktop transport compatibility or a production rollout. No login ticket or standalone session passes through the preview.
