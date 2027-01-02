# Changelog

Changes by release, newest first. Dates follow GitHub publication in UTC. For earlier milestones, see the [pre-0.2.0 history](docs/CHANGELOG-pre-0.2.0.md).

[Highlights since 0.2.0](docs/release-notes-0.2.9.md#changes-since-020) · [Release timeline](docs/release-notes-0.2.9.md#release-timeline) · [Troubleshoot a delegated task](docs/release-notes-0.2.9.md#when-a-delegated-task-goes-quiet) · [Upgrade guidance](docs/release-notes-0.2.9.md#upgrading-from-an-earlier-02-release)

## [Unreleased]

## [0.2.9] - 2027-01-02

[Release notes and upgrade guidance](docs/release-notes-0.2.9.md) · [Compare with 0.2.8](https://github.com/HearthCore/hermcp/compare/v0.2.8...v0.2.9)

### Added

- **Check the Ledger connection in Hermes WebApp.** Open [Ledger preview](docs/ledger.md#native-hermes-webapp-preview-bounded) to see availability, the time window and whether the session registry is connected. The optional tab uses your existing dashboard access. Session details and sign-in stay in the standalone Ledger. [#290](https://github.com/HearthCore/hermcp/pull/290) · [#291](https://github.com/HearthCore/hermcp/pull/291)

### Fixed

- **Know how to correct a rejected approval subscription.** Errors for flat requests now show which identifiers to send. Use `approval_id` alone or pair `profile` with `session_id`. Valid subscriptions and permissions are unchanged. [Examples](docs/mcp-events-slices.md#approval-subscription-examples) · [#262](https://github.com/HearthCore/hermcp/issues/262) · [#289](https://github.com/HearthCore/hermcp/pull/289)

## [0.2.8] - 2027-01-01

### Changed

- Ledger session status labels and field help clarify recency, origin and client attribution in German or English ([#257](https://github.com/HearthCore/hermcp/issues/257)).

## [0.2.7] - 2026-12-29

### Added

- **See whether events arrive** ([#267](https://github.com/HearthCore/hermcp/issues/267)): refreshing a
  subscription answers with `deliveryStatus` (last accepted delivery, last error category), `truncated` now
  signals a cut catch-up or an abandoned delivery, and `events_delivery_status` shows the key's own
  subscriptions with retry and abandon counts ([details](docs/mcp-events-slices.md#delivery-health-and-recovery-267)).
- **Clear run results** ([#270](https://github.com/HearthCore/hermcp/issues/270)): `chat_send`, `chat_run_status`,
  `chat_run_steer` and `chat_run_cancel` carry an `outcome` block that separates admission, execution and completion
  and names effect, evidence, watch state, safe retry and the next action the key may run
  ([contract](docs/result-contract.md)). Errors carry it too. `gateway.capabilities` reports the hermcp build and
  whether runs, run watch and MCP events are available for the profile.
- **Session inspection** ([#269](https://github.com/HearthCore/hermcp/issues/269)): `sessions_get` with
  `inspect=true` (by `session_id` or `named_chat`) answers in one read with the verified root and current session,
  active runs and their owner, open run-bound decisions, linked workstreams and the next read or write steps
  ([contract](docs/session-inspection.md)).
- **Filter session events by reason** ([#268](https://github.com/HearthCore/hermcp/issues/268)):
  `hermes.session.updated` takes an optional `reasons` list (`attention`, `resolved`, `settled`, `failed`,
  `cancelled`, `expired`, `lost`). Without it nothing changes
  ([details](docs/mcp-events-slices.md#filtering-by-reason-268)).
- **All open decisions in one call** ([#271](https://github.com/HearthCore/hermcp/issues/271)): `ledger` with
  `decisions=true` lists open approvals and clarifications of every profile the key may see, with the request text,
  eligible choices and the exact typed answer call ([contract](docs/decisions.md)). Read-only; the write tools and
  their scopes are unchanged. Approval and clarification answers carry the result block, a refusal says whether the
  request was already decided, stale, replaced, expired or cancelled, and `chat_run_approval` takes an optional
  `execution_generation`.
- **Workstream subscriptions hear from delegated workers** ([#273](https://github.com/HearthCore/hermcp/issues/273)):
  when a worker delegated below a workstream run or Kanban card, at any depth, fails or waits for an approval,
  `hermes.workstream.updated` reports it with `member_kind: worker`. No new subscription is needed. Success and
  deliberate stops stay silent. The `hermcp_turn_emitter` plugin now also registers a `subagent_stop` observer.

### Fixed

- **A source that fails no longer looks like an empty result**: `approvals_pending` names `unread_runs`, and the
  `ledger` digest names `approvals_unknown` profiles, instead of counting what could not be read as nothing.
- **`ledger` no longer fails with `invalid_arguments` for clients that add `_meta` to the arguments**
  ([#266](https://github.com/HearthCore/hermcp/issues/266)): its argument `_meta` used the MCP protocol's own name. It
  is now `provenance`; `_meta: true` is still accepted. An object or `null` under `_meta` is ignored on every tool.

## [0.2.6] - 2026-12-28

### Added

- **`hermes_guide` and MCP prompts** ([#239](https://github.com/HearthCore/hermcp/issues/239), [`727d908`](https://github.com/HearthCore/hermcp/commit/727d908), [#253](https://github.com/HearthCore/hermcp/pull/253), [#256](https://github.com/HearthCore/hermcp/pull/256)): ordered steps per
  workflow (delegate, kanban, watch, decide, resume, schedule, operate), filtered to what the key may run, with the
  parameters of unlisted tools when the key can use `hermes_call`. MCP prompts (`prompts/list`, `prompts/get`)
  offer the same runnable workflows as text. Guide tool calls are audited.
- **Crashing plugin hosts are reported** ([#242](https://github.com/HearthCore/hermcp/issues/242), [`bb2151e`](https://github.com/HearthCore/hermcp/commit/bb2151e), [`3b58299`](https://github.com/HearthCore/hermcp/commit/3b58299),
  [`d1a5546`](https://github.com/HearthCore/hermcp/commit/d1a5546), [#248](https://github.com/HearthCore/hermcp/pull/248), [#256](https://github.com/HearthCore/hermcp/pull/256)): when a profile's plugin host exits three times or more within 10 minutes (read from Hermes'
  `errors.log`), `gateway.plugin_hosts.crashing` names the profiles in the key's scope and `ledger.attention` counts
  them as `plugin_host_crash`. Such a loop turns an `ok` `health`, and with it the `ledger` verdict, into `degraded`;
  a `down` verdict stays `down`.
- **Workboard: health and failures** ([#244](https://github.com/HearthCore/hermcp/issues/244), [`bb2151e`](https://github.com/HearthCore/hermcp/commit/bb2151e), [#248](https://github.com/HearthCore/hermcp/pull/248), [#256](https://github.com/HearthCore/hermcp/pull/256)): a health line, failed
  cron jobs and runs, rows that open for details, and a note naming the profiles the view leaves out.

### Changed

- **The directly listed tools are chosen by use** ([#239](https://github.com/HearthCore/hermcp/issues/239), [`727d908`](https://github.com/HearthCore/hermcp/commit/727d908), [#253](https://github.com/HearthCore/hermcp/pull/253), [#256](https://github.com/HearthCore/hermcp/pull/256)): 48
  including `hermes_guide`. Newly listed: `chat_run_cancel`, `chat_run_steer`, `clarify_answer`, `clients_overview`,
  `cron_run_output`, `cron_runs`, `kanban_comment`, `kanban_log`, `kanban_show`, `kanban_unblock`,
  `session_card_set`, `session_cards_list`, `sessions_get`. No longer listed, still callable through `hermes_call`
  with the same scopes: `audit_tail`, `config_set`, `cron_create`, `gateway_restart`, `hermcp_restart`, `inbox_push`,
  `keys_list`, `memory_status`, `models_set`, `provider_auth_start`, `providers_add`, `providers_list`. No admin
  tool is listed. Refresh the client's tool discovery after upgrading; key scopes are unchanged.
- **`tools_list` answers with data and defaults to `api_server`** (was `cli`) ([`727d908`](https://github.com/HearthCore/hermcp/commit/727d908),
  [#253](https://github.com/HearthCore/hermcp/pull/253), [#256](https://github.com/HearthCore/hermcp/pull/256)): `toolsets` (name, label, enabled, source) and `mcp_servers`. Check `parse_status` before using the data. Partial output includes parsed rows and bounded native
  text in `listing`; unparsed output uses `listing`. Pass `platform: "cli"` to inspect the CLI platform.
- **Connector sign-in pages use the GDev login look** ([`3e288e9`](https://github.com/HearthCore/hermcp/commit/3e288e9), [#241](https://github.com/HearthCore/hermcp/pull/241), [#256](https://github.com/HearthCore/hermcp/pull/256)): the OAuth consent
  page with its OIDC button, the OIDC consent step and its error page were unstyled browser HTML. Forms, checks and
  permissions are unchanged; the CSP of the OIDC pages now also allows the inline stylesheet.

### Fixed

- **Reliable discovery and status** ([#259](https://github.com/HearthCore/hermcp/issues/259), [`0e6e161`](https://github.com/HearthCore/hermcp/commit/0e6e1611aa24bc6f06a2252e5afc89c6a833e2de), [#260](https://github.com/HearthCore/hermcp/pull/260)): malformed or clipped tool listings retain fallback text and only report recognized MCP tool filters. Guides and
  prompts omit steps with unavailable routes or prerequisites. Prompts reject invalid arguments. Gateway and opt-in Ledger metadata
  report partial or unknown plugin-host evidence from one read of up to 512 KiB. Workboard marks failed sources
  separately from successful empty sources, including unreadable cron and session stores or malformed cron data.
- **Paused, disabled, completed and drifted entries no longer count as failed or active** ([#243](https://github.com/HearthCore/hermcp/issues/243),
  [`bb2151e`](https://github.com/HearthCore/hermcp/commit/bb2151e), [`3b58299`](https://github.com/HearthCore/hermcp/commit/3b58299), [#248](https://github.com/HearthCore/hermcp/pull/248), [#256](https://github.com/HearthCore/hermcp/pull/256)): `ledger` `failed_cron`,
  `cron_list view=summary`, `orchestration_overview`, and Workboard use the same
  cron rule (enabled **and** a state that still schedules). `plugins_list view=summary` excludes disabled plugin errors.
  Last-run errors remain visible in history and count toward `failing_last_run_historical`.
- **`last_used` of a key stays current** ([#245](https://github.com/HearthCore/hermcp/issues/245), [`bb2151e`](https://github.com/HearthCore/hermcp/commit/bb2151e), [#248](https://github.com/HearthCore/hermcp/pull/248), [#256](https://github.com/HearthCore/hermcp/pull/256)): OAuth access
  tokens update it, and the write throttle is per key.

### Documentation

- The tool surface and status docs describe the client-visible changes since the [v0.2.5 tag](https://github.com/HearthCore/hermcp/tree/v0.2.5).

## [0.2.5] - 2026-12-28

### Changed

- **`dashboard_status` and `dashboard_restart` are deprecated and no longer listed directly** (still callable through
  `hermes_call`, [#239](https://github.com/HearthCore/hermcp/issues/239)): current Hermes serves the dashboard from the
  gateway. Restart it with `gateway_restart`.

### Fixed

- `dashboard_status` reports a dashboard that the gateway serves (`mode: gateway`) instead of `none`, and only on
  verified evidence ([#239](https://github.com/HearthCore/hermcp/issues/239)): Hermes' own strict verifier
  (`gateway.status.get_running_pid_identity_strict`, the #195 identity check) must confirm the runtime lock and PID
  file agree on one live pid with an exact start fingerprint, that pid must be the one the `webapp` block was read
  for, and the recorded fingerprint must match; and every LISTEN inode on the configured port must be attributed to
  that pid and no other, with every `/proc/<pid>/fd` readable. An open port, an unrelated listener, a stale or shared
  pid, a non-strict identity or a partly attributable one is **not** a hit: the answer is `mode:
  configured_unverified` with the reason and `detected: false`. No process command line is read for this or echoed in
  the answer. Any truthy `webapp.enabled` and any port in 1–65535 are accepted; `host` must parse as a loopback
  address or be `localhost` — a name that merely starts with `127.` is never probed.
- `tools_list` no longer starts the Hermes CLI for every call ([#239](https://github.com/HearthCore/hermcp/issues/239)):
  a listing is reused until the profile's config or plugin directories change, for at most 10 minutes
  (`refresh: true` asks again). That check is coarse — mtime/size of `config.yaml`, `.env` and the two `plugins`
  directories, not a content hash — so a change nested deeper is seen when the directory moves or at the TTL. One
  CLI run per profile and platform at a time: a concurrent caller waits for it instead of starting its own, a result
  is published only when its stamp is unchanged before *and* after the run, and a newer run supersedes an older one,
  so a slow stale answer cannot overwrite a fresh one. A caller that waits for a run already in flight revalidates
  the entry against the current stamp afterwards and runs for itself if it is not fresh, or if the wait timed out —
  a cached answer is never substituted for a failure. The cache is bounded (32 entries, LRU); the CLI never runs
  while a lock is held, so a slow profile cannot stall another, and flight tokens are monotonic and never
  recycled, so a superseded run can never publish.
- **Single sign-on on `/ledger` and `/approvals` did nothing in the browser:** the pages'
  `form-action 'self'` policy also covers the redirect that follows the sign-in form, so browsers
  never reached the identity provider. The form now answers with a page that navigates there.
- **Ledger sign-in page no longer calls an unconfigured SSO "temporarily unavailable":** it now says
  whether single sign-on is not switched on, not fully set up, or could not be started at the identity
  provider. The missing setting is named in the server log and in `hermes hermcp doctor`, not on the page.

## [0.2.4] - 2026-12-27

Feature release for MCP Apps clients, plus a read-only Ledger route foundation and one auth-output
reliability fix. Nothing here changes an existing deployment unless it is configured to.

### Added

- **Ledger card in the chat (MCP Apps, [#234](https://github.com/HearthCore/hermcp/pull/234)):**
  clients that support the `io.modelcontextprotocol/ui` extension show a card on `ledger` with
  verdict, counts, running runs and waiting agent commands, and a button to the canonical
  [`/approvals`](docs/approvals.md) page. The card decides nothing; a click travels over the same
  connection and key as the agent's calls, so the button only asks the client to open `/approvals`.
  Every other client keeps the same text digest. Nothing to configure. See
  [Ledger card](docs/ledger-card.md).

- **Workboard (`workboard`, MCP Apps, [#235](https://github.com/HearthCore/hermcp/pull/235)):** one
  read-only overview of bot chats, running agents, recent sessions, the key's workstreams and open
  Kanban cards, shown as a view in MCP Apps clients and as the same JSON everywhere else. Each
  section is the answer of an existing tool and needs the right to call it; a section the key may not
  read is named in `hidden`. A profile-restricted key only ever sees the profiles it is scoped to.
  See [Workboard](docs/workboard.md).

- **Read-only native Ledger route, foundation
  ([#237](https://github.com/HearthCore/hermcp/pull/237)):** a host-local channel that lets the
  gateway's plugin route read the standalone server's Ledger projections. Identity is the kernel-
  attested peer credential (`SO_PEERCRED`) on a `0600` socket in a `0700` directory, not a
  forwarded ticket; the data root is bound to the profile, and a hosted server refuses before any
  loopback attempt. The channel answers two read operations and has no write path, and it
  publishes and unpublishes with the server's lifecycle. A request admitted only by a plugin
  activation token or a hosted bare boolean is refused with `401`. This is the route and its
  authority — **not** a rendered native dashboard tab and **not** a browser session mint; that
  remainder stays open in [#207](https://github.com/HearthCore/hermcp/issues/207) and
  [#228](https://github.com/HearthCore/hermcp/pull/228). See
  [Native Ledger bridge](docs/native-ledger-bridge.md).

### Fixed

- **Provider login output no longer loses the prompt under load:** the PTY reader broke out on the
  first short read instead of draining until the stream settled, so a CLI that prints its URL and
  then its prompt in two reads could drop the second one. `url` and `code` were then parsed from what
  arrived while the tail came from the transcript, and the two disagreed. The reader now drains until
  400 ms of silence or the deadline, and derives both from the accumulated transcript. A single-write
  CLI pays about 0.4 s rather than the whole wait.

## [0.2.3] - 2026-12-27

### Added

- Optional browser sign-in for the Ledger (`HERMCP_LEDGER_SSO`): a separate, short-lived, opaque read-only session cookie, issued after the shared Hermes OIDC adapter verifies the identity and a configured `HERMCP_LEDGER_OIDC_IDENTITIES` entry maps it to an active key by ID. The API-key path, `HERMCP_LEDGER_AUTH=none` and every existing deployment behave exactly as before; nothing new is on unless the setting is. The session is revalidated against the key store on every request (revoke, expiry and rotation end it; a scope change is picked up), carries only the mapped key's scopes, never contains the key's token, and shares no cookie, state space or mapping with the MCP OAuth flow. The login screen follows the shared GDev login pattern (explicit API-key form, `or` separator, optional SSO button), with a bounded `HERMCP_OIDC_LABEL` and English/German text ([#206](https://github.com/HearthCore/hermcp/issues/206)).

- Browser sessions are independent and server-owned: each sign-in mints a random opaque handle and a server-side record (mapped key, verified issuer/subject, surface, issue time). The deadline is the minimum of the configured TTL, the IdP token expiry and the key's own lifetime; logout or key rotation ends exactly the one session, and removing the mapping ends every session issued for it.

### Fixed

- The Ledger login screen replaces the previous 401 paragraph: an unauthenticated page now shows the key form (and the SSO button when configured) instead of a one-line hint. The exchange it produces is unchanged — the key still becomes the same HttpOnly `hermcp_ledger` cookie, and unauthenticated responses stay `401`.

### Approvals page

- **Approval requests (opt-in, `HERMCP_APPROVAL_REQUESTS=1`):** a call that needs admin can wait for the owner, who approves it once or denies it on `/approvals` (Hermes webapp login, or a key with the new `decide_requests` scope). Off by default. See [keys and scopes](docs/keys-and-scopes.md#approval-requests).
- With approval requests on, `/approvals` also shows Hermes' own approvals and clarify questions and takes the owner's answer.
- `/approvals` offers the configured OIDC sign-in on the shared auth boundary; a decision needs the explicit `decide_requests` scope on the mapped key, for SSO and key sessions alike.
- `/approvals` has the Ledger's tiles, buttons and choice controls.
- The pre-0.2.3 `/ledger/approvals` URL still works: it answers a 302 to `/approvals`, GET only, so an existing link keeps working without becoming a second way in.
- `/approvals` and the Ledger share one session boundary: the page is a second surface on the same seam (own base, callback, cookie and state), so there is one parser, one deadline rule and one revocation path, and a surface refuses another surface's path.

## [0.2.2] - 2026-12-27

Hardening release. Four things can need action: list extra systemd units in `HERMCP_OPS_UNITS`; open a Ledger without login by a local address or add its name to `HERMCP_ALLOWED_HOSTS`; give `tools_enable` of powerful toolsets to an admin key; and, for the new native clarification controls, grant the explicit `clarify` scope where question text is needed.

### Added

- **Approval requests (opt-in, `HERMCP_APPROVAL_REQUESTS=1`):** a call that needs admin can wait for the owner, who approves it once or denies it on `/ledger/approvals` (Hermes webapp login, or a key with the new `decide_requests` scope). Off by default. See [keys and scopes](docs/keys-and-scopes.md#approval-requests).
- **Clarification controls (#205):** `clarify_pending` and `clarify_answer` discover and answer the native Hermes `clarify` of an existing run — an answer to a question, never an approval. The answer forwards to the generation-bound `POST /v1/runs/{id}/clarify` control for the exact run, prompt identity and execution generation; the turn that asked resumes once, no new turn starts, and every non-success is typed (`stale`, `expired`, `unsupported`, `error`) with a readback. Discovery rides the existing views (`chat_run_status.clarifications`, `approvals_pending.pending_clarifications`). Question and option text need the new explicit `clarify` scope; `approvals` alone shows ids and state.
- **Clarification lifecycle events:** `hermes.clarify.requested`, `.answered`, `.skipped`, `.expired`, `.cancelled`, ids-only payloads with the verified origin chain, addressable by `clarify_request` (one clarification) or `session_source` (any clarification raised inside a native session chain). Each transition is claimed once in the Ledger, so re-observation and restarts cannot redeliver it.
- **Verified origin chain:** each clarification reports its root, verified delegating parents (native `_delegate_from` markers) and leaf run/session; unproven ancestors are only ever hints (`verified: false`). See [clarify controls](docs/clarify-controls.md) for the evidence-based compatibility matrix.
- **Documentation ([#218](https://github.com/HearthCore/hermcp/pull/218)):** the development guide states the Hermes Agent test target (current upstream main).

### Changed

- **Breaking:** `ops_gateway_logs` and `gateway_restart` work on the Hermes gateway units and on units listed in `HERMCP_OPS_UNITS`; others answer `unit_not_allowed` ([#208](https://github.com/HearthCore/hermcp/issues/208), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- **Breaking:** `tools_enable` with a `write` key is limited to toolsets that cannot run code or change the system; others need admin ([#215](https://github.com/HearthCore/hermcp/issues/215), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- **Breaking:** with `HERMCP_LEDGER_AUTH=none` the Ledger checks the `Host` header ([#211](https://github.com/HearthCore/hermcp/issues/211), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- JSON-RPC batches are capped at `HERMCP_MAX_BATCH` (default 20) and every call in a batch counts against the key's budget ([#209](https://github.com/HearthCore/hermcp/issues/209), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- OAuth endpoints cap body sizes, request rates and pending authorizations; unused client registrations expire ([#212](https://github.com/HearthCore/hermcp/issues/212), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- **Breaking:** `secret_set` stores credential names (`…_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`, `_PAT`) for a `write` key; other names and `${VAR}` values need admin. Names that control sign-in, connections or execution are set on the host only, and a value is one line without control characters ([#219](https://github.com/HearthCore/hermcp/pull/219)).
- **Pre-push hook identity checks ([#220](https://github.com/HearthCore/hermcp/pull/220), [#223](https://github.com/HearthCore/hermcp/pull/223), [#225](https://github.com/HearthCore/hermcp/pull/225)):** the commit-identity scanner no longer trips on non-secret example literals, accepts one bounded plus-address family of bot identities, and lets a tag-free template approve the bare bot address. Author and committer must still be the bot identity.

### Fixed

- A valid key is served while its address is throttled for failed attempts ([#210](https://github.com/HearthCore/hermcp/issues/210), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- The Ledger session view lists runs only with the `inbox` toolset ([#213](https://github.com/HearthCore/hermcp/issues/213), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- OAuth token and client stores are locked across processes, and a refresh token used again after a retry window revokes that login ([#214](https://github.com/HearthCore/hermcp/issues/214), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).
- Wrongly typed `events/subscribe` parameters answer with invalid-params ([#216](https://github.com/HearthCore/hermcp/issues/216), [`57b3dbc`](https://github.com/HearthCore/hermcp/commit/57b3dbc), [#217](https://github.com/HearthCore/hermcp/pull/217)).

### Documentation

- [Clarification controls](docs/clarify-controls.md): control contract, JSON and human-readable examples, compatibility matrix, limitations.

### Limits of this release

- **Waiter-level exact-once is verified:** a real native waiter in an isolated `HERMES_HOME` receives the answer once and re-delivery settles as already resolved.
- **The HTTP transport hop and scope enforcement are fixture-only:** the real HTTP hop and `SessionAuthority` scope enforcement are covered by fixtures and fake-gateway tests, not by a live end-to-end run against a real gateway.
- **Answer authorization is outside the `clarify` scope:** the `clarify` scope governs the question text. Answer authorization is separate and is not covered by it. Review the current scopes before enabling. A tighter answer-scope policy is follow-up work, not part of this release.

## [0.2.1] - 2026-12-27

Security release. Update and restart hermcp, then check `mcp_list`, `hooks`, `quick_commands` and your cron jobs for entries you did not add.

- **Native context telemetry:** opt-in bounded session context and cache observations on existing tools, with explicit scoped cumulative usage pre-admission snapshots and optional permission-scoped immutable MCP return-route context ([#197](https://github.com/HearthCore/hermcp/issues/197)).

- **Security (breaking):** `config_set` / `config_unset` are tiered. Command-running keys (`mcp_servers`, `hooks`, `hooks_auto_accept`, `quick_commands`) are never written; a write key may change only `plugins.entries.<id>.settings.*` and a short list of harmless settings; everything else needs admin. `plugins_enable` / `plugins_disable` need admin, as do `base_url` and `api_key` in `models_auxiliary_set`. A write key is refused with `approval_unavailable` and guidance until an approval channel exists.

- **Security (breaking):** `mcp_add` adds HTTP servers only; `command`, `args` and `env` are gone, and `config_set` / `config_unset` no longer write `mcp_servers`. Set up stdio servers with `hermes mcp add`. `${VAR}` references in an MCP server's URL or headers need an admin key.

- **Security:** caller-supplied text can no longer be read by the Hermes CLI as an option (profile selection, cron `--workdir` and the like), and the cron delivery guard for profile-bound keys checks every listed target.

- **Workstream run provenance:** retain exact native run-to-session evidence at admission and retry safely after restart, without inferring delegated membership ([#177](https://github.com/HearthCore/hermcp/issues/177)).

- Verify native gateway readiness against its current held ownership record, consolidate lifecycle into filtered availability/update event families, and document explicit resubscription (breaking old lifecycle names) ([#194](https://github.com/HearthCore/hermcp/issues/194)).

- Native, durable lifecycle event subscriptions for authorized operators (H.E.R.MCP service recovery, gateway restart requests/recovery and native Hermes update outcomes) ([#191](https://github.com/HearthCore/hermcp/issues/191)).

## [0.2.0] - 2026-12-24

### Release highlights

- **Human and agent onboarding:** new architecture and setup guides, scoped-key examples, copyable prompts and the bundled `hermcp:setup` skill with native registration plus a source-checkout path. Claude Code companion documentation and version aligned. [#185](https://github.com/HearthCore/hermcp/pull/185).

- **Event-driven collaboration:** native MCP event subscriptions, persistent signed delivery, exact run/session/card/approval selectors and workstream updates.
- **Connect and authorize:** OAuth 2.1, optional dynamic client registration and native Hermes OIDC sign-in, alongside existing scoped bearer access.
- **A smaller, more useful tool surface:** compact Ledger and Gateway summaries, exact named-chat resolution, bounded start confirmation, progressive discovery.
- **Orchestration and operational visibility:** scoped Kanban, run/watch tracking, attachment text reads and verified lineage foundations.
- **Safety and reliability:** scoped reads, explicit approval permissions, per-key budgets and isolated test coverage.

### 21–27 December 2026 — Native events and workstream continuity

- **Native MCP Events** for terminal run watches, actual session turns, approvals and Kanban changes, including compatible selector handling and gateway producer integration: [#125](https://github.com/HearthCore/hermcp/pull/125), [#133](https://github.com/HearthCore/hermcp/pull/133), [#138](https://github.com/HearthCore/hermcp/pull/138), [#139](https://github.com/HearthCore/hermcp/pull/139), [#140](https://github.com/HearthCore/hermcp/pull/140). Event notifications are bounded, scoped signals; result reads remain separately authorized.
- **OAuth and native OIDC**: compatibility adapter and separate consent flow, configurable identity mapping and precise redirect validation: [#122](https://github.com/HearthCore/hermcp/pull/122), [#126](https://github.com/HearthCore/hermcp/pull/126), [#129](https://github.com/HearthCore/hermcp/pull/129). Final pinned-runtime/security acceptance remains tracked in [#121](https://github.com/HearthCore/hermcp/issues/121).
- **Native named conversations and cron event foundations:** explicit named-chat targeting, cron completion event implementation, and exact watched-approval correlation: [#148](https://github.com/HearthCore/hermcp/pull/148), [#145](https://github.com/HearthCore/hermcp/pull/145), [#141](https://github.com/HearthCore/hermcp/pull/141). Cron live acceptance remains open in [#143](https://github.com/HearthCore/hermcp/issues/143).
- **Compact, authoritative status and scoped queries:** [#155](https://github.com/HearthCore/hermcp/pull/155), [#162](https://github.com/HearthCore/hermcp/pull/162), [#163](https://github.com/HearthCore/hermcp/pull/163), [#164](https://github.com/HearthCore/hermcp/pull/164), [#165](https://github.com/HearthCore/hermcp/pull/165), [#167](https://github.com/HearthCore/hermcp/pull/167). Start confirmation distinguishes accepted, started, queued and unconfirmed work.
- **Workstream milestones:** explicit roots and Ledger foundation, direct-member events, verified Kanban lineage and read-only native session lineage reader: [#170](https://github.com/HearthCore/hermcp/pull/170), [#173](https://github.com/HearthCore/hermcp/pull/173), [#176](https://github.com/HearthCore/hermcp/pull/176), [#179](https://github.com/HearthCore/hermcp/pull/179). This is not yet complete delegated-session continuity ([#177](https://github.com/HearthCore/hermcp/issues/177)).
- **Attachment access and profile-aware events:** bounded attachment metadata/text reads and opt-in per-profile turn emitter: [#174](https://github.com/HearthCore/hermcp/pull/174), [#171](https://github.com/HearthCore/hermcp/pull/171). Development identity configuration: [#168](https://github.com/HearthCore/hermcp/pull/168).
- The review and regression tests accompanying these changes are listed in the [detailed history](docs/CHANGELOG-pre-0.2.0.md), including [#157](https://github.com/HearthCore/hermcp/pull/157) and [#156](https://github.com/HearthCore/hermcp/pull/156).

### 14–20 December 2026 — Connector connectivity and native task refinement

- OAuth revocation, dynamic client registration and public clients with PKCE, while preserving existing authentication: [#116](https://github.com/HearthCore/hermcp/pull/116).
- Optional Claude Code marketplace plugin with read-only session-start context: [#113](https://github.com/HearthCore/hermcp/pull/113).
- Native Kanban specification/decomposition tools, consistent authority-run approvals and clearer live gateway status: [#119](https://github.com/HearthCore/hermcp/pull/119), [#117](https://github.com/HearthCore/hermcp/pull/117), [#112](https://github.com/HearthCore/hermcp/pull/112).

### 7–13 December 2026 — Predictable request budgets

- Per-key call budgets with access-aware limits and consistent Ledger page accounting: [#109](https://github.com/HearthCore/hermcp/pull/109), [#110](https://github.com/HearthCore/hermcp/pull/110), [#111](https://github.com/HearthCore/hermcp/pull/111).

### 23–29 November 2026 — Session identity and dependable reads

- Unified session attribution, clearer sortable/filterable Ledger session lists and resolution of managed workers to their actual session: [#102](https://github.com/HearthCore/hermcp/pull/102), [#103](https://github.com/HearthCore/hermcp/pull/103), [#104](https://github.com/HearthCore/hermcp/pull/104).
- Accurate MCP annotations, read semantics and bounded watcher expiry: [#105](https://github.com/HearthCore/hermcp/pull/105), [#106](https://github.com/HearthCore/hermcp/pull/106), [#107](https://github.com/HearthCore/hermcp/pull/107).

### 16–22 November 2026 — Operational hardening

- Request bounds, trusted proxy handling, safer secret/key lifecycle and dependable validation: [#81](https://github.com/HearthCore/hermcp/pull/81), [#84](https://github.com/HearthCore/hermcp/pull/84), [#94](https://github.com/HearthCore/hermcp/pull/94), [#96](https://github.com/HearthCore/hermcp/pull/96), [#98](https://github.com/HearthCore/hermcp/pull/98).
- More reliable Ledger cache, run/approval settlement, SQLite connection handling and safer runtime/test separation: [#79](https://github.com/HearthCore/hermcp/pull/79), [#95](https://github.com/HearthCore/hermcp/pull/95), [#97](https://github.com/HearthCore/hermcp/pull/97), [#101](https://github.com/HearthCore/hermcp/pull/101).
- Test strategy, risk coverage, fixture isolation, generated catalog counts and documentation improvements: [#72](https://github.com/HearthCore/hermcp/pull/72), [#85](https://github.com/HearthCore/hermcp/pull/85), [#86](https://github.com/HearthCore/hermcp/pull/86), [#92](https://github.com/HearthCore/hermcp/pull/92).

### 9–15 November 2026 — The Ledger and operational collaboration

- Read-only Ledger, cron execution history, attribution to clients and purposes, and per-run model/provider selection: [#28](https://github.com/HearthCore/hermcp/pull/28), [#29](https://github.com/HearthCore/hermcp/pull/29), [#32](https://github.com/HearthCore/hermcp/pull/32), [#37](https://github.com/HearthCore/hermcp/pull/37), [#39](https://github.com/HearthCore/hermcp/pull/39).
- Single approval records with decision protocol, settled-failure view and a common attention classification: [#46](https://github.com/HearthCore/hermcp/pull/46), [#48](https://github.com/HearthCore/hermcp/pull/48), [#49](https://github.com/HearthCore/hermcp/pull/49).
- Ledger navigation, session detail dialogs, shareable URLs, prepared Claude questions and concept-based tool discovery: [#53](https://github.com/HearthCore/hermcp/pull/53), [#54](https://github.com/HearthCore/hermcp/pull/54), [#55](https://github.com/HearthCore/hermcp/pull/55), [#56](https://github.com/HearthCore/hermcp/pull/56), [#58](https://github.com/HearthCore/hermcp/pull/58), [#60](https://github.com/HearthCore/hermcp/pull/60).
- Trusted proxy policy and host-wide profile visibility controls: [#33](https://github.com/HearthCore/hermcp/pull/33), [#44](https://github.com/HearthCore/hermcp/pull/44).

### 2–8 November 2026 — Public foundation

- Initial public H.E.R.MCP code, scoped MCP server, key management, discovery, CLI and agent-assisted setup: [initial public commit](https://github.com/HearthCore/hermcp/commit/6d30221). The 0.1.0 development baseline is not presented as a tagged release.
- Service lifecycle and restart integration, multiplex profile-aware credentials/approval bridge, active-work visibility: [#5](https://github.com/HearthCore/hermcp/pull/5), [#10](https://github.com/HearthCore/hermcp/pull/10).
- Client sessions, ownership, read state, run attribution and context summaries: [#14](https://github.com/HearthCore/hermcp/pull/14), [#15](https://github.com/HearthCore/hermcp/pull/15), [#17](https://github.com/HearthCore/hermcp/pull/17), [#18](https://github.com/HearthCore/hermcp/pull/18), [#19](https://github.com/HearthCore/hermcp/pull/19), [#20](https://github.com/HearthCore/hermcp/pull/20), [#21](https://github.com/HearthCore/hermcp/pull/21). Installation and documentation foundations: [#22](https://github.com/HearthCore/hermcp/pull/22), [#24](https://github.com/HearthCore/hermcp/pull/24).

### Migration and open items

- Older clients using `hermes_status` should use `ledger`; `hermes_health`, `status_gateway` and `status_version` have been replaced by `gateway`, without aliases. Discover current tools and rescan connectors where necessary.
- Native event support is opt-in and client-dependent. Review scoped keys, exact selectors, retention, expiry and the documented deployment configuration.
- OIDC is an optional existing-key mapping, not a blanket authorization model.
- Complete workstream delegation, the remaining tool-surface optimization, image attachments, group chats and proposed Dot Voice Panel are not claimed as finished. See [the open roadmap](README.md#roadmap).
- See [release review checklist](docs/release-0.2.0.md) before publishing.