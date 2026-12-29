# Result contract of orchestration operations

`chat_send`, `chat_run_status`, `chat_run_steer` and `chat_run_cancel` answer with an additive `outcome` block
([#270](https://github.com/HearthCore/hermcp/issues/270)). It separates what Hermes accepted, what was seen to
run and how it ended. The existing fields (`status`, `start`, `watch`, `applied`, `next`) are unchanged. The
block is the same when the tool is called directly and through `hermes_call`; on a refused or unanswered call it
sits in the error object (`error.outcome`).

[← README](../README.md) · [docs index](../README.md#documentation)

---

## Fields

| Field | Values | Meaning |
|---|---|---|
| `contract` | `1` | Version of this block. It changes only when a field changes meaning or goes away. |
| `operation` | `run.start`, `run.status`, `run.steer`, `run.cancel`, `approval.answer`, `clarify.answer` | What was asked. |
| `target` | `profile`, `run_id`, `session_id`, `session_key`, `request_id`, `request_key` | Canonical identity; only what is known. |
| `admission` | `accepted`, `refused`, `unknown`, `none` | Did Hermes take the request this call is about? |
| `execution` | `not_confirmed`, `queued`, `running`, `waiting`, `stopping`, `ended`, `unknown` | What was seen of the run. `not_confirmed`: accepted, no activity seen. |
| `completion` | `pending`, `succeeded`, `failed`, `cancelled`, `unknown` | Observed end. Only `succeeded` is a success. |
| `effect` | `none`, `accepted`, `applied`, `unknown` | What this call changed. `accepted`: taken, not yet carried out. |
| `retry` | `safe`, `same_key`, `read_first`, `never` | For repeating this exact call. |
| `evidence` | `source` (`gateway_receipt`, `run_status`, `event_stream`, `none`), `observed_at`, `event?`, `state_updated_at?` | Where the claim comes from and how fresh it is. |
| `watch` | `state`: `registered`, `settled`, `not_registered`, `unknown`; `reason?` | Whether the inbox will report the run to this key. |
| `next` | `{tool, call, params}` or `null` | A next action this key is allowed to run; `call` is `direct` or `hermes_call`. It is a hint and grants nothing. |
| `next_blocked` | text | Why there is no next action although the run needs one. |

A `dry_run` plan carries no block: nothing was sent. hermcp never retries on its own because of this block.

## Examples

| Situation | admission | execution | completion | effect | retry | next |
|---|---|---|---|---|---|---|
| Sent, work seen | accepted | running | pending | accepted | same_key | `chat_run_status` |
| Sent, nothing seen yet | accepted | not_confirmed | pending | accepted | same_key | `chat_run_status` |
| Sent, behind another turn | accepted | queued | pending | accepted | same_key | `chat_run_status` |
| No usable answer to the send | unknown | unknown | unknown | unknown | read_first | `chat_conversations` |
| Status: finished | accepted | ended | succeeded | none | safe | none |
| Status: run unknown to the gateway | none | unknown | unknown | none | never | `inbox_poll` |
| Waiting, key without `approvals` | accepted | waiting | pending | none | safe | none, `next_blocked` |
| Steer taken | accepted | running | pending | accepted | never | `chat_run_status` |
| Cancel of a queued run | accepted | ended | cancelled | applied | safe | `chat_run_status` |
| Cancel of a running run | accepted | stopping | pending | accepted | safe | `chat_run_status` |
| Refused (bad request, other session's run, key conflict) | refused | unknown | unknown | none | never | depends |

## Capabilities

`gateway` reports what orchestration can rely on for one `profile` and this key:

```json
{"result_contract": 1, "hermcp": {"version": "0.2.6", "build": "d033ceffd36e"}, "transport": "ok",
 "profile": "default", "runs": "available", "run_watch": "available", "events": "disabled"}
```

| State | Meaning |
|---|---|
| `available` | Usable now. |
| `unavailable` | Should work but cannot now (profile not served, gateway not running, events without run watch). |
| `disabled` | Switched off in this installation (`HERMCP_INBOX_WATCHER`, `HERMCP_MCP_EVENTS`). |
| `restricted` | This key may not use it. |
| `unknown` | No trustworthy source (for example a stale `gateway_state.json`). |

`version` is the release number, `build` the commit of the installed checkout (`null` for a packaged install).
`events: available` does not mean a subscription exists or that anything was delivered.

## For follow-up work

`outcome.py` holds the shared pieces: `build`, `refused`, `from_status`, `step` and the vocabularies. New
operations use them; a value outside a vocabulary raises. Decision answers carry it too: `approval.answer`
(`approvals_answer`, `chat_run_approval`, under `outcome`) and `clarify.answer` (`clarify_answer`, under
`operation_outcome`, because its `outcome` field is older), see [open decisions](decisions.md). Kanban and config
tools do not carry the block yet.
