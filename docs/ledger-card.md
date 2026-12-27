# Ledger card (MCP Apps)

Clients that support [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview), the `io.modelcontextprotocol/ui` extension, show a card next to a `ledger` call. Every other client gets the same text digest as before. There is nothing to configure.

## What the card shows

| Part | Source | Who sees it |
|---|---|---|
| Verdict and counts | the `ledger` digest | every key that may call `ledger` |
| Running runs | `runs_active`, called by the card | as that tool allows |
| Agent commands waiting | `approvals_pending`, called by the card, at most 6 profiles | keys with `approvals` |
| Refused calls waiting for the owner | `_meta` of the `ledger` result | the same requests `/approvals` would list for that key |
| Button to the approvals page | `_meta` of the `ledger` result | needs `HERMCP_APPROVAL_REQUESTS=1` and `HERMCP_PUBLIC_URL` |

The card cannot decide anything. A click in a card travels over the same connection and the same key as the agent's calls, so hermcp cannot tell the two apart. The button asks the client to open `/approvals` (the older `/ledger/approvals` redirects there), where the owner signs in.

The card loads nothing from the network, so it declares no content security policy exceptions. It renders all data as text.

## How it is wired

- `tools/list`: `ledger` carries `_meta.ui.resourceUri` = `ui://hermcp/ledger.html`.
- `resources/list` and `resources/read` serve that one static page (`ledger_assets/card.html`, MIME type `text/html;profile=mcp-app`).
- The page speaks the specification's `ui/*` JSON-RPC over `postMessage` (version 2026-01-26), without an SDK or a build step.

## Clients

"Documented" means the vendor or the MCP project says the client renders MCP Apps. It was not tried with this card.

| Client | Card | Status |
|---|---|---|
| Official `@modelcontextprotocol/ext-apps` 2.0.0 host (`AppBridge`) in Chromium | yes | tested: handshake, data, tool calls, open link, resize, 720 px and 340 px |
| Claude on web, desktop, mobile, Cowork | yes | [documented](https://claude.com/blog/interactive-tools-in-claude), not tested |
| ChatGPT | yes | [documented](https://learn.chatgpt.com/apps-sdk/mcp-apps-in-chatgpt), not tested |
| VS Code, Goose | yes | [documented](https://blog.modelcontextprotocol.io/posts/2026-01-26-mcp-apps), not tested |
| Claude Code and other terminal clients | no | text digest |

### Client extras

The card itself uses only the standard. One ChatGPT-only addition sits in the tool's `_meta`: the status line shown while the call runs (`openai/toolInvocation/*`). Other clients ignore it.

Not used yet: Claude's [side panel and full screen](https://claude.com/docs/connectors/building/mcp-apps/display-modes) and `ui/message` (a button that writes into the chat).
