# H.E.R.MCP 0.2.9 — Check Ledger status from Hermes WebApp

You can now check whether Hermes WebApp can reach your standalone Ledger without leaving the dashboard. If you build an MCP client, failed approval subscriptions now tell you which identifiers to send.

**Upgrading from 0.2.8?** Existing MCP clients can keep their keys and valid subscriptions. The preview is optional. You can continue using the `ledger` digest without enabling the browser UI.

## New · Check the Ledger connection

1. On a compatible Hermes WebApp with the H.E.R.MCP dashboard plugin enabled, sign in with access to the primary profile.
2. Open **Ledger preview** (`/hermcp-ledger`) and select **Refresh status**.
3. Look for **Available**, the configured time window in hours and whether the session registry is connected.

**Available** means the bridge answered. It tells you nothing about whether a particular run finished. To inspect sessions, use the standalone Ledger with its own access checks. The preview shows no session contents, cannot decide approvals and never creates a browser session.

If the bridge is unavailable, check that the standalone service is running with `HERMCP_LEDGER=1`. If access is denied, check the signed-in identity and profile. [Preview setup and troubleshooting](https://github.com/HearthCore/hermcp/blob/main/docs/ledger.md#native-hermes-webapp-preview-bounded)

## Fixed · Correct a rejected approval subscription

Previously, a client could receive only “unsupported event or arguments” when it sent the wrong identifiers. The error now lists both accepted alternatives for the flat `name` and `arguments` form. For example, when subscribing to `hermes.approval.decided`, choose one row.

| What you want to follow | Example `arguments` |
|---|---|
| One known approval | `{"approval_id":"req1"}` |
| Approvals in one session | `{"profile":"default","session_id":"sess1"}` |

Replace the examples with your own identifiers. A session ID alone is incomplete. Combining all three fields also fails. The fix changes the message only. Receiving an event never grants permission to decide an approval.

## Compatibility and verification

The integrated preview was tested in a native Hermes WebApp, including refusal of anonymous access. Desktop transport and a packaged production deployment were not verified. The preview does not provide single sign-on to the standalone Ledger.

[Architecture](https://github.com/HearthCore/hermcp/blob/main/docs/architecture.svg) · [Preview #290](https://github.com/HearthCore/hermcp/pull/290) · [Validation fix #289](https://github.com/HearthCore/hermcp/pull/289) · [Integration #291](https://github.com/HearthCore/hermcp/pull/291) · [All changes since 0.2.8](https://github.com/HearthCore/hermcp/compare/v0.2.8...v0.2.9)
