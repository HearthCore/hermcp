# H.E.R.MCP MCP Events: shared slice contract

Status: integration contract for issues #130, #131 and #132. This document defines additive event slices on top of the #125 MCP Events implementation; it does not advertise or enable the new events by itself.

## Authority and invariants

The existing Inbox/Ledger is the sole authoritative event store. Reuse its persisted event identity/time and the existing signed durable subscription/outbox, webhook challenge, delivery retry/admission boundary, key-generation binding, revocation and unsubscribe lifecycle. Do not add a second store, watcher, dispatcher, polling loop, model call, or board-/profile-wide feed. Selectors are exact and opt-in. The existing `hermes.run.settled` event name, schema, run-ID selector, delivery behavior and clients remain compatible and unchanged.

A subscription has one exact selector, a nonempty explicit event-type filter, an expiry (default 24 hours, maximum 30 days, renewable and never beyond key expiry), and the existing unsubscribe semantics. Authorization is checked when subscribing and rechecked immediately before delivery against current key generation, scopes, selector ownership, expiry and revocation. An event is data, never authorization. Payloads contain only the schemas below and, optionally, an already-existing safe/redacted summary; never raw output, thinking, commands, comment text, approval rationale or arbitrary text. No raw text may be introduced by summary generation.

## Shared selector / event contract

| Slice | Exact selector | Event types | Payload data (all required unless noted) |
|---|---|---|---|
| #130 session turn | `{profile, session_id}` exact pair | `hermes.session.turn.settled` | `{profile, session_id, run_id, turn_id, status, timestamp}`; `summary` optional only when already available in safe/redacted form |
| #131 approval | exactly one of `{profile, session_id}` approval scope or `{approval_id}` exact ID; profile is part of the scope selector | `hermes.approval.requested`, `hermes.approval.decided`, `hermes.approval.cancelled`, `hermes.approval.expired` | `{approval_id, profile, session_id, event_type, timestamp}`; `decision` only on `decided`, fixed enum from existing approval state |
| #132 Kanban card | `{board, card_id}` exact pair | `hermes.kanban.task.status_changed`, `hermes.kanban.task.comment_added` | status: `{board, card_id, from_status, to_status, timestamp}`; comment: `{board, card_id, comment_id, timestamp}`; `author_id` optional only if permitted by current authorization |
| #205 clarification | `clarify_request` `{clarify_id}` (one clarification) or `session_source` `{session_id}` (any clarification raised inside that native session's verified chain); needs the `clarify` scope | `hermes.clarify.requested`, `hermes.clarify.answered`, `hermes.clarify.skipped`, `hermes.clarify.expired`, `hermes.clarify.cancelled` | `{clarify_id, profile, session_id, run_id, status, event_type}`; `execution_generation`, `origin_status`, `chain` (`[{type, id, verified}]`, ids only) optional. Never a question, an option, an answer or a transcript — see [clarification controls](clarify-controls.md) |

Use the existing MCP Events envelope (`eventId`, `name`, `timestamp`, `data`, `cursor`) and deterministic/stable event identity across retry/restart. `timestamp` is the persisted observation time in UTC. Session events describe each actual visible terminal turn, including automatic native Kanban return turns and resumed turns, not only runs initiated by `chat_send`. Status events require an actual transition; comment events identify a newly appended comment, never its body. Per-subscription filters select only the event names listed for that selector; Kanban may additionally filter exact target status values. No wildcard selector or implicit broadening.

## Shared registration and append API

For typed events, `events/subscribe` takes `selector: {kind, keys}`, a nonempty `eventTypes` array, and the same `delivery` and optional `ttlMs` fields as before. `events/unsubscribe` uses the same selector, event types and callback URL (no secret required). Filter order and duplicates do not change subscription identity. Typed events also accept the catalog-shaped `name`/`arguments` form, for one event type per request and only with the exact argument names listed in `FLAT_SELECTORS`; it is normalised to the selector form, so both yield the same subscription. The run path and its catalog entry are unchanged; do not mix the two forms.

In `adapters/mcp_events.py`, add to `SELECTORS` a `SelectorDefinition(keys, validate_selector, authorize_subscribe, authorize_delivery, events)` for each owned kind. `keys` is a `frozenset` of exact field names. The callbacks return `True` on success:

- `validate_selector(keys)` checks source-specific identifier syntax; the shared layer checks the exact key set and rejects wildcards.
- `authorize_subscribe(inbox, key, keys, event_types, now)` checks current source ownership and scopes before and after the callback challenge.
- `authorize_delivery(inbox, key, keys, event_name, payload, now)` checks current source ownership, scopes and that the payload belongs to that selector. It runs under delivery admission locks: use bounded local reads, no network or writes. Omit optional payload fields unless every authorized receiver may see them, or reject delivery when the current key cannot see the full payload.
- `events` maps exact names to `EventDefinition(schema, validate_payload)`. The schema supplies `description`, `inputSchema` and `payloadSchema` for discovery. The validator takes `payload` and must reject extra fields and non-redacted data. Define it once and reuse it across kinds that support the same event.

Trusted producers call `Inbox.append_typed_event(*, name, identity, observed_at, selectors, payload, db=None)`. Supply the persisted source identity (unique within the event type), observation time in Unix seconds, and a mapping from each applicable selector kind to its exact keys. Pass the current SQLite writer transaction for Inbox-owned changes. The first retained append persists the timestamp and fans out atomically into the existing outbox; duplicate appends do not replay history. These rows are excluded from normal Inbox reads and have a separate retention budget in the same event table. Pending deliveries protect their source event in either partition.

### Approval subscription examples

For a flat `events/subscribe` request, choose an event advertised by `events/list` and **one** identifier set. These are selection fragments for `hermes.approval.decided`. Keep your required `delivery` configuration alongside them.

| Scope | Selection fragment |
|---|---|
| One approval | `{"name":"hermes.approval.decided","arguments":{"approval_id":"req1"}}` |
| One session in a specific profile | `{"name":"hermes.approval.decided","arguments":{"profile":"default","session_id":"sess1"}}` |

Replace the sample IDs with nonempty identifiers from your own authorized records. Sending only `session_id`, mixing both sets or using wildcards fails validation. Since 0.2.9 the flat approval error lists the accepted alternatives. The typed form and permission checks are unchanged. If a valid request is denied, verify the key's access to the target. An event never grants authority to [decide an approval](approvals.md).

## File ownership and integration order

Each slice owns its new producer, registrations and tests. The only allowed edits to shared code are the slice's import and designated `SELECTORS` slot in `adapters/mcp_events.py`, plus the source wiring below. Keep implementations out of those shared files.

| Slice | Registration slot / exact keys | Allowed shared source wiring |
|---|---|---|
| #130 session | `Session registration`: `session_turn` with `profile, session_id` | One hook registration in `__init__.py:register` for the existing visible-turn completion path (must cover native Kanban return turns); not the run watcher. |
| #131 approval | `Approval registrations`: `approval_session` with `profile, session_id`, and `approval_id` with `approval_id` | Calls to the slice producer only on successful transitions in `adapters/inbox_store.py:open_approval`, `settle_approval` and `close_run_approvals`, inside their existing write transactions. |
| #172 workstream | `Workstream registration`: `workstream` with `workstream_id` (no optional keys) | Projection calls in `adapters/inbox_store.py`: `push_system` and the watcher's lost-run row (`project_run_terminal`), `append_typed_event` (`project_typed`), and `upsert_subscription` (`enqueue_catchup`), each inside its existing write transaction. |
| #132 Kanban | `Kanban registration`: `kanban_card` with `board, card_id`; an exact status variant can add `to_status` in the same slot | None. The kernel has no complete observer for status transitions and comments (see below), so the integration owner's `task_events` ingestion adapter, driven by the existing Run Watcher tick, is the call site; the slice only implements the producer it calls. Do not substitute the MCP write wrappers: those would miss native transitions. |

The integration owner owns this document and all other shared code, persistence/migration, and shared tests. Rebase slice branches on the updated `bot/hermcp-events-integration`; slice PRs target that branch and list their exact shared changes. Merge order is **session (#130) → approval (#131) → Kanban (#132)**. No merge to main or deploy.

### Integration-owner call site (Kanban)

The kernel offers **no complete observer** for card status transitions and comments. Measured on `hermes_cli/kanban_db.py` and `plugins/kanban/dashboard/plugin_api.py`:

- `on_kanban_task_updated` fires only from `assign_task`, `edit_task` and the dashboard title/body PATCH. No status mutator calls it and `add_comment` calls nothing, so claim, complete, block, review, comment and create never reach it.
- `kanban_task_claimed`, `kanban_task_completed` and `kanban_task_blocked` cover three transitions only, and they fire in different processes (dispatcher vs. worker), so no single process observes them all. `request_review`, `unblock_task`, `reopen_review_task`, promotion, `schedule_task`, `archive_task`, reclaim, the failure/`gave_up` trip and dashboard drags have no observer at all.
- The board's own `task_events` rows are the only complete, atomic record: every transition and every comment writes exactly one row inside the mutator's transaction, in whichever process committed it.

The integration owner therefore owns `kanban_events_hook.py`, a **bounded, cursor-based ingestion adapter** over `task_events`, handing each new row to the slice's producer (`adapters.kanban_events.hermes_kanban_hook`). It introduces no second loop, thread, database or store:

- it is invoked from the **existing** Run Watcher tick (`RunWatcher.tick`), the one observation loop H.E.R.MCP already runs, and does nothing when that loop is not running;
- its cursor is one `kanban_ingest` row per board in the **existing** ledger database, so a restart resumes where it stopped;
- every board read is read-only, bounded (`BATCH` rows per board per tick) and never touches the kernel or its write lock, so a ledger problem can never fail a card write.

Delivery is at-least-once: the cursor advances only after the producer returned for a row, and the producer's identity is the kernel row id, so a row seen twice appends nothing twice; a row that keeps failing is retried a bounded number of times and then stepped over so it cannot stall the card's later transitions. `HERMCP_KANBAN_EVENTS=0` disables the ingestion.

The producer receives `board`, `card_id`, `kind` (the kernel event kind), `event_id` (the `task_events` row id, the ledger identity), the row's payload, the landed `status` and the `previous_status` it came from. A row that did not move the card (claim, heartbeat, comment) reports the status the card already had on both sides, so the producer's own "no transition" guard stays authoritative. The kernel's own `add_comment` payload carries no comment id, so the adapter resolves it from `task_comments` (newest comment of that card at or before the row's timestamp); the row id stays the identity. The slice owns everything the producer does with that call: filing, payload and authorization.

### Optional filter keys (shared selector rule)

`validated_selector` requires a kind's declared `keys` to be present exactly and lets the kind's own `validate_selector` decide which additional keys are legal and whether their values are valid. A slice that declares an optional filter key must therefore also reject any key it does not declare, or the shared layer will pass it through. The delivery worker matches an event filed under exactly the subscription's key set: a filtered subscription receives only its own variant, a plain subscription keeps exact equality. A producer that wants a filtered subscription to receive an event must file that event under the filtered variant as well as the plain one.

### Workstream updated events (#172, S4)

One opt-in typed event, `hermes.workstream.updated`, under the exact selector kind `workstream` (keys: `workstream_id` only). Subscribing once per workstream to everything it spawns later is a committed capability (epic #266). A subscriber hears about its members, and about [delegated workers without a card](#delegated-workers-without-a-card-273) when they need attention:

- `member_kind=run`: a watched run of the workstream reaching `completed`, `failed`, `cancelled`, `interrupted` or `lost` (the watcher's own terminal rows, `origin='watcher'`).
- `member_kind=card`: a Kanban card of the workstream with status `status_changed` or `comment_added` (the Kanban slice's events, filed under the card's `(board, card_id)`).
- `member_kind=approval`: a run-bound approval of a member run with status `requested`, `decided`, `cancelled` or `expired`. An approval counts only when its own ledger row names the run.

Not included: other descendants, session-wide attribution, anything inferred from titles or times, and events that were never observed. Payloads carry `workstream_id`, `member_kind`, one fixed `status`, `timestamp`, and the source scope fields the delivery check needs (`profile`/`run_id`, `board`/`card_id`, optionally `approval_id`). They never carry titles, comment bodies, approval action or rationale, commands or run output.

- **Projection:** written in the transaction of the source row, through `append_typed_event`. The identity is `<workstream_id>/<member_kind>:<source identity>`, so one workstream and one source event give one outbox row per subscription, however often the source write is retried.
- **Catchup:** a new subscription receives the newest 200 already-retained events of its exact workstream, in the same transaction as the subscription. Events older than the Ledger retention window are not backfilled. The cutoff uses the stored timestamp's microsecond format; a whole-second cutoff would drop events in its own second.
- **Authorization:** subscribing requires that the key owns the workstream and that it has not expired. Delivery re-checks, against the key's current scopes and under the admission lock, the owner, the expiry, the membership row and the source kind's own rule (run: profile plus watch; card: `kanban` toolset plus live assignee; approval: approvals scope plus profile). Revocation, narrowing and expiry stop delivery without a restart.
- **Compatibility:** existing run, card, approval and session subscriptions and their selectors are unchanged. The workstream event adds no new worker, store, cursor or Core hook.
- **Watch expiry:** a watched run that expires before a terminal state gets one `run_lost` row when its key holds a run subscription or an active umbrella subscription for a workstream that the key owns and that contains the run. Without either, expiry stays silent as before.

Verification scope: unit and integration tests in `tests/test_workstream_events.py` on a local Ledger. Real client registration against a deployed build has not been run and is not claimed by this section.

### Inherited native Kanban lineage (#175, S5)

A Kanban card created by a member of a workstream joins that workstream as a member, so its status and comment events reach the same subscriber. The only evidence is the kernel's own `created` row on the card's board database:

- `creator_task_id` (written by `create_task` when another card's agent creates the card);
- `from_decompose_of` (written by the decomposition persistence for each child of a root).

Rules:

- The parent must be a member on the **same board**. Membership is keyed by `(board, card_id)`, and the child row is read from that board's own database, so a parent id on another board never matches.
- A child with two sources is linked only when they name one workstream owned by one key. Creator precedence is fixed when both name the same workstream. Two workstreams, a foreign owner or an expired workstream leave the child unlinked. A second unresolved source defers inheritance until both resolve consistently.
- Inheritance copies the owner key and the workstream. It never moves or re-owns an existing member, so explicit roots keep their workstream.
- Two entry points, both idempotent (`INSERT OR IGNORE` on the member identity): the Kanban ingestion adds a new `created` row as it is observed, and an explicit card bind walks the native descendants (breadth-first, at most 8 levels and 500 cards per walk). A walk that hits a bound logs `truncated`; the rest stays unlinked. Late linkage reprojects at most 200 retained source events per card, not events predating workstream creation.
- Inherited members are ordinary `ws_nodes` rows with two audit columns, `lineage_from` and `lineage_via` (`creator` or `decompose`). Explicit members keep both `NULL`. The columns are added to existing ledgers in place.
- Projection (#172), delivery authorization and subscriptions apply unchanged, so no subscription is created, changed or removed.

Not used as evidence, and never inferred: dependency links (`parents`), titles, comments, timestamps, notify subscriptions, and the shared `session_id`. Session-based attribution (exclusive session plus creator profile) is not implemented, because the kernel's session column cannot prove exclusivity; cards outside the two fields stay unlinked.

Verification scope: `tests/test_workstream_lineage.py` (nested chains, decomposition, dependency, title, comment and shared-session negatives, cross-board, ambiguity, expiry, foreign owner, explicit roots, late bind, duplicate and restart delivery, bounds, unreadable board, schema migration) on synthetic kernel databases and a local Ledger. No deployed build has been exercised.

### Delegated workers without a card (#273)

A worker that a member run delegated to with `delegate_task`, and every worker below it, reports to the same workstream subscription as `member_kind=worker`, and only when it needs attention:

- `status=failed`: the `subagent_stop` hook ended the worker with `failed`, `error`, `timeout` or `blocked`. Success, `interrupted` and `cancelled` stay silent.
- `status=approval_requested`: a new waiting approval row of the worker's session. An approval that already belongs to a member run is reported once, as that run's `approval` event.

The payload adds `session_id` (the worker's logical session) and its anchor, `run_id` or `board` with `card_id`, plus `approval_id` when Hermes supplied a request id. Details stay behind the existing read and approval tools.

Kinship is proven from the profile's `state.db` only: `_delegate_from` edges between verified compression chains, at most 8 levels. The anchor is one of:

- a member run that **opened** its native session (nothing named at admission, so the session carries the run id);
- a member Kanban card whose dispatched worker process runs the delegation. The evidence is the dispatcher's own `HERMES_KANBAN_TASK` and `HERMES_KANBAN_BOARD`, read by Hermes' ownership rule. A subprocess spawned by a child and a cron run inside the worker do not count.

A named profile's process writes to the central inbox published by the service, never to its own profile ledger. Delivery reads the delegate proof again and requires the anchor's own rule (run ownership, or the `kanban` toolset and live assignee), plus the `sessions` toolset for a failure or the `approvals` scope for a question.

Not covered, and silent:

- workers below a run that continued an existing session or Named Bot Chat, because the turn that spawned them cannot be proven;
- a conversation that members of two workstreams are bound to;
- open approvals in a card worker on a named profile (only failures are observed there);
- profiles that load neither `hermcp` nor `hermcp_turn_emitter`, and named profiles the central gateway does not serve when they use the emitter;
- a worker whose process dies before the hook fires, and clarifications (native delegate workers have no `clarify` tool).

Verification scope: `tests/test_workstream_workers.py` and `tests/test_turn_emitter_policy.py` on a synthetic `state.db` and a local Ledger. No deployed build has been exercised.

## Compatibility and acceptance boundary

Preserve all #125 authorization, key-generation/revocation, expiry, retry/admission, signature, SSRF/pinned-transport and privacy invariants. `hermes.run.settled` is unchanged. For all three slices, verify exact selector/filter rejection, nonmatching-event exclusion, delivery-time authorization/revocation, unsubscribe/expiry, stable retry identity, no duplicate emission and absence of forbidden text. Session tests cover automatic Kanban-return turns. Approval events are notifications only and never approve/execute. Kanban tests cover only exact card transitions/comments, with no board-wide stream, and the call site's own tests cover the ingestion: every new kernel row reaching the producer once, the landed/prior status facts (including a row that did not move the card), the comment-id resolution, a failing row retried and stepped over after its budget, a second pass appending nothing, and the existing Run Watcher tick being what drives it. Full acceptance, independent QA and any live-client smoke test remain per issues #130–#132 and their downstream review; this document is not evidence that slices or live behavior exist.

## Logical session return channel (#263)

`hermes.session.updated` is an opt-in webhook event. Subscribe once with
`{profile, session_id}` for the exact logical session, or with
`{profile, workflow_session_id}` for the same root plus direct worker controls.
The typed selector kinds are `logical_session` and `workflow_session`. Use the
original native ID of the compression chain for either form and for refresh and
unsubscribe. The subscription ID remains stable across compaction.

- Root events include approval and clarification lifecycle transitions, settled
  turns, and terminal or lost runs with an exact owned watch and proven native
  session binding. A loss reports `watch_expired` or
  `gateway_status_unavailable`. Approval decisions use the existing enum.
- The subscribe result includes `session` with `root_session_id`,
  `current_session_id` and `compression_hops`. Each event has the same
  fields as of observation, plus `source_session_id`, `source_event`,
  `status`, `relationship` and the relevant request, turn or run ID.
  The next observed event or a subscription refresh exposes a newly verified
  tip. A session with no observed events during rotation emits no idle notification.
- The profile's native SQLite lineage must prove each compression hop and the
  immediate worker relationship. Unreadable state, competing continuations,
  branches, resets, and unproven relationships stop forwarding to that root.
  A Named Bot Chat can be a root through its native session ID. Its verified
  spawned workers can send Approval and Clarify through the workflow selector.
  Chat-to-chat traffic, chat-adopted worker transcripts, nested workers, and
  ordinary worker Turn and Run completion stay outside that route.
- The callback requires current Inbox, Sessions and profile access. Approval and
  Clarify callbacks each require their respective current scope. A run callback
  also requires the same key's exact watch. Current lineage and permissions are
  checked again at delivery. Event data carries identifiers and fixed states.
  Use the existing control and read tools for details and decisions.
- The existing Ledger and outbox provide signed at-least-once delivery with stable
  event IDs. A new endpoint subscription queues its newest 200 retained projections.
  Initial attempts follow persistent Ledger order and retries can arrive later.
  Refresh and restart reuse delivery state. Retention and key or callback
  rotation follow the existing outbox policies. Clients deduplicate by
  `eventId` and keep the greatest verified `compression_hops` observed for
  the root. Catch-up covers observations made by this producer. Cursor-based
  replay is unavailable.
- The lightweight turn emitter supplies exact turn events and can project them
  to the logical root. The live central Inbox policy must advertise MCP Events
  opt-in, and the emitter's current profile home must match the native profile
  store derived from that same installation. The emitter uses its existing
  roster, ignore-list and full-plugin checks. A legacy policy without the opt-in
  continues to supply exact turn events.

### Filtering by reason (#268)

`hermes.session.updated` takes an optional `reasons` list beside its selector. Without it every event is
delivered, with unchanged payloads and subscription IDs.

```json
{"name": "hermes.session.updated",
 "arguments": {"profile": "default", "session_id": "session_example", "reasons": ["attention", "failed"]}}
```

| Reason | Projected `status` | Evidence |
|---|---|---|
| `attention` | `requested` | An approval or clarification is open. |
| `resolved` | `decided`, `answered`, `skipped` | That request was answered. A denied approval is `resolved` too. |
| `settled` | `completed` | A turn or watched run finished successfully. |
| `failed` | `failed`, `interrupted` | A turn or watched run ended unsuccessfully. |
| `cancelled` | `cancelled` | A turn, run, approval or clarification was cancelled or stopped. |
| `expired` | `expired` | An approval or clarification timed out. |
| `lost` | `lost` | A watched run could no longer be observed; `reason` in the payload says why. |

To follow every way a run can end, ask for `settled`, `failed`, `cancelled` and `lost`. There is no reason for a
message, an answer, working or idle, because no producer proves one. The list is sorted and de-duplicated, so
equivalent lists are one subscription; an empty or unknown value is refused. A different list is a different
subscription, so unsubscribe the old one (with its own list) before replacing it on the same callback. The
result echoes `reasons`. The filter only removes events: scopes, lineage and delivery checks are unchanged,
and catch-up counts its 200 newest matching events. A raw subscription such as `hermes.approval.requested`
and this one deliver separate events with separate `eventId`s for the same source; the source ID
(`approval_id`, `clarify_id`, `turn_id` or `run_id`) is the same in both.

A build without this filter does not know the argument and refuses the subscribe request. After a rollback to
such a build, an existing filtered subscription receives every event until it expires.

### Native evidence and coverage

The merged #169/#172 path binds explicit workstream members and projects their
events. The merged #177 S6b path persists gateway-proven run session bindings.
S6c membership and continuity projection were excluded from merged PR #196.
This channel reuses the S6 native reader and the existing per-event producers
and retains verified run-to-session evidence on ordinary owned watches as well.
Issue #222 tracks friendly worker-label resolution separately. [S6b PR](https://github.com/HearthCore/hermcp/pull/196)
· [Named Bot Chat lookup issue](https://github.com/HearthCore/hermcp/issues/222)

At Hermes commit `d946607cac6e7b23ddd1e4d1103f359b5ca72ecc`, subagent
reservation persists `_delegate_from` and the matching parent session ID.
The gateway's terminal subagent notice uses progress outcome data. The REST
run projection exposes the admission run and its pending controls. Neither
of those surfaces identifies a worker failure as blocking a particular parent
return. The workflow channel forwards a worker interaction when a source
producer supplies the exact worker session. A child prompt that Hermes exposes
only under its parent appears on that parent's existing route. Native
`delegate_task` workers have the `clarify` tool excluded. The route covers
exact worker clarification events if a supported producer supplies them. The
approval producer also requires a native request ID, which some hook paths lack.
[Subagent reservation](https://github.com/NousResearch/hermes-agent/blob/d946607cac6e7b23ddd1e4d1103f359b5ca72ecc/agent/subagents/child_run.py)
· [Subagent toolsets](https://github.com/NousResearch/hermes-agent/blob/d946607cac6e7b23ddd1e4d1103f359b5ca72ecc/agent/subagents/toolsets.py)
· [Gateway progress](https://github.com/NousResearch/hermes-agent/blob/d946607cac6e7b23ddd1e4d1103f359b5ca72ecc/gateway/run_turn_progress.py)
· [REST run projection](https://github.com/NousResearch/hermes-agent/blob/d946607cac6e7b23ddd1e4d1103f359b5ca72ecc/gateway/platforms/api_server_authority_runs.py)

Kanban retains the existing exact card status and comment lifecycle. The board
review approval advances card status, and the sources checked did not expose a
verified link between an agent control request and its card. [Board lifecycle](https://github.com/NousResearch/hermes-agent/blob/d946607cac6e7b23ddd1e4d1103f359b5ca72ecc/hermes_cli/kanban_db.py)

## Delivery health and recovery (#267)

A registered subscription is not a delivery. Three places say what happened; none shows a callback URL,
signing secret, response body or exception text.

| Where | What it says |
|---|---|
| `events/subscribe` answer | `refreshBefore` (expiry). On a refresh of a live subscription also `deliveryStatus`: `active`, `lastDeliveryAt` (null = no endpoint ever accepted one), `lastError`, `failedSince`. |
| `truncated` in the same answer | A gap. New session or workstream subscription: more than 200 retained matching events existed. Refresh: a delivery was given up since the last `events/subscribe`. |
| `events_delivery_status` tool | The same per own subscription, plus state (`active`, `expired`, `unsubscribed`, `not_authorized`: the key or this selector no longer passes the delivery check), a count of `hidden_subscriptions` on profiles the key lost, the `reasons` filter if one is set, and counts: delivered, pending, retrying, abandoned, rejected_410, cancelled. Also for clients without an event bridge. |

- `lastError` is one of `connection_refused`, `timeout`, `tls_error`, `http_4xx`, `http_5xx`. A refused
  redirect or an unsafe or unresolvable address counts as `connection_refused`. A failed verification is
  reported by `events/subscribe` itself (`-32015`). hermcp never suspends a subscription, so `active` is true.
- A network error, `408`, `429` and `5xx` are retried after 5, 15, 60 and 300 seconds; after the fifth
  attempt the event is abandoned. Other answers are not retried.
- `410 Gone` means the receiver rejects that one delivery: no retry, no gap, and the subscription stays, as the
  [MCP Events specification](https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx)
  requires.
- Renew by calling `events/subscribe` with the same name, arguments and callback URL before `refreshBefore`.
  An expired subscription is dropped from the status after its outbox is closed.
- Retries of one event carry the same `eventId`. Events from separate sources (a raw approval event and its
  session projection) have their own `eventId`s and share the source ID.
- Recovery, with or without an event bridge: there is no replay cursor. Read `inbox_poll` / `inbox_list`, then
  the run or session itself (`chat_run_status`, `sessions_messages`). Lists and events grant nothing.

## Local lifecycle subscriptions (#191, #194)

Two event families describe observations of the installation exposed by this endpoint. Both require an unrestricted administrative key with `status` and `inbox` access; the existing signed durable outbox, expiry, retry, revocation and callback challenge remain unchanged. No raw PID, boot identifier, command arguments, update logs or credentials are delivered.

| Event | Exact selector / optional filter | Status |
|---|---|---|
| `availability.status_changed` | `{"instance_id":"local","target_kind":"hermcp"}`, optionally `"to_status":"recovered"` | `recovered`: a different H.E.R.MCP service incarnation reached its serving listener. |
| `availability.status_changed` | `{"instance_id":"local","target_kind":"hermes_gateway"}`, optionally `"to_status":"recovered"` or `"restart_requested"` | `recovered`: a different verified native gateway incarnation reports running/degraded. Same-version restarts count. `restart_requested`: current verified gateway wrote its native restart-request flag; at most once per incarnation, **not** readiness. |
| `update.status_changed` | `{"instance_id":"local"}`, optionally one exact `"to_status"` from below | `started`, `completed`, `partial`, `failed`, `refused`, `interrupted`, `unknown`: outcome of a native per-update receipt with exact update ID. |

An availability payload echoes its exact target kind and includes the new opaque incarnation (and previous incarnation for recovery). There is no wildcard, implicit cross-target subscription or remote-host/network-reachability claim. A new Ledger establishes each baseline silently; discovery exposes only targets with a verified durable baseline, after the current H.E.R.MCP producer has reconciled its ready incarnation. An unready or disabled producer cannot advertise or admit these subscriptions. Existing non-lifecycle subscriptions are unaffected. A client must read back the specific deployed build and health before proceeding; an event is not authorization. Nothing can be delivered while H.E.R.MCP is offline, but retained queued deliveries and observed recovery are delivered after it returns.

Gateway observation joins a fresh (native 120-second heartbeat) runtime snapshot to the matching complete current held `gateway.lock` owner record and Linux process birth/namespace/boot. Hermes can inherit missing home/namespace fields from a pre-upgrade state file while refreshing PID/birth and status, so those two absent status stamps alone do not reject a matching native lock; contradictory status stamps, inactive/maintenance/foreign ownership or unverifiable identities cannot prove a transition. A pre-boot state file is ignored. A missing, malformed, foreign-namespace or unprovable snapshot is not a restart or failure event. All candidates are observed locally, and the same run watcher checks environment sources approximately every five seconds when enabled, independently of its API backoff. No additional client polling loop or service is required.

Native update support requires a Hermes version writing per-run `logs/update_receipts/update_<stamp>_<pid>_<update_id>.json` records (verified against v1.1.1). The reader is bounded, does not use a moving latest pointer or mutate Hermes receipts, and does not infer a successful update from a version/connection change. `completed` maps only to a successful terminal receipt; no claim that gateway, other services or custom fixes are healthy. `unknown` means unverified running identity or terminal evidence. Initial receipt history is baselined silently; subsequent observed updates are reconciled during downtime recovery. Vanished receipt identities are retained for 30 days; retained outbox delivery obeys existing expiration and retry policies.

For a scoped live read-back, `gateway(debug=true).lifecycle` supplies the current opaque service and gateway identities plus the five most recent native update receipts when MCP Events are enabled and the caller holds the same unrestricted administrative monitoring authority. This is a read-only observation, not an event or delivery acknowledgment. Match the event's target/identity or update ID and separately verify gateway health, build and any follow-up obligations. No lifecycle metadata is added to the compact/default response. Kernel boot identity remains an internal PID-reuse safeguard, not a consumer-facing event/watch target.

### Breaking lifecycle event migration from #191

Before upgrading, unsubscribe the old lifecycle subscriptions using their original event names, arguments and callback URLs. Keep the existing Ledger; historical event evidence is not erased. After deploying and restarting only the authorized H.E.R.MCP service, refresh the native MCP event catalog/client integration, then subscribe to the desired new exact selector when its target baseline becomes discoverable:

| Retired event | New subscription |
|---|---|
| `hermcp.service.recovered` | `availability.status_changed` with `{"instance_id":"local","target_kind":"hermcp","to_status":"recovered"}` |
| `hermes.gateway.lifecycle_changed` | `availability.status_changed` with `{"instance_id":"local","target_kind":"hermes_gateway"}` (optionally specify one status filter) |
| `hermes.update.status_changed` | `update.status_changed`, same exact instance/status arguments |
| `hermes.host.rebooted` | No replacement. Host reboot is not a consumer-facing availability watch. |

There are no permanent legacy aliases and no automatic callback migration. Older subscription records that were not unsubscribed before upgrade cannot match the new selectors; previously queued legacy events fail closed rather than be delivered under a different meaning. Old subscriptions expire/revoke through the existing lifecycle; recreate only the intended new subscriptions. To verify a subsequent recovery, use an independently authorized restart after the new subscription is confirmed. No lifecycle subscription authorizes any reboot, update, deployment or privilege change. Remote availability and approval consolidation are deliberately out of scope.
