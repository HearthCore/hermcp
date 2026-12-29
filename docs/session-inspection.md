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
| `runs` | Section of active runs: `run_id`, `session_id`, `execution`, `completion`, `evidence`, `own`, `started_by`, `started_at`; `client_session` and `session` for the key's own runs. `queue` counts the session's running and waiting turns from every door. |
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

## Decision items

| Field | Content |
|---|---|
| `kind` | `approval` or `clarification` |
| `profile`, `run_id`, `session_id`, `request_id` | Exact identity |
| `execution_generation`, `status` | Clarifications only |
| `next` | The read that shows the text, or `null` when this key may not run it |

Items carry no command or question text. `inspection.decisions_of_run` builds them; other decision views
([#271](https://github.com/HearthCore/hermcp/issues/271)) use the same function and shape.
