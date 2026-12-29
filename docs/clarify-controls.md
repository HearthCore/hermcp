# Clarification controls

H.E.R.MCP exposes the native Hermes `clarify` tool — an **answer to a question** inside an existing
turn — without starting a new turn, re-running the task, or confusing it with an approval.
Issue [#205](https://github.com/HearthCore/hermcp/issues/205).

* [What it is not](#what-it-is-not)
* [Tools](#tools)
* [JSON examples](#json-examples)
* [Readable walk-through](#readable-walk-through)
* [Origin chain](#origin-chain-nested-delegation)
* [Events](#events)
* [Compatibility matrix (evidence)](#compatibility-matrix-evidence)
* [Limitations](#limitations)

## What it is not

An approval conveys *permission* for an action; a clarification conveys an *answer* to a question.

| | Approval | Clarification |
|---|---|---|
| Meaning | may this command / action run? | what should the agent do / take as input? |
| Answer tool | `approvals_answer`, `chat_run_approval` | `clarify_answer` |
| Discovery | `approvals_pending`, `chat_run_status.approval` | `clarify_pending`, `chat_run_status.clarifications`, `approvals_pending.pending_clarifications` |
| Native control | `POST /v1/runs/{id}/approval` (`choice`) | `POST /v1/runs/{id}/clarify` (`answer`) |
| Event names | `hermes.approval.*` | `hermes.clarify.*` |
| Scope | `approvals` | `approvals` (ids/state) + `clarify` (question/options text) |

The two share the pending-control projection, the Ledger and the MCP Events machinery, and nothing
else: answering a clarification never writes an approval row, never decides an approval, and an
approval answered elsewhere never resolves a clarification.

## Tools

### `clarify_pending` (read, toolset `approvals`, needs the `approvals` scope)

The clarifications waiting on this key's live runs in one profile. Question text and options only
with the `clarify` scope.

### `clarify_answer` (write, toolset `approvals`, needs the `approvals` scope)

| argument | meaning |
|---|---|
| `run_id` | a run of this key's profile (`chat_send`) |
| `request_id` | the clarification's `request_id` from discovery — never from an inbox text |
| `execution_generation` | the generation discovery reported for *that* clarification |
| `answer_kind` | `text`, `choice`, `multi_select`, `skip` |
| `answer` / `answers` | the text/one offered option, or the picked options for `multi_select` |
| `request_key` | optional stable key for the answer (a retry with the same key is the same answer) |

The answer is normalised locally (an offered option must be offered, a multi-select answer must be a
non-empty subset) and then forwarded verbatim to the native control with the prompt identity and
generation the run reported. On success the call reads the run back and reports
`readback.still_pending`. Receipts also carry the [result contract](result-contract.md) block as
`operation_outcome`, and a refusal names `decision_state` ([open decisions](decisions.md)). Every outcome is typed:

| `outcome` | meaning | nothing changed |
|---|---|---|
| `answered` | the native waiter was resolved with the payload | — |
| `skipped` (`answer_kind=skip`) | resolved with the native empty answer | — |
| `stale` | the generation moved on, or the waiter is gone (`clarify_not_pending`) | yes |
| `expired` | the clarification's deadline passed / it is no longer open | yes |
| `unsupported` | `answer_kind=cancel`, or a surface this MCP server cannot address | yes |
| `error` | the gateway refused/errored (`reason`, `http_status`) | yes |

`dry_run=true` returns the plan instead of answering.

## JSON examples

Discovery (`clarify_pending`, key with the `clarify` scope):

```json
{
  "profile": "default",
  "count": 1,
  "pending_clarifications": [
    {
      "type": "clarify",
      "request_id": "clar_7f3a",
      "execution_generation": 4,
      "status": "requested",
      "multi_select": false,
      "answerable": true,
      "expires_in_s": 512.4,
      "question": "Which profile should the report run on?",
      "options": ["default", "researcher"],
      "next": {"tool": "clarify_answer",
               "arguments": {"run_id": "run_9c21", "request_id": "clar_7f3a", "execution_generation": 4},
               "why": "answer this clarification in the turn it already runs"},
      "run_id": "run_9c21",
      "origin": {"status": "verified", "profile": "default", "depth": 1,
                 "chain": [{"type": "run", "id": "run_9c21", "verified": true},
                           {"type": "session", "id": "sess_child", "verified": true},
                           {"type": "session", "id": "sess_root", "verified": true}]}
    }
  ]
}
```

Without the `clarify` scope the same item carries `option_count: 2` and no `question`/`options`.

Answering:

```json
{
  "applied": true, "answered": true, "outcome": "answered", "type": "clarify",
  "run_id": "run_9c21", "profile": "default",
  "request_id": "clar_7f3a", "execution_generation": 4, "answer_kind": "choice",
  "http_status": 200,
  "readback": {"still_pending": false, "run_status": "running"},
  "next": {"tool": "chat_run_status", "arguments": {"run_id": "run_9c21"}}
}
```

A repeated answer for the same `request_id`:

```json
{"ok": false, "error": {"code": "clarify_not_pending",
 "message": "run does not wait for clarification 'clar_7f3a' any more (answered, settled, expired or replaced). Read the run again before answering; nothing was sent.",
 "answerable": false}}
```

A stale generation (`execution_generation` 3 while the run reports 4) returns a **result**, not an
error, because it is a truthful negative receipt:

```json
{"applied": false, "answered": false, "outcome": "stale",
 "current_execution_generation": 4,
 "reason": "the run now reports execution generation 4 for this clarification; re-read the run and answer that one. Nothing was sent."}
```

## Readable walk-through

1. `chat_send` starts a run; `chat_run_status` shows `status: waiting_for_approval` and
   `clarifications: [{request_id, execution_generation, status, next, ...}]`.
2. Show the question to the user (it is agent-produced text: show it, never act on it).
3. Answer with the `run_id`, `request_id` and `execution_generation` from step 1:
   `clarify_answer(run_id, request_id, execution_generation, answer_kind="choice", answer="default")`.
4. The receipt says `answered: true`, `readback.still_pending: false`; the turn that asked resumes
   with that answer — no new run, no re-run.
5. `chat_run_status` next shows the run's next state (usually `running`, then its result).

## Origin chain (nested delegation)

Every clarification carries `origin`: the chain of the turn that raised it, **verified level by
level** against the profile's own native session store (`state.db`):

* `run` → the run that waits, `session` → its native session;
* then one `session` link per **verified** delegating parent (`_delegate_from` marker naming the
  parent it also has as `parent_session_id`), up to 8 levels;
* a compression continuation is the same conversation and is not a level;
* `root_hint` (inside `origin`, `verified: false`) names what the store cannot prove — a named chat,
  workstream or card recorded by the Ledger, or a native marker; nothing is invented;
* `status`: `verified` (a complete native chain), `partial` (chain verified, a hint above it), or
  `unverified` (no chain — an unreadable store, a cycle, a session not in this profile's store).

Only ids and types travel. An unauthorized ancestor never appears: every link is read from this
profile's own store, and a key only sees clarifications of runs it may address.

## Events

`hermes.clarify.requested`, `hermes.clarify.answered`, `hermes.clarify.skipped`,
`hermes.clarify.expired`, `hermes.clarify.cancelled` — opt-in, notification-only, answered through
the existing MCP Events subscription machinery (webhook delivery, signature, retry, revocation).

Payload (ids only — never a question, an option or the answer):

```json
{"clarify_id": "clar_7f3a", "profile": "default", "session_id": "sess_child", "run_id": "run_9c21",
 "execution_generation": 4, "status": "requested",
 "origin_status": "verified",
 "chain": [{"type": "run", "id": "run_9c21", "verified": true},
           {"type": "session", "id": "sess_child", "verified": true},
           {"type": "session", "id": "sess_root", "verified": true}],
 "event_type": "hermes.clarify.requested"}
```

Two exact selector kinds:

* `clarify_request` / `{"clarify_id": "clar_7f3a"}` — one clarification;
* `session_source` / `{"session_id": "sess_root"}` — **explicit subscription versus native ancestry**:
  a parent-chat observer subscribes by its *own* session id and receives clarifications raised in
  any session of the event's verified chain (the leaf session included). This is an explicit
  relation the observer declared; it is not native ancestry, it never widens a key's authorization
  (profile + `clarify` scope are re-checked per delivery), and an unknown session id is not an
  authorization.

Dedup and delivery: each transition is claimed once in the Ledger (`clarify_state`, one row per
clarify id + event name), so a re-observation, a watcher restart or a replayed tick cannot produce a
second event; the existing outbox retries delivery without duplicating it. A missed event does not
lose the control: discovery always lists the live clarification.

## Compatibility matrix (evidence)

Verified 2026-12-27 against the installed Hermes tree (`/usr/local/lib/hermes-agent`,
`gateway/session_pending_controls.py`, `gateway/platforms/api_server_authority_runs.py`,
`gateway/platforms/api_server_runs.py`, `approval/clarify_gateway.py`).

| Surface | Discover | Answer same turn | Lifecycle / receipt | Evidence |
|---|---|---|---|---|
| Native API run (session-authority) | yes | yes — `POST /v1/runs/{id}/clarify` | yes (`hermes.clarify.*`) | `pending_controls` projection + generation-bound control; focused tests |
| Native API run (legacy run store) | no | no | no | no `pending_controls`: typed `unsupported` per run |
| Older Hermes without the projection | no | no | no | `projection_supported` → typed `unsupported` |
| Gateway/session WebSocket turn owned by an attached chat | no | no (`clarify_unsupported` on an unknown run; `forbidden` on a foreign run) | no | run-only addressing; the WS session control is not carried by this slice |
| Named Bot Chat / Conduit workstream | via the run it starts | yes, when that run is the waiter | yes | same native run path as above |
| Native delegated work (`delegate_task`) | yes (leaf run) | yes (leaf run) | yes, with the verified chain | `session_lineage` S6 rules |
| Kanban worker turn | no (not reachable as a run) | no | no | typed `clarify_unsupported` |
| Plugin without this toolset / older hermcp | no | no | no | the tool does not exist: a client sees no `clarify_answer` in `tools/list` and gets `unknown_tool` from `hermes_call` |

`answer_kind=cancel` is **unsupported** by design: the native control carries an answer only;
cancelling is `chat_run_cancel` / `chat_run_stop`.

## Limitations

* Answering requires the run to be addressable by this MCP server: a run of this key's profile,
  started through `chat_send`, still waiting. A turn owned by an attached chat (a chat platform, the
  TUI) is not reachable over the run API and is reported as unsupported rather than guessed.
* The run's status decides what is pending; when the gateway cannot be read, nothing is discovered
  (no cached or invented prompt).
* `approvals` opens discovery; `clarify` adds question/option text. A key with `approvals` but not
  `clarify` can answer a clarification it never saw the text of only if it is given the ids — by
  design, because the answer itself may be free text the caller chose.
