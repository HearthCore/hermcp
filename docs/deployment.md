# H.E.R.MCP deployment

Target: expose `hermcp` (own process, Streamable HTTP at `/mcp`, dev port `9230`)
running on a host reachable at e.g. `10.0.0.10` (a Proxmox LXC in the reference setup) publicly at
`https://mcp.example.com/mcp`, reachable by Claude.ai / Claude Desktop /
Codex / Cursor. Reverse proxy: Pangolin (fosrl/pangolin).

Verified against the Pangolin source (`fosrl/pangolin`, main branch) in October 2026. File paths
below refer to a shallow clone of that repository.

---

## 1. Pangolin findings — what is / isn't possible for path routing

**Pangolin's reverse proxy is Traefik.** Pangolin does not proxy itself for
HTTP; it generates a Traefik config (`server/lib/traefik/getTraefikConfig.ts`)
and Traefik does the actual routing. A Traefik *plugin* middleware named
`badger` (`server/lib/traefik/TraefikConfigManager.ts:616`) handles per-resource
auth.

### Path routing IS possible (per-target, on one domain)

Path matching is configured on the **target**, not the resource
(`getTraefikConfig.ts` reads `path` / `pathMatchType` / `rewritePath` /
`rewritePathType` / `priority` from the `targets` table). Each target on a
resource can carry a path scope.

- `server/lib/traefik/rule.ts:appendPathMatch()` appends
  `Path()` (exact) / `PathPrefix()` (prefix) / `PathRegexp()` (regex) to the
  Traefik rule, using Traefik v3 semantics.
- `rule.ts:computeRoutePriority()` gives path-scoped routers higher priority
  than the catch-all: base `100` + `10` for "has a path" + `3` for `prefix` =
  `113`, vs a catch-all `/` which is forced down to `1`. A `/mcp` prefix route
  therefore cleanly beats the existing `mcp.example.com` `/` catch-all that
  points at the dashboard.
- Consequence: **yes**, `/mcp` on the existing domain can route to a *different*
  upstream port (9230) than the rest of the domain (dashboard on 9119). You add
  a *second target* to the existing resource — you do **not** create a second
  resource/domain.

Evidence: `rule.ts:17-37` (path clause), `rule.ts:83-107` (priority),
`getTraefikConfig.ts:483-518` (router rule + priority assembly).

### Host header: preserved by default

- Traefik's default `passHostHeader` is `true`. For ordinary HTTP resources the
  generated config emits **no** `passHostHeader` key at all
  (`getTraefikConfig.ts:545-555`), so the Traefik default applies and the
  original client `Host` header is forwarded to the upstream unchanged.
- The upstream `servers[].url` is `http://<ip>:<port>` (or the tunnel subnet for
  `newt` sites) — the `url` field only sets the backend address, it does **not**
  rewrite `Host` (`loadBalancer.ts:46-64`).
- Pangolin has an explicit **"Set Host Header"** override
  (`resources.setHostHeader`, surfaced in
  `getTraefikConfig.ts:101` and applied in
  `headersMiddleware.ts:49-51`). If left empty, Host is **not** touched.
- Therefore the H.E.R.MCP server receives `Host: mcp.example.com` (the public
  hostname), and `HERMCP_ALLOWED_HOSTS` must contain `mcp.example.com`.

X-Forwarded headers: Traefik adds `X-Forwarded-For`, `X-Forwarded-Host`,
`X-Forwarded-Proto` (and `X-Forwarded-Port`/`-Server`). It does **not** set
`X-Real-IP` (that's an nginx convention) — use `X-Forwarded-For`.

## Trusted proxies — the only place forwarding headers are believed

`HERMCP_TRUSTED_PROXIES` is a comma-separated list of the proxies whose forwarding
headers H.E.R.MCP trusts (`hermcp/client_ip.py`). **Empty by default: then every
forwarding header is ignored**, whatever a caller writes about itself.

```ini
# Exactly the addresses of your proxies — not a whole subnet.
# One entry per proxy instance/IP; a bare address means /32 (or /128 for IPv6).
HERMCP_TRUSTED_PROXIES=10.1.0.9            # e.g. the Traefik/Pangolin instance in front of hermcp
# HERMCP_TRUSTED_PROXIES=10.1.0.9,10.1.0.10
# HERMCP_TRUSTED_PROXIES=fd00::9
```

Rules, in code and not by convention:

* The peer is **not** in the list → `X-Forwarded-For`, `Forwarded`, `X-Real-IP`,
  `X-Forwarded-Proto` and `X-Forwarded-Host` are dropped. The client address is the TCP
  peer; the scheme is the request's; links use the `Host` header. A spoofed
  `X-Forwarded-For: 127.0.0.1` from the internet changes nothing.
* The peer **is** in the list → `X-Forwarded-For` is read **right to left** and the first
  address that is not itself a trusted proxy is the client. A client can prepend any
  address it likes; the entries the trusted proxies appended are the ones that count.
  RFC 7239 `Forwarded` is used when `X-Forwarded-For` is absent; `X-Forwarded-Proto` and
  `X-Forwarded-Host` shape the cookie's `Secure` flag and the base URL of generated links.
* Unparsable entries (`unknown`, `_hidden`, junk) are skipped, never turned into an address.
  A chain of only trusted proxies falls back to its leftmost address.
* The same resolution keys the failed-auth limiter and the OAuth request limits. The limiter only
  answers failed attempts with `429`: a request with a valid key is served even while its address is
  throttled. It covers `/mcp`, `/inbox` and the OAuth consent form
  (`POST /authorize/consent`); the leftmost `X-Forwarded-For` entry is never used on its own.

`HERMCP_TRUST_PROXY` (the old boolean) is **deprecated**: it no longer widens anything.
Rate limiting and the failed-auth limiter use the resolved client address, so per-IP
limits stay per real client behind the proxy.

`hermes hermcp doctor` checks the list, not the old flag: with `HERMCP_PUBLIC_URL` set and
`HERMCP_TRUSTED_PROXIES` empty it warns that every client resolves to the proxy's address (one
failed-auth bucket, one Ledger client), and a `HERMCP_TRUST_PROXY` that is still set is reported as
deprecated rather than counted as configuration.

**List exact addresses, not networks.** A `/24` trusts every container that ever lands in
that subnet; if Pangolin/Traefik runs in Docker, pin the entry to the address the proxy
actually uses toward H.E.R.MCP (or its fixed container IP), and update the list when it
moves. A wrong list is either useless (no entry matches → headers ignored) or too open
(a whole network can spoof).

### What this means for the Ledger page

With `HERMCP_LEDGER_AUTH=none` the Ledger has no key, so its guard is the network rule:
loopback/private clients, plus **anything arriving through a trusted proxy** — the proxy
owns authentication for that route (Pangolin SSO in front of `/ledger`). Direct requests
from public addresses stay refused.

That is a deliberate trade, and the responsibility sits with the edge configuration: if
Pangolin's auth is switched off for the `/ledger` route, the page is public, because
H.E.R.MCP then sees a trusted proxy and serves. H.E.R.MCP cannot tell an authenticated from an
unauthenticated proxy request. Keep the proxy list tight, keep the route authenticated,
and treat "auth off for a route" as publishing that route.

### Authorization header survives — with one condition

Pangolin's own auth never uses `Authorization: Bearer`:

- Resource access tokens use custom headers `P-Access-Token-Id` +
  `P-Access-Token`, or the query param `p_token` (defaults in
  `readConfigFile.ts:101-109`).
- User sessions use the cookie `p_session_token` (default,
  `readConfigFile.ts:97-100`).
- Resource *passwords* use HTTP Basic auth — `badger/verifySession.ts` checks
  `Authorization` only for `Basic` (`verifySession.ts:1878-1886`, "Authorization
  header is not Basic Auth").

So a `Bearer hmcp_…` header sent by an MCP client is **not** consumed by Pangolin
and is forwarded verbatim to H.E.R.MCP.

**The one condition:** the resource must be **public** (no Pangolin SSO /
password / access-token enabled). If you turn on Pangolin's own auth on the
resource, the `badger` middleware intercepts the request (401 / redirect to
login) *before* it reaches H.E.R.MCP and the MCP Bearer auth breaks. The design is:
Pangolin does TLS + routing only; H.E.R.MCP does its own Bearer/OAuth auth.

---

## 2. Exact route configuration (Pangolin UI)

All under the **existing** `mcp.example.com` resource (HTTP mode). Leave
everything else untouched.

### New target (route `/mcp` → H.E.R.MCP)

| Field | Value | Notes |
|---|---|---|
| Site | `hermes` (the tunneled site) | the `pangolin up` client runs on hermes |
| Method | `http` | plain HTTP to the loopback port |
| Host | `127.0.0.1` | address *on the hermes host* |
| Port | `9230` | H.E.R.MCP dev/upstream port |
| Match Path | `/mcp` | |
| Match Path Type | `prefix` | matches `/mcp` and `/mcp/…` |
| Rewrite Path | *(empty)* | do NOT strip — H.E.R.MCP serves at `/mcp` itself |
| Priority | `100` (default) | auto-raised to 113 for path match; beats the `/` catch-all (1) |
| Health check | optional — path `/health` | loopback-only is also fine (see §4) |

The existing dashboard target (`/` catch-all → `127.0.0.1:9119`) stays as-is.

### Resource-level settings to verify

| Field | Value | Why |
|---|---|---|
| Set Host Header | *(empty)* | preserve original `Host: mcp.example.com` |
| Request Headers / Response Headers | *(empty)* | no custom header needed |
| SSO / Password / Basic auth | **OFF** | must be public, else badger intercepts the Bearer token |
| SSL / TLS | **ON** (Let's Encrypt) | already enabled for the domain |

Routing result: `POST https://mcp.example.com/mcp` reaches H.E.R.MCP at
`POST /mcp` with the original Host header. The `GET /health` endpoint of H.E.R.MCP
is *not* reachable via `https://mcp.example.com/health` (that path falls to
the dashboard target) — health checks are done on the host directly (see §4).

---

## 3. Required env values for H.E.R.MCP

Set these in `~/.hermes/plugins/hermcp/.env` (read by both `settings.py`
and the systemd `EnvironmentFile`).

```
# Public URL clients connect to (also drives OAuth resource metadata).
HERMCP_PUBLIC_URL=https://mcp.example.com/mcp

# Host header values the server accepts. Traefik forwards the ORIGINAL Host,
# so this must be the public hostname (not 127.0.0.1). Keep the loopback
# entries for the local curl health check and direct on-host use.
HERMCP_ALLOWED_HOSTS=mcp.example.com,127.0.0.1,localhost

# Bind loopback only — Pangolin is the only entry path from outside.
HERMCP_HOST=127.0.0.1
HERMCP_PORT=9230

# The proxy whose forwarding headers are believed (exact address, no subnet).
HERMCP_TRUSTED_PROXIES=10.1.0.9

# Upstream Hermes control API (same host, loopback) + its key.
HERMES_API_URL=http://127.0.0.1:8642
HERMES_API_KEY=<api key>
```

### Why `HERMCP_ALLOWED_HOSTS=mcp.example.com` (Host header reasoning)

H.E.R.MCP validates the `Host` header for DNS-rebinding protection
(`server.py:host_ok`, lines 83-88). Because Traefik's default is
`passHostHeader: true` and Pangolin's `setHostHeader` is left empty, the Host
header that reaches H.E.R.MCP is the **public** name `mcp.example.com` — not
the upstream `127.0.0.1:9230`. If the allowlist only contained the loopback
default, every public request would be rejected with 403 "host not allowed".

Note: `settings.py` auto-appends the `HERMCP_PUBLIC_URL` hostname to the
allowlist (lines 85-93), so setting only `HERMCP_PUBLIC_URL` would *also* work —
but `HERMCP_ALLOWED_HOSTS` is set explicitly here so the intent is unambiguous
and the loopback entries stay for on-host health checks.

---

## 4. systemd unit (full text)

Written to `deploy/hermcp.service.template`. Full text:

```ini
[Unit]
Description=hermcp - Hermes Remote MCP server (Streamable HTTP at /mcp)
After=network-online.target
Wants=network-online.target
After=hermes-gateway.service
Wants=hermes-gateway.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=%h/.hermes/plugins
Environment="PYTHONPATH=%h/.hermes/plugins"
ExecStart=/usr/local/lib/hermes-agent/venv/bin/python -m hermcp serve
EnvironmentFile=-%h/.hermes/plugins/hermcp/.env
Environment="HOME=%h"
Environment="HERMES_HOME=%h/.hermes"
Environment="PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

NoNewPrivileges=yes
ProtectSystem=full
ReadWritePaths=%h/.hermes/plugin-data/hermcp
PrivateTmp=yes

ExecStartPost=/bin/sh -c 'for i in $(seq 1 30); do curl -fsS --max-time 2 http://127.0.0.1:9230/health >/dev/null 2>&1 && exit 0; sleep 1; done; echo "hermcp did not become healthy on :9230" >&2; exit 1'

[Install]
WantedBy=multi-user.target
```

### Why each hardening choice is safe

- **`WorkingDirectory=~/.hermes/plugins` + `PYTHONPATH`**: `python -m
  H.E.R.MCP` must import the `H.E.R.MCP` package, which lives *inside* the plugins
  dir. `-m` puts the CWD on `sys.path[0]`; `PYTHONPATH` makes it robust even if
  the CWD assumption changes.
- **`ExecStart` uses the Hermes venv python**: the system python lacks the
  `mcp`/`uvicorn`/`starlette` deps; the venv at `/usr/local/lib/hermes-agent/venv`
  has them (per DESIGN.md). This path is read-only under the hardening below.
- **`NoNewPrivileges=yes`**: H.E.R.MCP never needs to escalate (setuid/caps), so
  forbidding it removes a whole class of privesc. No downside.
- **`ProtectSystem=full`**: makes `/usr`, `/boot`, `/etc` read-only but leaves
  the home directory writable — exactly the split needed. H.E.R.MCP *reads* `~/.hermes`
  (config, plugins, skills) and *writes* only `~/.hermes/plugin-data/hermcp`
  (`settings.py:data_dir()`, `keys.py`, `audit.py` all target that dir). `full`
  (not `strict`) avoids having to whitelist every read path under the home directory.
- **`ReadWritePaths=~/.hermes/plugin-data/hermcp`**: belt-and-suspenders so
  key/audit writes survive even if someone later flips to `ProtectSystem=strict`.
- **`PrivateTmp=yes`**: H.E.R.MCP uses neither `/tmp` nor `/var/tmp`; this only
  shrinks the surface.
- **Deliberately NOT setting `ProtectHome=read-only`**: it would make the home directory
  read-only and break the key/audit writes. Left at its default (unset).
- **`ExecStartPost` curl gate**: systemd has no Docker-style HEALTHCHECK; a
  startup health gate is the systemd idiom. It retries `GET
  http://127.0.0.1:9230/health` for up to ~30 s and fails the unit otherwise,
  which `Restart=always` then retries. For continuous monitoring, point
  Uptime-Kuma / netwatch at the same loopback `/health`.

---

## 5. Security checklist for public exposure

**What MUST NOT be exposed**
- H.E.R.MCP binds `127.0.0.1` only (`HERMCP_HOST`). Never set it to `0.0.0.0` —
  the only public entry path is Pangolin.
- Only `/mcp` and `/health` are routed; nothing else on the host is reachable
  via the domain except the existing dashboard target.
- The key store `keys.json`, audit log, and `.env` live under
  `~/.hermes/plugin-data/hermcp/` (0600) and are never served by any HTTP
  route.

**Auth must stay at H.E.R.MCP**
- Do **not** enable Pangolin SSO/password/basic-auth on this resource — it
  would consume/intercept the request before the MCP Bearer token reaches
  H.E.R.MCP. Keep the resource public; enforce per-key scopes in H.E.R.MCP itself.

**Rate limiting**
- H.E.R.MCP already rate-limits failed auth per IP (in-memory token bucket,
  `auth_fail_limit`/`auth_fail_window` in `settings.py`; the counted address is the
  resolved client, i.e. the real one behind a configured `HERMCP_TRUSTED_PROXIES`).
- Every tool call is also charged to a **per-key budget** ([#108](https://github.com/HearthCore/hermcp/issues/108)):
  a sliding 60 s window holding 120 calls/min per key overall, with class sub-ceilings of
  read 60 / write 20 / admin 5 per minute. The counting point is `registry.invoke`, so
  `tools/call`, `POST /inbox` and `hermes_call` share one budget per key; a meta tool is not
  charged for itself, and a call refused by the scope gate or by an argument check costs nothing.
  Configure with `HERMCP_RATE_PER_MIN`, `HERMCP_RATE_READ_PER_MIN`, `HERMCP_RATE_WRITE_PER_MIN` and
  `HERMCP_RATE_ADMIN_PER_MIN` (`0` switches a layer off; a class value above the overall ceiling is
  clamped to it). The numbers come from a week of measured traffic — 12 calls in the busiest
  wall-clock minute and 14 in the busiest rolling window on any one key — so the defaults sit far
  above what a normal client does; a key that reaches them is the runaway or leaked key this exists
  for.
- A JSON-RPC batch holds at most `HERMCP_MAX_BATCH` messages (default 20); a larger one is refused as a
  whole. Every call in a batch counts against the budget, including `ping`, list and discovery calls
  and meta tools, which are free when sent alone.
- With OAuth on: request bodies are capped (16 KiB for `/register`, 64 KiB for `/token`, `/revoke` and
  the consent forms), `/register` takes 10 and `/authorize` 30 requests per minute per client address,
  and at most 100 authorization requests wait for consent at a time (the oldest is dropped).
- A refused `tools/call` keeps the MCP convention: HTTP `200` with an `isError` result and
  `{"ok": false, "error": {"code": "rate_limited", "message": …, "retry_after": <s>}}` — the shape
  `inbox_push` already returns. `POST /inbox` answers `429` with a `Retry-After` header instead. The
  `retry_after` hint is capped at 5 s: three error results in a row make the Hermes MCP client pause
  the whole server for 60 s, so a long hint costs the client more than the wait it announces. A
  refused call is audited with `status = rate_limited`.
- The **Ledger page counts against the same budget** (follow-up to
  [#109](https://github.com/HearthCore/hermcp/pull/109)):
  the reads behind `/ledger/overview`, `/ledger/jobs`, `/ledger/api/*` are charged where every other
  read is charged, so one page load costs what it actually reads — about ten `read` calls — and the
  charge lands on the key that asked (`?key=`, the cookie or the `Authorization` header), not on a
  `HERMCP_LEDGER_VIEW_KEY`. A payload served from the 8 s page cache (`HERMCP_LEDGER_CACHE_TTL`) costs
  nothing, and the HTML shell costs nothing either (it reads no tool). Over the ceiling the page
  answers `429` with `{"error": "rate_limited", "message": …, "retry_after": <s>}` + `Retry-After` and
  draws one notice instead of a half-filled page; the next poll retries, and a refused read is never
  billed. A refused page is **not** written to the page cache: every request inside the window gets the
  same `429` again, never a `200` with the half-built sections of an earlier attempt — and with
  `HERMCP_LEDGER_VIEW_KEY` set that matters for more than one client, because the cache key is the
  view principal and a payload left there would be served to the next key that asks.
  `retry_after` in that notice is the honest wait until the window frees a slot (up to the full 60 s),
  not the 5 s cap that protects the MCP client's three-error breaker — a browser has no such breaker,
  and the notice names the number it draws. At the defaults (60 reads/min) a single open page polls at
  ~40 reads/min, so one tab lives inside the window and a second one alongside it does not — raise
  `HERMCP_RATE_READ_PER_MIN` or `HERMCP_LEDGER_POLL_SECONDS` if the page is meant to run on several
  screens. With `HERMCP_LEDGER_AUTH=none` there is no key: every visitor spends the page principal's
  one window (`ledger-page`), so a busy visitor can throttle another (the pre-existing page model, now
  metered) — use a key (`HERMCP_LEDGER_AUTH=key`) where that matters.
- Pangolin's Traefik can add a `ratelimit` middleware if you want a proxy-level
  cap, but that is not required for correctness.

**fail2ban-ish / brute-force measures**
- The H.E.R.MCP per-IP limiter is the first line. For host-level defense, monitor
  `journalctl -u hermcp` for repeated 401s; a fail2ban jail on the audit log is
  optional. Pangolin's badger plugin itself is a Traefik plugin, not sshd, so a
  standard fail2ban sshd jail does not apply.

**IP allowlisting option**
- If you want to restrict *who can even reach* the endpoint, the clean lever is
  the Pangolin resource access policy (or a Traefik IP allowlist middleware) —
  but **be careful**: Claude.ai's custom connectors originate from Anthropic's
  infrastructure, not from your machine. See below.

**Anthropic / Claude outbound IP ranges — do they matter?**
Yes, if you IP-allowlist. Claude's MCP client calls reach your server **from**
Anthropic's *outbound* range, so any allowlist must include it. Current values
(platform.claude.com/docs/en/api/ip-addresses, checked 2026-10-20):

- **Outbound IPv4 (MCP tool calls to external servers): `160.79.104.0/21`** —
  this is the documented outbound range, current as of the check above.
- Inbound IPv4 `160.79.104.0/23`, inbound IPv6 `2607:6bc0::/48` (these are for
  *incoming* connections to Anthropic, not relevant to H.E.R.MCP).
- Phased-out (remove from any old rules): `34.162.46.92/32`,
  `34.162.102.82/32`, `34.162.136.91/32`, `34.162.142.92/32`,
  `34.162.183.95/32`.
- Claude.ai MCP egress is **IPv4-only** (no IPv6 egress for custom connectors),
  so an IPv6-only allowlist would break it.

Note: allowing `160.79.104.0/21` means *any* Claude.ai user's connector traffic
comes from that range — IP allowlisting alone is **not** a substitute for
H.E.R.MCP's own per-key auth. Treat the IP range as a coarse network filter, not an
auth layer.

**Rotating a key without downtime**
- `hermes hermcp keys rotate <id-or-name>` issues a new secret for the *same*
  key id (`cli.py`), keeping the key's scopes/audit history intact. The old
  token is invalidated; update the client with the new token (shown once).
- To avoid a hard cutover for a live client, create a *second* key with the same
  scopes (`keys create`), switch the client to it, then revoke the old one.
  Either way there is no server restart needed — the key store is re-read per
  request (`keys.py`), so rotation is zero-downtime.

---

## 6. Open questions / risks

1. **newt-tunnel Host passthrough is inferred, not measured.** The Traefik
   config is proven to preserve Host (default `passHostHeader:true`, no
   `setHostHeader`), but the final hop is the Pangolin "newt" tunnel (hermes
   runs `pangolin up`, site type `newt`). The tunnel is HTTP passthrough and is
   expected to preserve headers, but this was not empirically confirmed on this
   host. **Verify after deploy**: `curl -H 'Host: mcp.example.com'
   http://127.0.0.1:9230/health` should return 200 (Host allowlisted), and a
   request with a bogus Host should 403. If public requests 403 with "host not
   allowed", the tunnel is rewriting Host — then add the upstream form to
   `HERMCP_ALLOWED_HOSTS` or set Pangolin's "Set Host Header" to
   `mcp.example.com` explicitly.

2. **`/health` is not publicly reachable via `/mcp`.** `GET
   https://mcp.example.com/health` hits the dashboard, not H.E.R.MCP. Remote
   monitoring must either (a) add a second `/health` prefix target → 9230, or
   (b) monitor on the host directly (loopback). Recommended: (b), using
   Uptime-Kuma on the homelab.

3. **MCP Streamable-HTTP session semantics.** H.E.R.MCP is deliberately stateless
   (no `Mcp-Session-Id` dependence). This is a known-good fit for proxies that
   drop session ids, but confirm Claude.ai custom connectors and Codex both
   tolerate a stateless server (they should — the server answers `DELETE` with
   200 and sends no SSE stream).

4. **`HERMES_API_KEY` and the 8642 API.** The exact scoping/format of the key
   the Hermes control API (127.0.0.1:8642) expects was not verified in this
   research; confirm with the Hermes api_server before deploying.

5. **Target address form.** For `newt` sites Pangolin maps the target's `port`
   to an allocated `internalPort` on the tunnel subnet
   (`target/createTarget.ts:400-423`). The UI "Address" field is
   `Host` + `Port`; `127.0.0.1` + `9230` is correct because the `pangolin` CLI
   runs on the same host as H.E.R.MCP. If the tunnel client ever moves off-host,
   the Host field must change to the LAN address of hermes.

---

## 7. Sources

Pangolin source (`fosrl/pangolin`, main):

- `server/lib/traefik/rule.ts` — path clause + router priority (`appendPathMatch`,
  `computeRoutePriority`).
- `server/lib/traefik/getTraefikConfig.ts` — router/service/middleware assembly,
  `setHostHeader`, no explicit `passHostHeader` (Traefik default = true).
- `server/lib/traefik/loadBalancer.ts` — upstream `url` construction, `newt` vs
  `local`/`wireguard` site types.
- `server/lib/traefik/headersMiddleware.ts` — `setHostHeader` override.
- `server/lib/traefik/TraefikConfigManager.ts` — `badger` plugin middleware
  definition.
- `server/lib/readConfigFile.ts` — default auth header/cookie names
  (`P-Access-Token-Id`, `P-Access-Token`, `p_token`, `p_session_token`).
- `server/routers/badger/verifySession.ts` — `Authorization` checked only for
  `Basic` auth.
- `server/routers/target/createTarget.ts` — `internalPort` allocation for
  `newt` sites.

H.E.R.MCP source (local):

- `~/.hermes/plugins/hermcp/server.py` — `host_ok`, `client_ip`,
  `authenticate` (Bearer).
- `~/.hermes/plugins/hermcp/settings.py` — env keys, defaults, allowlist
  auto-append.
- `~/.hermes/plugins/hermcp/cli.py` — `serve` entrypoint (uvicorn,
  `proxy_headers`/`forwarded_allow_ips`).
- `docs/DESIGN.md` — venv path, stateless design, routes.

Anthropic IP ranges:

- https://platform.claude.com/docs/en/api/ip-addresses (outbound
  `160.79.104.0/21`, inbound `160.79.104.0/23` + `2607:6bc0::/48`, phased-out
  `34.162.*/32` list).
- https://github.com/anthropics/claude-ai-mcp/issues/1121 — Claude.ai MCP egress
  is IPv4-only.

Pangolin docs:

- https://docs.pangolin.net — resource/target model (path, rewrite, priority,
  custom headers).

---

## Deployment

Bind loopback, terminate TLS at the proxy, and route the MCP and OAuth paths to the server.

### Pangolin (Traefik) route

On the **existing** resource of your hostname (e.g. `mcp.example.com`, HTTP mode, TLS on)
add path-scoped targets — Pangolin matches them before the `/` catch-all (priority 113 vs 1),
so the dashboard target keeps working. All targets: site = the tunnelled host, method `http`,
host `127.0.0.1`, port `9230`, **Rewrite Path empty**.

| Match path | Type | Needed for |
|---|---|---|
| `/mcp` | prefix | the MCP endpoint (all clients) |
| `/.well-known` | prefix | OAuth metadata (Claude.ai connectors only) |
| `/authorize` | prefix | OAuth authorize + paste-key page (`/authorize/consent`) |
| `/token` | prefix | OAuth token endpoint |
| `/register` | prefix | optional: answers "DCR unsupported" cleanly instead of falling to the dashboard |

Bearer-only clients (Codex, Cursor, scripts) need just `/mcp`. Resource settings: Set Host
Header **empty** (the original Host must reach H.E.R.MCP), SSO / password / basic auth **off**
(badger would consume `Authorization: Bearer` before H.E.R.MCP sees it). `GET /health` is not
routed publicly; check it on the host: `curl -fsS http://127.0.0.1:9230/health`.

| Proxy target | Value |
|---|---|
| Host / port | `127.0.0.1` / `9230` |
| Rewrite | none — the server serves these paths itself |
| Auth middleware | **off** — otherwise the proxy consumes `Authorization: Bearer` |

Two details that bite:

1. Metadata documents live at the **origin**, not under the endpoint path —
   `https://host/.well-known/oauth-protected-resource`, never `…/mcp/.well-known/…`.
2. Most proxies forward the original `Host` header, so `HERMCP_ALLOWED_HOSTS` must contain
   the **public** hostname. The host check runs *before* auth: a wrong allowlist looks like
   a 403 even with a valid key.


## Optional MCP Events delivery

The server defaults to no MCP Events capability and no callback worker. To enable the
experimental one-run terminal notification flow, set `HERMCP_MCP_EVENTS=1` in the
H.E.R.MCP configuration and keep `HERMCP_INBOX_WATCHER=1`. Restart only the H.E.R.MCP service
according to the normal deployment procedure. Rescan the plugin to discover the new
capability. Existing polling and clients continue to work when events are disabled.

An authenticated key needs inbox scope and exact ownership of the retained run watch;
profile and key generation checks are repeated before each delivery. One subscription
per run and owner is supported, with its own TTL bounded by the key's expiry; an existing
still-valid subscription can receive a watch-expired terminal signal. Use the same callback
URL to refresh/unsubscribe. Callback URLs and signing keys are stored in the private
0600 Inbox ledger; do not copy it, debug captures, or backups into public issue logs.
Only public HTTPS destinations with verified TLS, validated pinned DNS and no redirects
are accepted. The initial verification request contains a fresh challenge and unique
signed delivery ID. Delivery contains only run ID, profile, status and observation time.

Delivery is at least once: a crash after a successful HTTP POST but before the receipt
may cause a repeated event ID. The receiver must deduplicate that ID. A successful 2xx
creates a receipt, temporary failure retries with bounded delays, and revoked, expired,
or unsubscribed credentials prevent future attempts. The durable admission under the shared
key-mutation lock and SQLite lease is the ordering point: an admission that committed before
revocation may finish even if the request has not yet reached the receiver; a revoke or
unsubscribe that wins first prevents a new admission or retry. No lock spans the HTTP request.
A request already admitted cannot be withdrawn. No replay cursor or external callback response is retained. The receipt
is not an Inbox read/ack. Disable the flag and restart to stop scheduling callbacks;
retain the ledger for rollback, and revoke or unsubscribe old subscriptions before
re-enabling if their delivery is no longer desired.

For an end-to-end verification, use a separately authorized disposable benign run and
an eligible native MCP Events client: discover the catalog, subscribe to the owned
run, wait for a single verified terminal signal, then read the exact run using the
normal scoped tool. Revoke/unsubscribe and verify no later deliveries. Do not treat
synthetic transport tests as proof of this live wake test.
