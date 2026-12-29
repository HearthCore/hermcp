# Session inspection

`sessions_get` with `inspect=true` answers with the session's metadata plus an additive `inspection` block
([#269](https://github.com/HearthCore/hermcp/issues/269)): one view of one exact session, instead of several
lookups. It is read-only: it takes no control, claims nothing and starts no model turn.

[← README](../README.md) · [docs index](../README.md#documentation)

---

## Call

`sessions_get(profile, inspect=true, session_id=…)` or `sessions_get(profile, inspect=true, named_chat="Bot Chat")`.
Exactly one of the two. A named chat is resolved by its exact label; no other title matching exists.

## `inspection`

| Field | Content |
|---|---|
| `contract` | `1`. It changes only when a field changes meaning or goes away. |
| `profile` | The profile that was read. |
| `identity` | `state`: `verified`, `ambiguous`, `unverified` (with `reason`); `requested_session_id`; `root_session_id`, `current_session_id`, `compression_hops` (only when verified); `relationship`: `root`, `branch`, `delegate`, `reset`, `unknown`; `parent_session_id`, `named_chat`, `archived` when known. |
| `runs` | Section of active runs: `run_id`, `session_id`, `execution`, `completion`, `evidence.source` (`run_status`, `session_queue`, `watch_record`), `own`, `started_by`, `started_at`; `client_session` and `session` for the key's own runs (admin keys see them for all). A turn from another door has `run_id: null` and `origin`. `queue` counts running and waiting turns; `recently_ended` names watched runs that already ended. |
| `decisions` | Section of open run-bound decisions, see below. |
| `links` | Section of verified links to the key's own workstreams and their cards. A workstream is not a session. |
| `next` | `{read: […], act: […]}` of `{tool, call, params}`. `read` attaches without changing anything; `act` continues or controls and is an explicit choice. A step grants nothing. |

A section is `{state, items, reason?, truncated?}`:

| `state` | Meaning |
|---|---|
| `ok` | Read, with items. |
| `empty` | Read, nothing there. |
| `restricted` | This key may not read it. |
| `unknown` | No trustworthy source. Not the same as nothing. |

`execution` and `completion` use the vocabulary of the [result contract](result-contract.md).

## Bounds and limits

8 runs, 5 gateway status reads (15 s together), 10 decisions, 5 workstreams with 10 cards each. A cut section has
`truncated: true`.

- Runs are those hermcp watches plus the ones in the gateway's session queue. A watched run whose session is not
  yet proven is not attributed to a session.
- Decisions are run-bound only. Prompts of chat platforms or the TUI are listed by `approvals_pending`; while
  such a turn is open an empty decision list is reported as `unknown`.
- A restricted key sees no run id without a hermcp record, and no card ids in workstream links.

## Lookups saved

| Question | Before | With `inspect=true` |
|---|---|---|
| Where does this conversation continue, and is it idle? | `sessions_get`, `runs_active`, `chat_session_queue` | 1 |
| What is it waiting for? | plus `chat_run_status`, `approvals_pending`, `clarify_pending` | 1 |
| Find the Bot Chat and its state | plus `chat_named_chats` | 1 |

Reading the message, command or question text still takes the call named in `next`.

## Decision items

| Field | Content |
|---|---|
| `kind` | `approval` or `clarification` |
| `profile`, `run_id`, `session_id`, `request_id` | Exact identity |
| `execution_generation`, `status` | Clarifications only |
| `next` | The read that shows the text, or `null` when this key may not run it |

Items carry no command or question text. `inspection.decisions_of_run` builds them; other decision views
([#271](https://github.com/HearthCore/hermcp/issues/271)) use the same function and shape.

## Which session a run belongs to

The session queue outranks the gateway's run status, which outranks the proven native session of the watch or of its workstream binding, which
outranks the session id the run was requested with. A run that a native source places in another session is not
shown. A run that only the requested id ties to this session carries `session_confirmed: false`, and so do its
decisions. Such a run gets read steps only: no `act` step (steer, cancel) and no workstream link through it.
