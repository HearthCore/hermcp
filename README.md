# H.E.R.MCP — Manage Hermes and your projects with OpenAI Dots or other MCP agents

[![CI](https://github.com/HearthCore/hermcp/actions/workflows/ci.yml/badge.svg)](https://github.com/HearthCore/hermcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.2.9-green.svg)](CHANGELOG.md)

**H.E.R.MCP (Hermes Environment Remote MCP)** lets your Dot, Claude, Codex or another MCP agent manage your self-hosted Hermes installation and coordinate ongoing projects. You choose which profiles, tools and actions each client can use. Hermes runs the work on your infrastructure.

| When you want to… | Ask your agent to… |
|---|---|
| Continue a long-running conversation | Resume a **Named Bot Chat** by name so your specialist can pick up where you left off. |
| Get a second opinion | Start a **separate Hermes session** for a focused review and bring the findings back to your conversation. |
| Coordinate a project over time | Break a milestone into **native Hermes Kanban** cards and follow each card as work progresses. |
| Manage the installation | Check gateway health, inspect profiles and manage scheduled jobs within the permissions you grant. |

> **H.E.R.MCP 0.2.9.** [What you can do with your Dot](docs/release-notes-0.2.9.md#three-ways-to-run-a-project) · [Highlights since 0.2.0](docs/release-notes-0.2.9.md#changes-since-020) · [Upgrade guide](docs/release-notes-0.2.9.md#upgrading-from-an-earlier-02-release)

This independent community project has no affiliation with or endorsement from Nous Research or OpenAI.

<p align="center">
  <img src="docs/architecture.svg" alt="H.E.R.MCP architecture: client, optional TLS proxy, and self-hosted Hermes trust boundaries, scoped authorization, execution and native event return paths" width="900">
</p>

*Architecture: clients cross an optional HTTPS edge into the separately scoped H.E.R.MCP service. Bearer keys or OAuth (with optional Hermes OIDC sign-in) bind access to explicit permissions. Hermes remains the execution runtime; supported native events return through H.E.R.MCP to subscribed clients. The reverse proxy is not an authorization substitute.*

[Get started](#get-started) · [Connect an AI client](#connect-an-ai-client) · [Live collaboration](#live-collaboration) · [Documentation](#documentation) · [Release history](CHANGELOG.md)

## Why H.E.R.MCP?

Connect with a scoped key or OAuth. A read-only client can inspect the profiles you allow. A project coordinator can dispatch work if you grant the corresponding tools. Neither needs direct shell access.

| What you want to do | How H.E.R.MCP helps |
|---|---|
| Stay informed without constant polling | Start with the compact `ledger` digest; receive supported native events or query status on demand. |
| Keep control of access | Use scoped keys or OAuth, optional Hermes OIDC sign-in, explicit approval permissions and auditable results. |
| Avoid a huge initial tool catalog | Discover and describe the relevant tools only when needed. |

H.E.R.MCP is independently hosted alongside Hermes. Its authorization boundary stays in the service, even behind an HTTPS reverse proxy. See [deployment](docs/deployment.md), [key permissions](docs/keys-and-scopes.md) and [native events](docs/mcp-events-slices.md) for the details.

The canonical product name is **H.E.R.MCP**; technical identifiers such as the repository, plugin, service and CLI remain lowercase `hermcp`.

## Live collaboration

H.E.R.MCP is a provider-independent collaboration layer between humans, conversational assistants and self-hosted Hermes agents. You can interact through a ChatGPT Dot, a Claude-based voice or chat assistant, another MCP-compatible agent, or even a separate Hermes installation connected as an MCP client.

```mermaid
flowchart LR
    H["Human"]
    H <--> D["OpenAI Dots"]
    H <--> C["Claude.ai Voice"]
    H <--> A["Other MCP agents<br/>Hermes · Codex · others"]
    D <--> M["H.E.R.MCP<br/>Scoped requests & results"]
    C <--> M
    A <--> M
    M <--> L["Ledger & Status"]
    M <--> W["Workstreams"]
    W --> B["Bot Chats"]
    W --> R["Runs & Sessions"]
    W --> J["Cron Jobs"]
    W --> K["Kanban"]
    B --> P["Approvals"]
    R --> P
    B -.-> E["Native Events<br/>Return Route via H.E.R.MCP"]
    R -.-> E
    J -.-> E
    K -.-> E
    P -.-> E
    E -.-> D
```

The workstream grouping illustrates the collaboration model, not a claim that every work type is already a native workstream member. Dotted lines indicate the event return path where the event type and receiving client are supported. Cron-event live acceptance and further workstream lineage remain in progress. Approvals arise during execution and require an independently authorized decision.

A human can collaborate with an assistant in a live conversation while the assistant coordinates work through H.E.R.MCP. The assistant can also continue coordinating independently within its authorization, or an external agent can initiate an authorized request without an active human conversation. Hermes remains the execution environment; voice and conversational interfaces are supplied by the participating clients.

For example, a ChatGPT Dot might delegate a read-only incident investigation to a Hermes specialist, continue the conversation with its human, and receive a supported event when the work settles. A different MCP agent can use the same scoped dispatch, status and result interfaces. Events can resume work only when the receiving client supports the relevant extension; standard MCP reads and polling remain available. An event does not grant permission to execute a new action.

| Capability | What it means in practice |
|---|---|
| Native run and session-turn events | Exact identities, bounded durable delivery, renewal and unsubscribe. See [events](docs/mcp-events-slices.md). |
| Approvals | A waiting request and its decision history are tracked; only an authorized key can read or decide as scoped. See [approvals](docs/approvals.md). |
| Kanban | Read, create, specify or decompose tasks; receive exact card updates; inspect bounded attachment metadata and text. |
| Bot chats (named chats) | Reuse the native chat by name; the actual current session is resolved on each dispatch. |
| Workstreams | Group explicitly linked runs and cards, subscribe to direct-member updates, and inherit verified native Kanban lineage. |
| Status | `ledger` and `gateway` provide compact summaries; detailed read paths are available on demand. |

**Current boundary:** workstream session-lineage foundations are present, but complete delegated-session continuity remains an open enhancement ([#177](https://github.com/HearthCore/hermcp/issues/177)). Dot audio inside Hermes is a separate proposed project ([#180](https://github.com/HearthCore/hermcp/issues/180)); the live call in the ChatGPT app is not a feature supplied by H.E.R.MCP.

## Get started

Start with **[local CLI setup](#1-local-cli-setup)** and **[choose your key permissions](#2-choose-your-key-permissions)**. For remote connectors, follow **[reverse proxy setup](#3-remote-access-on-your-existing-hermes-hostname)**. Prefer an assistant to guide you? Use **[agent-guided setup](#4-agent-guided-setup)**.

### 1. Local CLI setup

**Requirements:** a working Linux Hermes Agent installation with its own supported Python environment and the dependencies shipped by Hermes (including Starlette, Uvicorn and MCP). The project has historically documented Python 3.11+; the current CI uses upstream Hermes' supported Python 3.14 environment. Do not install a second Hermes runtime.

Run as the account that owns the existing Hermes installation:

```bash
git clone https://github.com/HearthCore/hermcp.git ~/.hermes/plugins/hermcp
cd ~/.hermes/plugins/hermcp
hermes plugins enable hermcp
hermes hermcp --help

# Inspect the systemd units before installing them.
hermes hermcp install-service --dry-run

# Run with the rights needed for your chosen systemd manager.
hermes hermcp install-service
systemctl enable --now hermcp

# First connector key: deliberately read-only and profile-bound.
hermes hermcp keys create --name example-readonly --access read \
  --toolsets status,sessions --profiles default
hermes hermcp keys list
hermes hermcp doctor
curl -i http://127.0.0.1:9230/health
```

The cloned directory must be named `hermcp`. On a loopback-only setup, a runtime `.env` is optional. The first key is displayed once; store it privately, never in the README or a conversation.

**What to expect (illustrative, not captured production output):**

| Command | Successful result |
|---|---|
| `keys create` | A newly issued `hmcp_<id>_<secret>` — copy securely, once. |
| `keys list` | The key's ID/name, access and allowed toolsets/profiles; not the secret. |
| `doctor` | Installation checks; investigate any hard failures before continuing. |
| `curl -i …/health` | HTTP 200 when the service is responding. |

Local endpoint: `http://127.0.0.1:9230/mcp`. The client must be able to reach it; a hosted client cannot access your host's loopback directly. Run `hermes hermcp selftest --skip-slow` for the documented read-only consistency checks.

The gateway's own approval bridge may require an owner-authorized gateway restart after enabling the plugin. Read the [full installation guide](docs/install.md) for user/system service managers, custom paths, auto-restart, migrations and rollback.

### 2. Choose your key permissions

Give every connected client its own scoped key. Choose the permissions for its actual job rather than granting global admin access by default.

#### Example: Project Orchestrator

An assistant coordinating development (e.g. a Dot, Claude or another MCP agent) needs to talk to Hermes specialists, dispatch and track tasks, inspect results and handle authorized approvals. It does not need to administer the host or modify credentials.

| Toolsets | Purpose |
|---|---|
| `status`, `profiles` | Understand current work and find available agents. |
| `chat`, `sessions` | Delegate to specialists, reuse Bot Chats and read results. |
| `kanban`, `inbox` | Coordinate tasks, follow progress and receive feedback. |
| `approvals` | Discover and handle authorized approval requests. |

```bash
hermes hermcp keys create --name project-orchestrator --access write \
  --profiles '*' \
  --toolsets status,profiles,chat,sessions,kanban,inbox,approvals \
  --approvals --deny-tools profiles_describe,sessions_archive
```

This example deliberately allows all profiles for cross-agent coordination and native Kanban triage. Narrow the profile scope for smaller teams; some global operations then become unavailable. The deny-list blocks selected profile/session modifications. No admin, secret-writing, dangerous-action, inbox-push or permanent-approval opt-ins are granted.

<details>
<summary><strong>When would an orchestrator need more toolsets?</strong></summary>

| Additional toolsets | When to consider them |
|---|---|
| `cron` | Scheduling, monitoring and operating routine jobs. Write scope also permits job changes; grant this only when needed. |
| `plugins`, `mcp`, `skills`, `tools`, `config` | Maintaining the Hermes installation and its integrations, rather than coordinating project work. |
| `ops`, `models`, `providers`, `config` | Infrastructure troubleshooting, model routing and gateway/provider management. Some operations require admin. |
| `admin`, `memory` | Specific key/audit administration or memory management mandates, not a normal orchestrator requirement. |

Delegation uses the chat and Kanban tools, not a separate delegation toolset. Choose additional access deliberately and use explicit denials for individual tools when a toolset is too broad. External services such as a Git hosting provider still require their own authorized connections.

</details>

#### Other key profile ideas

| Key profile | Access | Scope |
|---|---|---|
| **Global admin** | Admin | All agents and toolsets; trusted owners only |
| **Read-only monitoring** | Read | Status, sessions, cron and Kanban; expires after 30 days |
| **Specific agent** | Write | One agent's chat, Kanban, sessions and status |

<details>
<summary><strong>CLI examples for these profiles</strong></summary>

```bash
# Global administrator
hermes hermcp keys create --name owner-admin --access admin \
  --profiles '*' --toolsets '*'

# Read-only monitoring
hermes hermcp keys create --name monitoring --access read \
  --toolsets status,sessions,cron,kanban --expires 30d

# One strictly bound agent (replace researcher with your agent)
hermes hermcp keys create --name researcher-assistant --access write \
  --profile researcher --toolsets chat,kanban,sessions,status
```

</details>

#### Customize and manage any key

| Option | Controls |
|---|---|
| `--access` | `read` / `write` / `admin` |
| `--profile` / `--profiles` | One strictly bound agent / allowed agent list |
| `--toolsets` | Allowed toolsets; omitted toolsets are excluded |
| `--deny-tools` | Explicitly blocked individual tools (overrides the allowlist) |
| `--expires` | Optional expiry, e.g. `30d` |

> Even global admin does not automatically grant approval access, secret writes, dangerous actions, inbox event injection or permanent approval decisions. These require explicit opt-ins; permanent decisions also require admin access. OAuth inherits the selected key's scopes.

<details>
<summary><strong>Optional privileges and managing existing keys</strong></summary>

| Flag | Additional permission |
|---|---|
| `--approvals` | Scoped approval access; the access tier controls decisions |
| `--secrets-write` | Write-only secret tools |
| `--allow-dangerous` | Explicitly sensitive or irreversible tools |
| `--inbox-push` | Deliver events into the inbox |
| `--approvals-always` | Permanent approval decisions; requires admin |

```bash
hermes hermcp keys list
hermes hermcp keys show project-orchestrator
hermes hermcp keys scopes project-orchestrator \
  --access read --toolsets status,sessions --no-approvals
hermes hermcp keys policy
```

Scope changes keep the existing token valid. Lists passed to `keys scopes` replace their respective previous lists. Check effective scopes before connecting; rotate or revoke credentials when needed.

</details>

[Full key and scope reference](docs/keys-and-scopes.md) · [Profile-bound policy](docs/profile-bound-keys.md) · [CLI reference](docs/cli.md)

### 3. Remote access on your existing Hermes hostname

For a private OpenAI connection, follow the [Secure MCP Tunnel guide](docs/openai-setup.md) instead of publishing the MCP route.

Use your existing trusted HTTPS reverse proxy. Where you already publish Hermes Webapp, **prefer the same hostname** with a separate path-routed MCP backend. You do not need a new domain or a second Hermes instance.

```mermaid
flowchart LR
    Client["MCP client"] --> Edge["https://hermes.example.com"]
    Edge -->|"/mcp + OAuth routes"| H["H.E.R.MCP :9230"]
    Edge -->|"/ and Webapp routes"| W["Hermes Webapp"]
    H --> G["Existing Hermes gateway"]
```

In `~/.hermes/plugins/hermcp/.env` (mode 0600), adapt the following values to your setup:

```dotenv
HERMCP_PUBLIC_URL=https://hermes.example.com/mcp
HERMCP_ALLOWED_HOSTS=hermes.example.com,127.0.0.1,localhost
HERMCP_HOST=127.0.0.1
HERMCP_PORT=9230
HERMCP_TRUSTED_PROXIES=<exact-trusted-proxy-IP>
```

The proxy must be able to reach the listener (same host or a secure/private route; adapt the bind address only when necessary). Route `/mcp` and, for OAuth, `/.well-known`, `/authorize`, `/token`, `/revoke` and optional `/register` to H.E.R.MCP. Keep other Webapp paths unchanged. Preserve Host, scheme and authorization headers; trust only the actual proxy and keep H.E.R.MCP authentication active. Avoid an interactive proxy login on the MCP protocol routes that would intercept the connector's OAuth or bearer request. Expose the optional Ledger only with its intended access protection.

Use `HERMCP_OAUTH_DCR=1` only if registration is needed; OIDC remains optional and separately configured. The [deployment guide](docs/deployment.md) explains path routing, TLS, trusted proxies and verification, with a Pangolin/Traefik example. [OAuth/OIDC configuration](docs/oauth.md) covers exact callbacks and identity mapping.

### 4. Agent-guided setup

Use the bundled [setup skill](skills/setup/SKILL.md) as `hermcp:setup` from a Hermes installation with the plugin enabled, or read the same file directly from any source checkout before installation. The agent can discover and guide setup on a separate authorized target host. On older Hermes versions without plugin skill registration, the file remains available directly.

Start an interactive agent from your source checkout (adjust the path and choose your installed CLI):

```bash
cd ~/.hermes/plugins/hermcp  # or your own source checkout
PROMPT='Read skills/setup/SKILL.md and guide me through a secure H.E.R.MCP setup.'

codex "$PROMPT"               # or choose one of the alternatives below
# claude "$PROMPT"
# hermes chat -q "$PROMPT"
# Already installed and enabled in Hermes:
# hermes chat --skills hermcp:setup -q "$PROMPT"
```

[Codex CLI](https://developers.openai.com/codex/cli/reference) · [Claude Code CLI](https://code.claude.com/docs/en/cli-reference) · [Hermes CLI](https://github.com/NousResearch/hermes-agent/blob/main/hermes_cli/_parser.py)

For a more detailed starting brief, expand and copy the prompt below:

<details>
<summary><h4 align="center">Copy the agent-guided installation prompt</h4></summary>

```text
Install and configure H.E.R.MCP from https://github.com/HearthCore/hermcp on my existing Hermes Agent installation.

Load hermcp:setup if installed, or read skills/setup/SKILL.md directly from the source checkout.

Follow its linked operational documentation.

Discover the actual Hermes home, virtualenv, service manager, gateway and reverse proxy; do not assume paths or replace working services.

Guide me through the installation and help me choose a least-privilege first key for my intended agents and toolsets (start read-only if unsure), show commands that print credentials for me to run privately, and verify health and a real scoped MCP connection.

If remote access is requested, prefer a path-routed /mcp endpoint on the existing Hermes HTTPS hostname, with required OAuth routes, trusted proxy configuration and no exposure of unrelated services.

Ask before changing live proxy rules, permissions, restarting the gateway or enabling optional OAuth/OIDC features.

Provide a concise verified handover and rollback steps.

Do not log or publish secrets.
```

</details>

[Setup skill](skills/setup/SKILL.md) · [Extended reference](docs/README-extended.md) · [Development agent instructions](AGENTS.md)

## Connect an AI client

**OpenAI Dots and Codex** · [Connect with your existing HTTPS proxy or OpenAI Secure MCP Tunnel](docs/openai-setup.md). The guide enables Dot updates by default and includes an opt-out for on-demand use. Choose Pangolin, Cloudflare Tunnel, Caddy or another proxy.

The server runs Streamable HTTP MCP at `/mcp`. Use a securely published URL such as `https://mcp.example.com/mcp`, or `http://127.0.0.1:9230/mcp` locally.

| Client / use case | Connection |
|---|---|
| ChatGPT private connector or Dot | OAuth 2.1 using supported MCP connector setup. Optional Dynamic Client Registration (DCR) and OIDC sign-in as described below. Native MCP Events when supported by the client. |
| Claude.ai / Claude Desktop | OAuth connector or supported bearer configuration; see the integration guide. |
| Codex / Cursor / scripts | Streamable HTTP with a scoped bearer key, or supported OAuth client flow. |
| Claude Code | [Optional SessionStart plugin](claude-plugin/README.md) that reads the compact Ledger context. |

**Three distinct authentication concepts**

1. **Bearer key:** a scoped H.E.R.MCP key sent in the Authorization header.
2. **OAuth 2.1:** authorization-code flow with PKCE and consent; optional dynamic registration, refresh and revocation. A connector inherits a scoped H.E.R.MCP key, not administrator rights.
3. **Optional OIDC sign-in:** use the configured native Hermes self-hosted identity provider during the connector consent flow. Verified issuer/subject identities are explicitly mapped to an existing scoped key. OIDC is not itself an MCP bearer token, and the old key-paste consent and direct bearer paths still work.

[OAuth / DCR / OIDC setup](docs/oauth.md) · [Key policy and scopes](docs/keys-and-scopes.md) · [Reverse proxy](docs/deployment.md)

## Tool surface and security

> <!-- tool-counts:readme-status -->
> Today's catalog is **155 tools** — 150 in 18 toolsets plus 5 meta tools — of which
> **48 are advertised in `tools/list`** (a key sees only what its scopes and opt-in flags allow);
> the rest is reachable through `hermes_search_tools` → `hermes_describe_tool` → `hermes_call`.
> <!-- /tool-counts:readme-status -->

| Catalog | Discovery |
|---|---|
| <!-- tool-counts:readme-features-tools -->155 tools, 18 toolsets<!-- /tool-counts:readme-features-tools --> | <!-- tool-counts:readme-features-advertised -->48 advertised<!-- /tool-counts:readme-features-advertised --> directly; the rest through scoped discovery. |

<!-- tool-counts:readme-surface -->
**155 tools — 150 in 18 toolsets plus 5 meta tools — of which 48 are advertised directly.**
<!-- /tool-counts:readme-surface -->

The recommended workflow starts with `ledger`, then follows the suggested next tool. Use `hermes_search_tools` → `hermes_describe_tool` → `hermes_call` for capabilities not advertised directly. The live key's authorization, not the global catalog count, is the ceiling.

- Scope access by profile, toolset, read/write/admin tier and explicit sensitive permissions.
- Use dry runs where applicable before a mutation and read back its actual result. An accepted run is not proof of a started run.
- Per-key budgets, centralized redaction and audit records apply across the relevant surfaces.
- Only explicitly trusted reverse proxies may supply forwarding headers. Keep secrets out of logs, Git and connector prompts.
- A broad admin key is effectively privileged infrastructure access. Treat it accordingly.

[Tool surface](docs/tool-surface.md) · [Full schema catalog](docs/tools.html) · [Profile-bound keys](docs/profile-bound-keys.md) · [Security policy](SECURITY.md)

## Documentation

Start with the guide that fits what you need.

| I want to… | Read |
|---|---|
| Install, upgrade or operate the server | [Installation](docs/install.md) · [CLI](docs/cli.md) · [Deployment](docs/deployment.md) |
| Connect a client safely | [OAuth / OIDC](docs/oauth.md) · [Keys and scopes](docs/keys-and-scopes.md) |
| Work with agents, sessions and Kanban | [Inbox and runs](docs/inbox-and-runs.md) · [Result contract](docs/result-contract.md) · [Session inspection](docs/session-inspection.md) · [Open decisions](docs/decisions.md) · [Client sessions](docs/client-sessions.md) · [Approvals](docs/approvals.md) · [Clarification controls](docs/clarify-controls.md) · [Ledger card](docs/ledger-card.md) · [Workboard](docs/workboard.md) |
| Subscribe to native events | [MCP Events contract](docs/mcp-events-slices.md) · [Inbox and runs](docs/inbox-and-runs.md) |
| Understand the Ledger | [Choose a view](#which-ledger-view-should-i-use) · [Ledger digest](docs/tool-surface.md) · [Preview troubleshooting](docs/ledger.md#native-hermes-webapp-preview-bounded) |
| Discover exact tools | [Tool surface](docs/tool-surface.md) · [Schemas](docs/tools.html) |
| Find every technical detail | [Extended README and documentation index](docs/README-extended.md) |
| Develop and contribute | [Development](docs/development.md) · [Design contract](docs/DESIGN.md) · [Contributing](CONTRIBUTING.md) |

## Upgrading from 0.1.x

The status interface is smaller: `hermes_status` is replaced by `ledger`; `hermes_health`, `status_gateway` and `status_version` are replaced by `gateway` ([#152](https://github.com/HearthCore/hermcp/issues/152), [#153](https://github.com/HearthCore/hermcp/issues/153)). There are no aliases. Update callers, re-check explicit denies and refresh the client's tool discovery; existing key scopes and OAuth authorization remain separate from the advertised surface. Review the [deployment and rollback guide](docs/deployment.md) before upgrading an existing installation. No gateway restart should be taken for granted.

## Roadmap

- [x] Scoped access, audit and <!-- tool-counts:readme-roadmap -->150 tools across 18 toolsets<!-- /tool-counts:readme-roadmap -->
- [x] Native MCP Events, OAuth/DCR and optional Hermes OIDC, named-chat routing
- [x] Compact Ledger and Gateway summaries; workstream foundations and text attachments
- [ ] Complete session/delegation continuity and remaining tool-surface streamlining ([#177](https://github.com/HearthCore/hermcp/issues/177), [#151](https://github.com/HearthCore/hermcp/issues/151))
- [ ] Further image-attachment and group-chat exploration ([#178](https://github.com/HearthCore/hermcp/issues/178), [#147](https://github.com/HearthCore/hermcp/issues/147))
- [ ] Dot Voice Panel feasibility first ([#180](https://github.com/HearthCore/hermcp/issues/180))

See the [changelog](CHANGELOG.md) for shipped features and fixes.

## Experimental UI & extras

### Which Ledger view should I use?

| I want to… | Open |
|---|---|
| Find out what needs attention in any MCP client | The scoped `ledger` text digest. No browser setup required. |
| See a visual summary in a client with MCP Apps | The [Ledger card](docs/ledger-card.md) for the digest or [Workboard](docs/workboard.md) for work in progress. Both are read-only and respect key permissions. |
| Check whether Hermes WebApp can reach the Ledger | [Ledger preview](docs/ledger.md#native-hermes-webapp-preview-bounded) → **Refresh status**. The optional tab shows connection facts only. |
| Inspect session history, runs or cron jobs in a browser | The [standalone Ledger](#ledger-web-ui-optional-experimental) with its own access settings. |

The native preview cannot sign you into the standalone Ledger. A notification never authorizes an action. Each [approval decision](docs/approvals.md) requires separate permission.

### Ledger web UI (optional, experimental)

The underlying Ledger and its MCP tools are part of H.E.R.MCP's core collaboration surface. The **separate browser-based Ledger UI** is an older optional preview, not a production-ready frontend or a prerequisite for using H.E.R.MCP.

<details>
<summary><strong>Explore the existing Ledger UI preview</strong></summary>

The read-only page provides a visual overview of work, sessions, runs, cron executions, approvals and gateway status.

![Existing Ledger overview showing gateway, sessions and open work](docs/img/ledger-start.png)

![Existing Ledger session detail view](docs/img/ledger-session.png)

![Existing Ledger detail pop-up](docs/img/ledger-popup.png)

These screenshots show the existing UI, not a redesigned or production-ready interface. If you enable it, protect access and expose it only to the intended audience. [Ledger UI configuration and limitations](docs/ledger.md).

</details>

The WebApp preview was exercised with authenticated requests. Desktop transport remains unverified. [Integration status](docs/native-ledger-bridge.md)

## Contributing and license

[Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Report vulnerabilities privately](SECURITY.md)

MIT — [LICENSE](LICENSE).
