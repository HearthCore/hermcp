# H.E.R.MCP 0.2.9 — Manage Hermes and your projects with OpenAI Dots

**Let your Dot or another MCP agent run projects and manage your self-hosted Hermes installation from the conversation you already use.** Hermes does the work on your infrastructure. You control which profiles and tools the agent can access.

## Three ways to run a project

Imagine you are preparing a release. You can ask your Dot to use all three workflows in one conversation.

| Workflow | Try asking your Dot |
|---|---|
| **Named Bot Chats** keep an ongoing conversation with a specialist. Hermes resolves the current session by name each time. | “Pick up our release plan in the existing Release Bot chat. What did we leave open?” |
| **Separate sessions** give a focused task its own conversation, much like delegating to a subagent. | “Start a fresh Hermes session to review the migration plan. Give me the three biggest risks.” |
| **Native Hermes Kanban** keeps work visible across conversations. | “Create a card for each confirmed risk on our release board. Show me which cards are still blocked.” |

A fresh session has its own conversation history. Starting one does not automatically create a parent–child relationship in Hermes. Link the run and its related cards to a workstream to track them together.

### Get updates back in your Dot conversation

**Ask once and stay in the loop.** With [MCP Events](https://developers.openai.com/plugins/build/mcp-events) enabled, your OpenAI Dot can subscribe to supported updates across these workflows. When a run finishes, fails or needs an approval or clarification, your Dot can check the details with its existing permissions and bring the next step back to you.

![You and your Dot delegate work through H.E.R.MCP to Hermes. Signed updates return to your Dot for review.](https://raw.githubusercontent.com/HearthCore/hermcp/d0ad556754d944f33739a31eba2b010841d9e60f/docs/dot-feedback.svg)

Talk it through [on a live call](https://developers.openai.com/training/walkthroughs/dots/reach-your-dot), or catch up later in your Dot’s native task cards and Activity view where available. Each approval still requires a separate authorized decision.

> “Follow the migration review. Tell me if it fails, bring any questions or approval requests to me, and summarize the findings when it finishes.”

## Manage the installation from chat

Ask your agent to check gateway health, identify a repeatedly crashing plugin or inspect failed scheduled jobs. With the appropriate permissions, it can also change a schedule. Give a monitoring client read-only access and reserve changes for a separately scoped key.

## Changes since 0.2.0

OpenAI Dots compatibility and scoped MCP access shipped in 0.2.0. The releases since then made it easier to follow work after you hand it off.

- **See when a delegated worker needs you.** Workstream updates can surface failures and approval waits from verified workers beneath linked runs and Kanban cards. Supported clients can receive signed notifications. Other clients can query status.
- **Unblock work without handing over admin access.** Answer a clarification on the original run or route an eligible request to an authorized owner. Each approval requires its own decision.
- **Know what actually finished.** Run outcomes distinguish acceptance, execution and completion. Delivery diagnostics help you tell a missed notification from a stalled task.
- **Review work inside your client.** Clients with MCP Apps can display a read-only Workboard and Ledger card. Tool results remain available without those views.

## When a delegated task goes quiet

1. **Check the run.** Read `chat_run_status` and inspect `outcome` before retrying. An accepted request can still be waiting to execute.
2. **Find the blocker.** Inspect the linked session with `sessions_get` and `inspect=true`. If a worker needs input, use `clarify_pending` to find the question or `approvals_pending` to find a permission request. Check for unread runs before concluding that nothing is waiting.
3. **Check the return path.** For a supported subscription, `events_delivery_status` shows retries and abandoned deliveries. A callback accepting a notification confirms delivery to that endpoint. Read the underlying run to confirm the result.

[Run outcomes](https://github.com/HearthCore/hermcp/blob/v0.2.9/docs/result-contract.md) · [Session inspection](https://github.com/HearthCore/hermcp/blob/v0.2.9/docs/session-inspection.md) · [Open decisions](https://github.com/HearthCore/hermcp/blob/v0.2.9/docs/decisions.md) · [Event delivery](https://github.com/HearthCore/hermcp/blob/v0.2.9/docs/mcp-events-slices.md#delivery-health-and-recovery-267)

## Upgrading from an earlier 0.2 release

- **From 0.2.0**, review remote configuration writes and move stdio server setup to the local `hermes mcp add` command. Recreate subscriptions that use retired lifecycle event names. Review existing MCP servers, hooks, quick commands and cron jobs for unexpected entries.
- **From 0.2.0 or 0.2.1**, check custom service units against `HERMCP_OPS_UNITS`. Review automation that uses `tools_enable` or `secret_set` with a write key. Some operations now require admin access.
- **From 0.2.8**, keep existing keys and valid subscriptions. The WebApp preview is optional.

[Full comparison from 0.2.0 to 0.2.9](https://github.com/HearthCore/hermcp/compare/v0.2.0...v0.2.9) · [Detailed changelog](https://github.com/HearthCore/hermcp/blob/main/CHANGELOG.md)

## What changed in 0.2.9

### Fixed · Correct a rejected approval subscription

Previously, a client could receive only “unsupported event or arguments” when it sent the wrong identifiers. The error now lists both accepted alternatives for the flat `name` and `arguments` form. For example, when subscribing to `hermes.approval.decided`, choose one row.

| What you want to follow | Example `arguments` |
|---|---|
| One known approval | `{"approval_id":"req1"}` |
| Approvals in one session | `{"profile":"default","session_id":"sess1"}` |

Replace the examples with your own identifiers. A session ID alone is incomplete. Combining all three fields also fails. The fix changes the message only. Receiving an event never grants permission to decide an approval.

### New · Check connectivity from Hermes WebApp

With the dashboard plugin enabled, sign in with access to the primary profile and choose **Ledger preview → Refresh status**. The tab reports availability, the time window and whether the session registry is connected. Session details and sign-in stay in the standalone Ledger. [Preview setup and troubleshooting](https://github.com/HearthCore/hermcp/blob/main/docs/ledger.md#native-hermes-webapp-preview-bounded)

## Compatibility and verification

The integrated preview was tested in a native Hermes WebApp, including refusal of anonymous access. Desktop transport and a packaged production deployment were not verified. The preview does not provide single sign-on to the standalone Ledger.

[Architecture](https://github.com/HearthCore/hermcp/blob/main/docs/architecture.svg) · [Preview #290](https://github.com/HearthCore/hermcp/pull/290) · [Validation fix #289](https://github.com/HearthCore/hermcp/pull/289) · [Integration #291](https://github.com/HearthCore/hermcp/pull/291) · [All changes since 0.2.8](https://github.com/HearthCore/hermcp/compare/v0.2.8...v0.2.9)

## Release timeline

Dates are GitHub publication dates in UTC. The first release is included as a baseline.

| Released | Milestone | What changed for you |
|---|---|---|
| 24 Dec 2026 · [0.2.0](https://github.com/HearthCore/hermcp/releases/tag/v0.2.0) | **Delegate from your client** | Connect OpenAI Dots or another compatible MCP client with OAuth or a scoped key. Send work to Hermes and follow runs, sessions and direct workstream members through supported events. |
| 27 Dec · [0.2.1](https://github.com/HearthCore/hermcp/releases/tag/v0.2.1) | **Keep configuration changes within scope** | Remote MCP setup became HTTP-only. Command-running configuration was locked down. Operators gained durable gateway recovery and update notifications, and workstreams retained evidence linking a run to its session. |
| 27 Dec · [0.2.2](https://github.com/HearthCore/hermcp/releases/tag/v0.2.2) | **Unblock a waiting run** | Answer a clarification on the original run. Separately, an opt-in approval request lets an owner review a call that needs admin access. A clarification answer grants no approval. |
| 27 Dec · [0.2.3](https://github.com/HearthCore/hermcp/releases/tag/v0.2.3) | **Review decisions in the browser** | Owners gained optional Hermes OIDC sign-in and a dedicated `/approvals` page. The mapped key still needs explicit permission to decide requests. |
| 27 Dec · [0.2.4](https://github.com/HearthCore/hermcp/releases/tag/v0.2.4) | **See work in chat** | Clients with MCP Apps can display a read-only Workboard for ongoing work and a Ledger card for a quick summary. Other clients can still read the tool results. |
| 28 Dec · [0.2.5](https://github.com/HearthCore/hermcp/releases/tag/v0.2.5) | **Restore sign-in and speed up discovery** | Configured browser sign-in started working on both standalone pages. `tools_list` stopped launching the CLI on every request, and diagnostics learned to recognize a gateway-hosted dashboard. |
| 28 Dec · [0.2.6](https://github.com/HearthCore/hermcp/releases/tag/v0.2.6) | **Find the right tool and diagnose failures** | `hermes_guide` and MCP prompts help clients choose tools. Workboard gained health and failure information. Gateway checks flag repeated plugin crashes, and paused jobs no longer inflate failure counts. |
| 29 Dec · [0.2.7](https://github.com/HearthCore/hermcp/releases/tag/v0.2.7) | **Trace a task through delegation** | Run results distinguish acceptance, execution and completion. Workstreams surface verified worker failures and approval waits. You can inspect session context, list open decisions and check event delivery. Failed reads no longer look like an empty queue. |
| 1 Jan 2027 · [0.2.8](https://github.com/HearthCore/hermcp/releases/tag/v0.2.8) | **Understand session activity** | English and German labels explain when a session was active, where it started and which client was involved. |
| 2 Jan · [0.2.9](https://github.com/HearthCore/hermcp/releases/tag/v0.2.9) | **Correct subscription errors** | Approval subscription errors now spell out the accepted identifiers. An optional WebApp tab also checks the standalone Ledger connection. |
