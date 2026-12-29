# Event inbox, runs and approvals

The status mailbox, the run watcher that fills it, the approval hooks, and how a client starts, steers and cancels runs.

[← README](../README.md) · [docs index](../README.md#documentation)

---

be woken, so Hermes, other agent platforms or plain scripts drop short status notes in, and the session
polls them and reads along. Events are **status and references only** — no commands. Everything in an
event is **untrusted data**: tool answers carry `untrusted: true` plus a notice, and a model must never
follow text found in an event.

Event: `id`, `ts` (UTC), `source`, `kind` (e.g. `job_finished`, `info`; `needs_approval` and `run_*` are reserved for
the run watcher, `approval_pending`/`approval_resolved` for the approval hooks),
`summary` (max 500 chars), optional `ref` (run_id / session_id, max 200), `severity`
(`info|warning|error|critical`), `acked`/`acked_at`, `pushed_by` (the key name, set by the server).
`source` and `kind` are restricted to `[A-Za-z0-9_.:@/-]` (64 / 48 chars). Over-long or malformed fields are
rejected (HTTP 400), not truncated; the summary is flattened to one line, control characters are removed and
secret-looking tokens (`hmcp_…`, `Bearer …`, `sk-…`) are masked.

| Tool | Access | Scope | Notes |
|---|---|---|---|
| `inbox_poll` | read | toolset `inbox` | unread events (for this consumer), oldest first, filters `source`/`kind`/`after_id`/`limit`/`consumer`/`include_older`; does **not** ack |
| `inbox_ack` | read | toolset `inbox` | acknowledge by `ids` (max 100) or `all=true`; per consumer; touches only the mailbox |
| `inbox_list` | read | toolset `inbox` | history, newest first, `status`/`source`/`kind`/`before_id`/`consumer`; acked/unread from this consumer's view |
| `inbox_attention` | read | toolset `inbox` | the whole attention classification in one call: `waiting`, `attention`, `interrupted`, `settled`, `history` plus `counts` (`failed_runs_24h`, `approvals_waiting`). Same rows and counters as the Ledger page; read-only, never touches read state. Approval rows need the `approvals` scope |
| `inbox_push` | read | toolset `inbox` **+ `inbox_push` scope** | deliver one event; rate-limited per key |
| `session_card_set` | read | toolset `inbox` | register this session and get its `client_session` handle (shaped by the kind of client: `cc-…` Claude Code, `cw-…` Cowork, `ai-…` chat, `vo-…` voice), or update its card (`purpose`, `role`, `kind`); `native_id` makes re-registering return the same card; touches only H.E.R.MCP's own ledger |
| `session_cards_list` | read | toolset `inbox` | the key's own cards with last_seen and open runs, `client_session` marks yours; `scope=all` (admin) lists every key's cards |

### Run watcher (automatic run events for Claude)

Runs started with `chat_send` are watched by the H.E.R.MCP service itself: `chat_send` sends an `Idempotency-Key`
derived from its `request_key` (so Hermes keeps the run status durable and reports a gateway restart as `interrupted`)
and registers the run (`run_id`, profile, session, key id/name) in the `watches` table of `inbox.db`. Only profiles
the gateway confirmably serves are watched; otherwise `chat_send` says why in its `watch` field and the run
starts anyway. A background task polls `GET /v1/runs/{id}` every `HERMCP_INBOX_WATCH_INTERVAL=2` s and writes
events **directly to the store** — no HTTP, no token, no Hermes hook, no gateway change:

| kind | when | notes |
|---|---|---|
| `needs_approval` | status `waiting_for_approval` | **since the approval ledger: an approval row (kind `approval`, state `waiting`), not an event** — `approval_id` (the run's `request_id` when the status carries one), `action` (redacted command, max 800), `rationale` (max 400); one row per request, closed when the run ends |
| `run_finished` | `completed` | only "N characters of output" — output text never goes into an event |
| `run_failed` | `failed`, `interrupted` without output | error text cleaned, max 200 chars |
| `run_interrupted` | `interrupted` after the run had already produced output | own class, **not** a real failure: the gateway only marks a run `interrupted` when a gateway/process shutdown stopped it. Summary names the output length, never the output |
| `run_cancelled` | `cancelled` | |
| `run_lost` | 3 consecutive 404s over at least 5 s from a gateway that otherwise answers | never emitted for unreachable gateway/5xx/401 |

Gateway trouble (unreachable, 5xx) only triggers exponential backoff (max 60 s). Events carry `run_id`,
`session_id`, `profile`, `requester` (the key that started the run), `origin: watcher`,
`pushed_by: hermcp:watcher` and `untrusted_fields` (`summary`, `action`, `rationale`). Duplicates are
impossible (`dedupe_key = run_id:kind[:request_id]`, unique index); each run gets at most
`HERMCP_INBOX_RUN_MAX_EVENTS=20` events (the last slot is reserved for the terminal one), each key at most
`HERMCP_INBOX_WATCH_MAX_PER_KEY=50` active watches, and a watch that never saw a terminal state expires after `HERMCP_INBOX_WATCH_TTL_HOURS=24`.
Without an active MCP Events subscription this remains silent; with an active subscription the ledger
atomically records and queues one `run_lost` signal (watch expired, not a verdict on the actual run).
A callback is only admitted while the independent subscription and key are still valid. `HERMCP_INBOX_WATCHER=0` turns the watcher off. External `inbox_push`
cannot set the watcher fields or the reserved kinds. Existing `inbox.db` files are migrated in place (additive,
old rows stay valid, `origin` defaults to `push`).

**Activity (no events).** The run status carries `last_event` and `updated_at`; that is enough for a coarse
"what is it doing", so no Hermes hook and no gateway restart is needed. The watcher keeps ONE value per run in the
`watches` table (`activity`, `activity_at`), mapped from a fixed vocabulary: `queued`, `started`, `running a tool`
(`tool.started`), `between tools` (`tool.completed`), `thinking`, `delegating to a subagent`, `subagent finished`,
`waiting for approval`, `stopping`, `working` (any other event), and `finished`/`failed`/`cancelled`/`interrupted` at
the end. Nothing from the gateway is copied: no tool arguments, no output, no tool names (the status does not carry
them, only the SSE stream does). It is written when the label changes (or every 10 s of gateway time), never as an
inbox event: events stay limited to `needs_approval` and the terminal kinds above. `runs_active` reads the values
(`idle_seconds` = time since the gateway last reported anything for the run).

Answering an approval from Claude: read the pending request on the run (`chat_run_status`), compare, then
`chat_run_approval` with that `request_id` and `once`, `session` (admin), `deny` or `always` (admin only). Never
take the id from an inbox text.

### Approval hooks (Telegram and CLI approvals in the inbox)

**Approval rows need the `approvals` scope.** A key without it gets no approval data anywhere: the approval
tools (`approval_detail`, `approvals_pending`, `approvals_answer`) are out of reach, and approval rows are filtered
out in the store's own query — so they are absent from `inbox_poll`/`inbox_list`/`inbox_attention` rows and ids, from
every count (`unread_total`, `older_unread`, `approvals_waiting`), from the `ledger` digest's `attention` and
`open_approvals`, from the ledger's approval list, session view and peek, from a run's status (`chat_run_status`
shows `status: waiting_for_approval`, never the prompt, its `request_id` or `pending_controls`) and from the
`hermes.approval.*` event subscriptions. `*` and `admin` do not imply it. The state of a run that waits for an
approval stays visible either way — that is the run's state, not approval content.

`needs_approval` above only covers runs H.E.R.MCP started itself. Approvals a *human* is asked for in Telegram (gateway
queue) or in the terminal (classic CLI, TUI) never reached the inbox, so an agent driving a voice session could not
see that a run was blocked on somebody else's prompt. `approvals_hook.py` closes that gap with Hermes' own observer
hooks — **no core patch, no bridge, no watcher**.

#### One row per approval, whose state changes

Every approval is **one** inbox row of kind `approval` with an `approval_state` of `waiting`, `approved`, `denied` or
`expired`. The two hook signals no longer produce two rows:

| hook | fired by Hermes | what H.E.R.MCP does |
|---|---|---|
| `pre_approval_request` | every interactive approval prompt, right before it is painted (`tools/approval.py`, `approval_gateway_wait.py`, the file-write guards) | opens the row: `approval_state=waiting`, `approval_surface` |
| `post_approval_response` | when the prompt settled, with `choice` (`once`/`session`/`always`/`deny`/`timeout`/`cancelled`/`notify_failed`) | settles **that same row**: state, `approval_decision`, `approval_surface`, `approval_closed_at` |

`once`/`session`/`always`/`smart_approve` become `approved`; `deny`/`smart_deny` become `denied`; `timeout`,
`cancelled` and `notify_failed` become `expired` (nobody decided). Nothing about the pair is lost — both raw signals
and every later attempt are kept in the decision protocol below.

#### How the two signals find each other (verified, not assumed)

The hook payload carries `command`, `description`, `pattern_key`/`pattern_keys`, `session_key`, `surface` and
optionally `turn_id`/`tool_call_id`/`session_id` — but **no `request_id`**. Hermes creates that id in
`tools/approval_gateway_wait.py` (`_ApprovalEntry.__init__`, `uuid4().hex`) and it leaves the gateway only through the
run status and the approvals bridge. Only the plugin-transport branch of `tools/approval_prompt.py` passes a
`request_id` into the hook; that is a different prompt path.

So the stable handle both signals share is derived by H.E.R.MCP: `approval_key` = hash of
`session_key` + `pattern_key` + `command` + `description`, plus a per-identity sequence number so two *identical*
prompts in one session still get two rows. Competing by `session_key` alone would be wrong (53 session keys carry
several approvals each), and the old `dedupe_key` hash was already the same for a pair but not unique across repeats.

`approval_id` is filled **only** when a payload really carries a `request_id`; it is never invented. For run-scoped
approvals the watcher and the hook both compute the key from the run (`run:<run_id>:<request_id>` or
`run:<run_id>:noid-<hash of the prompt text>`), so they land on the same row instead of two.

`approval_user_id` and `approval_chat` are reserved for a future OIDC / user / group model. Hermes does not hand a
user id or a chat/group id to these hooks today, so both stay empty unless a payload gains a `user_id` /
`chat_id` / `group_id` key. No names, no lookups, no guessing.

#### Decision protocol (`approval_decisions`)

Several surfaces can answer the same prompt at once (approved on the desktop, a second click on the phone). **The
first attempt wins** and sets the state; every later attempt is recorded as its own entry with outcome
`too_late_already_decided`, its surface and its time — so it stays reconstructable what went through and what did
not. Failed attempts (`refused`, `error`, `not_pending`) are entries as well. `approval_detail` returns the row plus
that protocol.

Where a second attempt becomes visible, honestly:

| attempt comes via | visible to H.E.R.MCP? | recorded as |
|---|---|---|
| `approvals_answer` (the bridge) | yes — the bridge answers `approval_not_pending` | `too_late_already_decided` (row already settled) or `not_pending` |
| `chat_run_approval` | yes — Hermes answers HTTP 409 | `too_late_already_decided` |
| a second click **inside** a Hermes UI (Telegram, CLI, Desktop) | **no** — Hermes finds no entry in its own queue (`resolve_gateway_approval` returns 0), fires no hook and never calls H.E.R.MCP | nothing; only Hermes' own UI feedback shows it |

That last row is a real gap, not a bug in this code: H.E.R.MCP only learns about a decision if Hermes either fires the
post hook (first decision) or H.E.R.MCP makes the call itself.

#### `approvals_answer` stays request_id-bound

A hook row deliberately never carries a `request_id`: the id must come from the live request (`approvals_pending`,
or `chat_run_status` for an H.E.R.MCP run), and `approvals_answer` then answers exactly that request with the usual
scope rules — `once`, `session` (admin), `deny`, `always` (admin only, audited). An inbox row is a pointer to "go look
at approvals_pending", never an approval instruction. Answering through `approvals_answer` /
`chat_run_approval` additionally settles the matching row with surface `mcp` (or `mcp:<client label>`).

Notes: the same prompt re-fired is deduplicated for 300 s (identity = `session_key`+`pattern_key`+`command`+
`description`), a coalesced follower of an already-announced prompt stays quiet, and `HERMCP_INBOX_APPROVALS=0` turns
the hooks off. Because hook registration happens when the plugin loads, a running gateway picks the hooks up with its
next start; a CLI session gets them on its next start.

#### A run that ends cannot still be waiting

Teil 1 of the approval ledger: when a watched run reaches `completed`, `failed`, `interrupted`, `cancelled` or
`run_lost`, the watcher closes every still-waiting approval of that run as `expired` with the reason in the summary.
Before that, a `needs_approval` whose approval was answered elsewhere (or never asked again) hung forever. The same
holds for the first start after an upgrade: the one-time backfill closes legacy `needs_approval` rows whose run is
already over and folds legacy `approval_pending`/`approval_resolved` pairs into single rows (marked
`actor='hermcp:backfill'` in the protocol, idempotent, nothing deleted).

#### What the default view shows

`inbox_poll` defaults to **attention only**: approvals still `waiting`, `run_failed`, `run_lost`
that nothing settled yet, and runs waiting for an approval. Resolved approvals, the decision protocol, the raw hook
kinds, finished runs, restart interruptions and settled failures stay
out of the digest and out of the default poll; they remain reachable through

- `inbox_poll detail=true` / `inbox_list attention_only=false` for the full history,
- `inbox_poll`/`inbox_list` with `approval_key`, `run_id` or `session_key` for one approval, run or session,
- `approval_detail <approval_key>` for the row and its protocol.

The filter is exclusion-based, so an event from an external producer (a cron script, another agent) never disappears
from the slim default. An open approval stays visible until it is decided.

`inbox_attention` returns the same classification as named buckets (`waiting`, `attention`, `interrupted`, `settled`,
`history`) plus `counts`, and the Ledger page calls it instead of grouping events itself — one decision for page and
tools, asserted by `tests/test_attention_parity.py`. A settled failure is therefore not hidden: it leaves the attention
bucket and the counter and appears in `settled` with its reason and the run that took over.

#### Next iteration: fewer commands, three levels (recorded, not built)

Written down from the 2026-11-11 brief so the decision is not lost; **none of this exists yet** and no
tool signature changes for it now.

- **Three levels instead of many commands.** (1) *Is anything open for me?* — the default, one call.
  (2) *What exactly?* — one run, one approval, one session, named. (3) *History* — everything,
  explicitly asked for. Levels 1 and 2 are `inbox_poll` (the `ledger` digest is level 0) and the
  `approval_key` / `run_id` / `session_key` filters today; level 3 is `detail=true` / `inbox_list`.
- **The default level becomes a short list, not counts plus a second call.** The last 5–10 entries,
  open work first, then the most recent decisions. Length as a plugin option
  (`HERMCP_INBOX_DEFAULT_LIMIT`, sane range 5–10, invalid values fall back and are logged).
- **"Relevant noise" stays visible for a few minutes.** A decision just taken, a second attempt that
  lost, an interruption that was resumed: on the short list while it is fresh, gone by itself after a
  short window — never a second history that has to be maintained.

#### When a failed run stops needing attention

A `run_failed` is not a permanent alarm. It leaves the attention view — and only that view; `inbox_list` and
`inbox_poll detail=true` keep it, with the reason on the row (`settled_reason`, `settled_at`, `superseded_by`) —
when one of four things happened:

| route | rule | `settled_reason` |
|---|---|---|
| a later run of the same session (`session_id`) completed | the later run's result is the answer | `superseded_by_completed`, `superseded_by=<run_id>` |
| a later run of the same session also failed | the **newest** failure is the one that counts; the older one is history | `superseded_by_failure`, `superseded_by=<newest run_id>` |
| a later run of the same **client session** (`watches.client_session`, same key and profile) completed or failed | same rule, for runs whose gateway session id was minted from the run id (see below) | `superseded_by_completed` / `superseded_by_failure` |
| the consumer acknowledged it (`inbox_ack`) | read state is per consumer (`reads`), so one session's ack never hides the event from another | — (the row stays unsettled, it is just read) |

The client-session route exists because the gateway sets `session_id = body.session_id or run_id`
(`gateway/platforms/api_server_runs.py`): a client that names no session — Claude cloud, a script posting a
prompt — gets **one gateway session per run**, so a retry never shares a `session_id` with the run it replaces
and the session rule alone can never see the takeover. The client session H.E.R.MCP recorded with the watch is
then the only identity of the work stream. It is used only when the gateway session really was minted from the
run id, only for a run started later, and only with a terminal status (`completed`, `failed`, `lost`); a
running, queued, cancelled or restart-interrupted successor settles nothing. A failure whose run has neither a
real session nor a client session stays open — there is nothing to prove a takeover from, and H.E.R.MCP does not
guess.

Nothing is settled while the successor is still running (the failure stays visible until it is through), and a
cancelled successor does not settle anything: a cancelled run delivered no result. `run_lost` follows the same rule.
The check runs in the watcher on every tick that ends a run (`Inbox.settle_failures`, idempotent: only rows with
`settled_reason IS NULL` are touched), and once as a one-time backfill on start.

#### The attention window: one number, three readers

The failure part of the attention view is bounded: `run_failed` / `run_lost` count as attention for
`ATTENTION_WINDOW_H` (24 h). The Ledger page, the `ledger` digest's `failed_runs_24h` row and the default
`inbox_poll` use that
same window and the same classification, so a failure cannot be closed for one reader and unread for another.
Before that, the level-0 digest reported `unread: 7` next to `failed_runs_24h: 0` in the same payload: the
digest counted every unread failure since the consumer's first poll, the failure counter counted 24 h (#100).

Rows outside the window are not hidden silently — they are an `older_unread` count, together with the backlog
from before the consumer's first poll. `inbox_poll include_older=true`, `inbox_poll detail=true` and
`inbox_list` still deliver them. Only failures age out: a waiting approval is work at any age, and a producer's
own notice (`hermes_note`, `cron_report`, ...) stays until a consumer acks it. `datetime()` is used for the
comparison, so both timestamp forms in the ledger (`...Z` from the watcher, `+00:00` from hooks) compare
correctly, and a timestamp that cannot be parsed never hides a row.

Acknowledgement and settlement are independent on purpose: settlement says "the work is done by another run",
acknowledgement says "I have seen this". Both take the row out of the attention count of the consumer that asks;
neither deletes anything.

#### Restart artefacts vs real failures (and why `run_interrupted` exists)

The gateway itself distinguishes the cases in the run status, so H.E.R.MCP does not have to guess:

- `status: interrupted` + `error: "Gateway shutdown interrupted the run."` / `"The gateway restarted before this run
  settled."` — the run was stopped by a gateway/process shutdown, not by its own work. When it had already produced
  output, H.E.R.MCP emits `run_interrupted` (severity `warning`): its own class, out of the attention view, out of
  `failed_runs_24h`, visible in the history with the output length. Without output the row stays `run_failed`,
  because then the restart really did lose work.
- `status: failed` with `turn_exit_reason: max_iterations_reached(…)` — a real failure, even when the partial answer
  is long. A run that burned its iteration budget may have been cut mid-work (the interesting case) or finished and
  then run into the cap; the status carries no "the answer is complete" flag, so H.E.R.MCP does not invent one. Such a
  row is settled by a completed successor run of the same session, or by an acknowledgement.

Where the boundary is: `turn_exit_reason` and `output` are only known while the gateway retains the run. H.E.R.MCP reads
them from the status it already polls and stores nothing but the derived class — it does not re-derive a class later
from a status that may be gone.

**Live finding that shaped this (2026-11-11).** Two failed runs of one session were stuck in the attention view:
`run_2d2a…` (event 509) and `run_5506…` (event 512). Read from `runs_idempotency.db` and the gateway's own status:

| run | `status` | `interrupted` | `turn_exit_reason` | output |
|---|---|---|---|---|
| `run_2d2a…` | `failed` | `false` | `max_iterations_reached(90/90)` | a mid-work status report |
| `run_5506…` | `failed` | `false` | `max_iterations_reached(90/90)` | the complete final report |

So the assumption that 512 had been failed *by a restart* was wrong: the gateway recorded a genuine iteration-limit
failure, and `interrupted` was `false`. It could therefore not be classified as a restart artefact without guessing.
509 was settled by the generic rule (the later run of the same session also failed → the newest failure counted,
`superseded_by=run_5506…`); 512 was settled by a documented one-time operator backfill
(`settled_reason='operator_backfill_20261111: …'`), because the caller had consumed the delivered result. The open
gap, stated plainly: **a run that fails at the iteration cap after delivering its complete answer is
indistinguishable from one that was cut mid-work** — same status, same exit reason. A future core change that
distinguishes "cap hit after the final answer" would let H.E.R.MCP classify it automatically; until then it needs a
human (ack) or a completed successor.

Getting other Hermes completions in (documented, **not** wired by H.E.R.MCP): Hermes has two hook routes that
need a config change plus a gateway restart, so H.E.R.MCP leaves them alone. (1) Shell hook: a `hooks:` entry
in `config.yaml` for `on_session_end` runs a small script that reads the event JSON on stdin and POSTs
`{"source":"hermes","kind":"session_finished|session_failed","summary":…,"ref":<session_id>}` to `/inbox` with a
producer key (`completed`/`failed` are in the payload's `extra`). (2) The `hooks.outbound` webhook sends a
differently shaped, HMAC-signed body, so it cannot hit `/inbox` directly and would need a translating
relay. Kanban completions have their own `kanban_task_completed` plugin hook.

### Starting runs (chat_send)

`chat_send` does not wait for the agent. It starts the run and returns `{run_id, session_id, profile, status, watch,
request_key, start}` (plus `replayed: true` on a replay; with `wait_seconds` > 0 and a short run also `output` /
`error` / `approval`). The structure is the same in every case and `run_id` is always on the top level.

- **Time budget:** start request 10 s (one internal retry with the same Idempotency-Key), at most 5 s of start
  evidence (`start`), optional wait at most 20 s, whole call at most about 35 s, far below the server's 60 s limit
  (`HERMCP_CALL_TIMEOUT`).
- **`start_unconfirmed`:** the start got no usable answer (timeout, connection lost, HTTP 5xx, answer without
  `run_id`). The result carries `request_key`, `reason` and a `next` hint: check `chat_conversations` and
  `inbox_poll`; if nothing shows up, call `chat_send` again with the SAME `request_key` and the SAME message. A refusal
  with an HTTP 4xx (bad request, auth) is an error, not `start_unconfirmed`: no run exists.
- **Idempotency (verified against the gateway source, `gateway/platforms/api_server_runs.py` and
  `api_server_run_idempotency.py`):** the Idempotency-Key is `hermcp-` + sha256(key id, profile, request_key). The gateway
  scopes keys per (profile, API key) and stores a fingerprint of the request body (message + session_id); the same key with
  the same body replays the original run (HTTP 202, `replayed: true`, same `run_id`, also while it is still running), the
  same key with a different message or session_id is refused with HTTP 409 (`request_key_conflict` in H.E.R.MCP). Records are
  durable (SQLite in the Hermes home) and kept for 24 h. Limits: after 24 h, or after the gateway's API key changed, the
  same `request_key` starts a new run; a start the gateway refused before admitting the run does not consume the key.
- Anything after the POST (watch registration, status read) is guarded: an error there never hides the `run_id`.

#### Start evidence (`start`, issue [#158](https://github.com/HearthCore/hermcp/issues/158))

`status: running` alone is no proof that the agent works: the gateway sets it before any provider call, so a
provider error can surface after `chat_send` already answered. H.E.R.MCP therefore watches the run's own event stream
(`GET /v1/runs/{id}/events`, SSE, replays from the first retained event — read from the installed Hermes
`gateway/platforms/api_server_runs.py`) for at most 5 s and returns the first of:

| `start.state` | Evidence | Meaning for the caller |
|---|---|---|
| `started` | exact `tool.started`, `reasoning.available`, `message.interim`, `subagent.start`, or a `message.delta` that carries non-empty text | the agent is working; no need to check the start again |
| `failed` | `run.failed` / `run.interrupted` / `run.cancelled`, or the terminal status (`failed`, `interrupted`, `cancelled`, `stopped`, `error`) | `start.error` (as the gateway already redacted it) says why; a retry is the caller's decision. A cancelled or stopped run is a failure state, never `finished` |
| `waiting_for_approval` | `approval.request` / `clarify.request`, or the status | a person must answer (`chat_run_approval`); the prompt itself stays behind the `approvals` scope |
| `finished` | only `run.completed` (or the terminal `completed` status) | the run was quicker than the observation; `output` is there |
| `queued` | nothing, and a turn of the same session still runs/queues ahead | nothing to confirm yet, nothing to resend — **the observation is skipped** for a known queued-behind run |
| `not_confirmed` | no recognised activity in the window, or the stream is missing/truncated | accepted, do **not** resend; `chat_run_status` later. `start.evidence` says whether the stream answered |

- `not_confirmed` is not `start_unconfirmed`: the latter means the acceptance itself is unknown (no `run_id`).
- **Only exact, recognised events count.** Progress noise (`tool.completed`, `subagent.completed`,
  `run.running`/`queued`/`started`), an unknown or empty event name, a `message.delta` without text, or a frame
  whose `run_id` is another run never confirm a start — and their names are never echoed into the result.
- The stream carries agent output, tool previews and approval prompts, so `start.frame` is the **one** decisive
  frame, reduced to a fixed vocabulary: event name, `seq`, the tool **name** of a started tool, and the bounded
  redacted error/reason of a failure. Response text, tool arguments, previews and approval command/description
  never enter the result (the #159 permission filter decides on the approval view, as everywhere else).
- `start.served_model` / `start.served_provider` come only from the gateway's terminal `runtime`, which it publishes
  with the terminal event/status. Until then they are `null` with `start.served_model_known: false`; the requested
  `model`/`provider` are never echoed as the served ones (route ranking can pick another model).
- A non-zero `wait_seconds` keeps its meaning — wait for the *answer*: no stream is opened, `start.observed_seconds`
  is `0`, and the evidence comes from the status reads of the wait. `wait_seconds=0` (the schema default) still runs
  the bounded observation.
- The whole observation draws on one deadline (tool budget minus a reserve): the queue/admission time already
  spent is not added on top, the stream open and every status read use only the time that is left, and with no
  budget left no connection is opened at all. Closing the observation only detaches the subscriber — it never
  stops the run, and a stream that cannot be read fails closed to `not_confirmed`.

#### Model per run (`model`, `provider`, `model_options`)

`chat_send` takes three optional parameters that are passed 1:1 into the `POST /v1/runs` body, so one run can use a
different model without touching the global default, `config.yaml` or the profiles (H.E.R.MCP never creates profiles for this).

| Parameter | Meaning |
|---|---|
| `model` | model id for this run (1-200 characters, one line) |
| `provider` | provider id (`[A-Za-z0-9_.-]`, max 80), as listed by `providers_list` |
| `model_options` | only what Hermes decodes: `reasoning` `{enabled, effort}`, `reasoning_effort`, `service_tier`, `fast` |

`effort` is one of `none, minimal, low, medium, high, xhigh, max, ultra` (Hermes' own list, rev `83f882d7bab6`).
Anything else in `model_options` (`api_key`, `base_url`, headers, any transport or auth override, typos) is refused with
`invalid_arguments`, because Hermes would drop it silently and the caller would believe it was applied. Contradicting
pairs are refused as well (`reasoning` + `reasoning_effort`, `service_tier` + `fast`, `enabled: false` + an effort),
since Hermes would let one of them win unseen. Credentials always come from the profile's configured provider.

```json
{"message": "Fasse die Ergebnisse zusammen.", "provider": "example-provider", "model": "example-model",
 "model_options": {"reasoning": {"effort": "low"}}}
```

- **Without these parameters nothing changes:** the body stays `{input[, session_id]}`.
- **It is a request, not a guarantee.** Hermes ranks, from high to low: confirmed browser lock, a session's `/model`
  override, the model stored with the session, `model_routes` alias, the per-request provider/model, the global default.
  On an existing `session_id` the run may therefore use another model. `chat_send` adds a `route_note` then.
- **What really ran:** `chat_run_status` returns Hermes' `runtime` object unchanged: `runtime.provider` / `runtime.model`
  / `runtime.route_source` (`global`, `raw_request`, `model_routes`, `session`) are what served the run,
  `runtime.requested` is what was asked. The top-level `model` of a run is only the request-side value, so never use it to
  confirm the route. `chat_send` shows the asked route as `requested_route` and, when `wait_seconds` catches the finished
  run, also its `runtime`.
- **`mode=steer`** starts no run, so combined with any of the three parameters it is refused (`invalid_arguments`, nothing
  is sent). `mode=queue` and `mode=interrupt` start a run and accept them.
- **`dry_run`** shows `requested_route` and starts nothing; it validates like the real call.
- **Idempotency:** the three fields are part of the body the gateway fingerprints. A retry with the same `request_key` and
  the same route replays the original run; the same `request_key` with another `model`, `provider` or `model_options` (or
  adding or dropping them) is refused as `request_key_conflict` and never confirmed as a repeat. Use a new `request_key`
  for another model choice.

### Named chats (chat_named_chats and named_chat)

A *named chat* is a Hermes conversation whose **title is its identity** — Bot Mode's `Bot Chat` is the canonical one,
and every delivery door in Hermes (`hermes peer dm`, `bot_relay.deliver`, `hermes -p <bot> chat -c "Bot Chat"`) finds it
by that exact title. H.E.R.MCP adds no registry of its own: `chat_named_chats` and `chat_send named_chat` ask the profile's
own store the same question those doors ask (`get_by_title` / `resolve_by_title` in the storage interface,
`persistence/conversation/sessions.py`), through the in-process handle `sessions_*` already uses.

**What the native surface gives (verified against the installed Hermes, not assumed):**

| Question | Native answer |
|---|---|
| Stable identity | The exact title. `resolve_by_title("Bot Chat")` resolves the canonical chat **exactly** and never to a `Bot Chat #N` sibling; any other label prefers its newest numbered continuation, then the exact title. |
| The id a turn targets | The compression **tip** of the resolved row (`store.lineage.tip`). A reset or a compression moves the tip; the title stays. |
| Profile ownership | The lookup runs inside one profile's store (`profile_scope(home=<profile home>)`), so a chat of another profile is simply not found. |
| Rename | Any named chat can be retitled (`set_title`); the canonical `Bot Chat` cannot (`CanonicalTitleLocked`: its name is its identity). |
| Reset | A reset lineage shows as its untitled tip; the old title then resolves to nothing — it does not fall through to a numbered sibling. |
| Retirement | A deliberate archive releases the canonical title (`get_by_title` reads it as absent), so Hermes mints a fresh chat under the same name on the next delivery. A recoverable auto-archive stays visible. |
| Hidden | Bot Mode's canonical chats are hidden from listings; the exact-title lookup sees them, the plain listing does not. |

**The named chat is a logical target.** The row behind a label can change while H.E.R.MCP keeps running — a reset moves
the tip, a retirement plus a re-mint replaces the chat under the same name. So the label is resolved **fresh from the
store on every dispatch**; there is no startup map and no cached session id. The result is the concrete `session_id`
that was actually used, which is what an exact session-turn subscription needs: a subscription on the old id does not
silently follow a rebind, and the next `chat_send named_chat` picks the new one.

**Fails closed, before anything is sent:** an unknown label (`named_chat_not_found`), a label whose exact title no
longer resolves (renamed, reset away, deliberately archived), a chat of another profile, an unreadable store
(`named_chat_unavailable`), and `named_chat` together with `session_id` (`invalid_arguments`). An exact `session_id`
keeps meaning exactly that session: a retired chat is never swapped for its successor behind the caller's back.

### Steering, cancelling and replacing runs

Hermes 0.22.5 gives the api_server native control doors, and H.E.R.MCP uses exactly those (nothing is reimplemented):

| Native endpoint (`gateway/platforms/api_server_runs.py`) | Behaviour |
|---|---|
| `POST /v1/runs/{id}/steer {"input": text}` | injects text into the **running** agent at its next step, same `run_id`, no new run. Anything else is HTTP 409 `run_not_accepting_steer` |
| `POST /v1/runs/{id}/stop` | `queued` run: cancelled at once (`cancel_queued`, out of the session FIFO); `running` run: status `stopping`, then `cancelled`; a finished run answers with its unchanged status |

Turns of one session are a **FIFO** (`session_admissions` in the profile's `state.db`): one `started` row runs, the
`queued` rows wait in `seq` order. That is why a second `chat_send` on the same `session_id` queues instead of
interleaving. `interrupt` (replacing the running turn) exists natively only on the session **WebSocket** protocol, not
over HTTP with an API key — so `mode=interrupt` is "start the new run, then stop the one that runs": the new run is
already in the FIFO behind it and takes its place.

Tools (all write tools, all with `dry_run`, all bound to the key's profiles and to runs H.E.R.MCP watches for
restricted keys):

- `chat_run_steer` (`run_id`, `message`) — steer one known run. Refused with `run_not_running` for queued,
  `waiting_for_approval`, `stopping` or finished runs, with the hint what to do instead. Not idempotent: a retry
  injects the text twice.
- `chat_run_cancel` (`run_id`) — queued → `cancelled` at once; running → `stopping`, then `cancelled`; finished →
  `applied: false`. The watcher then reports `run_cancelled` with the run's `control` note in the summary.
- `chat_session_queue` (`session_id`) — the session's open turns in execution order: `position 0` runs now, `1` is
  next; API turns carry their `run_id`, turns from other doors (chat platforms, TUI, cron) are counted without one.
- `chat_send` gained `mode`: `queue` (default, as before), `steer` (feed the message into the running run of
  `session_id`), `interrupt` (start the new run, then stop the running one; the answer carries
  `interrupt.stopped_run_id` and `queued_ahead` when older turns run first).
- `runs_active` now carries `queue_position` (`0` = running now, `n` = n-th in line), `queue_length`, `queue_source`,
  and for controlled runs `steered` (accepted steer count) and `control`.

Queue positions come from the gateway's FIFO table (`state.db`, opened strictly read-only, `mode=ro`); when it cannot
be read (older Hermes, locked, no `state.db`) the fields fall back to the order of H.E.R.MCP's own watches and
`queue_source` says so. `run.steered` and `approval.responded` show up as activity labels (`steered (guidance
injected)`, `approval answered`) — never as inbox events.

## Workstreams (explicit roots, #169)

A workstream is an opt-in group that one key owns and that the caller names explicitly. It is the first slice of
the S3 foundation; it records membership and nothing else. No events are produced by this slice and nothing is
linked automatically by it. Later slices add both: the workstream event (S4) and inherited Kanban lineage (S5), see
[MCP Events contract](mcp-events-slices.md#workstream-updated-events-172-s4).

- Ledger: `workstreams` (`id`, owning `owner_key_id`, `expires_at`; idle expiry after 14 days, renewed by each
  admitted member) and `ws_nodes` (kind `run` or `card`, `ref`, `workstream_id`, `owner_key_id`, `profile` or
  `board`, `session_id`, `session_scope`). `(kind, ref)` is the primary key: a run or card belongs to one workstream
  for its whole life. Both tables are additive; the existing events, subscriptions and outbox are untouched.
- Start: `chat_send` and `kanban_create` take an optional `workstream` id (`^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$`).
  A new id creates it for the calling key; a known id of the same key is reused. An id owned by another key answers
  `forbidden` with the same text whether or not it exists. An idle-expired id answers `workstream_expired`.
  Refusals happen before any run starts or card is created, and nothing is written.
- `chat_send`: the run is linked only after the gateway admitted it (its `run_id`). A retry with the same
  `request_key` replays the same run and links it once. `start_unconfirmed` (no `run_id`) links nothing; retry with
  the same `request_key`. `mode=steer` is refused with a workstream because it starts no run.
- `session_scope`: `continued` when `session_id` (or `named_chat`) names an existing session, otherwise `new`. Sessions
  are never members and never exclusive; the admitted run carries the membership.
- `chat_send`: a reservation is written before the gateway is called (`ws_admissions`, keyed by the H.E.R.MCP request
  idempotency key, with a `run_id` that stays NULL until an answer is recorded). A binding happens only on an exact
  match, decided in one transaction (`ws_admit`):
  - fresh answer (not replayed): its `run_id` is recorded if the record is empty, or accepted if it already equals
    that run. A different recorded run answers `conflict` (`request_key_reused_run_differs`, the key was reused after
    the gateway forgot it): nothing new is bound.
  - replayed answer: bound only when the recorded `run_id` is exactly this run for this owner, profile and workstream.
    A NULL record (another caller is still in flight, or the earlier acceptance was unknown) or a different run answers
    `replayed_run_not_proven`: nothing is claimed. A reservation this call created and that stays NULL is released;
    one held by another caller is left alone.
  - a key reserved by another workstream, owner or profile answers `conflict` before the gateway is called.
  A same-stream retry links the same run once. `start_unconfirmed` (no `run_id`) keeps the reservation. A replayed
  answer whose acceptance was unknown to the caller stays unproven until a new `request_key` is used.
  `mode=steer` is refused with a workstream.
- Member identity is `(kind, scope, ref)`: a run's scope is its profile, a card's scope is its canonical board. The same
  run id under two profiles, or the same card id on two boards, are two members.
- `session_scope`: `continued` when `session_id` (or `named_chat`) names an existing session, otherwise `new`. Sessions
  are never members and never exclusive; the admitted run carries the membership.
- `kanban_create`: `workstream` cannot be combined with `idempotency_key`. The native create returns only the card id,
  not whether it made the card or returned an existing one, so a created-vs-existing claim cannot be proven. Such a
  call is refused with `invalid_arguments` before any write (no duplicate is possible, nothing is linked). Without an
  idempotency key the native create always inserts a new card, so the returned id is linked. No timestamp is read or
  compared. Unsupported case: a retry-safe create that also joins a workstream needs a native receipt that reports
  creation; none exists in the Hermes CLI today.
- Board: with `workstream`, the board is resolved before any write from the native `kanban boards list --json`. An
  explicit `board` must be a listed, non-archived slug; without one, the single board the list marks `is_current` is
  used and passed explicitly to the create. An unavailable list, an unknown slug, or no single current board refuses
  with `board_unresolved` and creates nothing.
- Response: `workstream` = `{id, session_scope, bound, run_id|card_id, new, reason?, note?}`. A failed link never
  hides the run or card id; read `bound` and `reason`. dry_run returns `workstream.exists`, `board` and `would_bind`,
  and writes nothing.
- Not in this slice: an umbrella event, descendant or lineage propagation, approval or terminal projection, and any
  read tool for workstreams (`ws_nodes` is read by the later slices).

