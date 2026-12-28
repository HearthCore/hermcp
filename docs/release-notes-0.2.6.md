# H.E.R.MCP v0.2.6

This patch updates MCP discovery, Workboard and gateway diagnostics, and the connector sign-in
pages. It includes the changes merged in #256 and the follow-up fixes in #260.

## Changes

- **Guide and MCP prompts.** Use `hermes_guide` for structured steps or discover their text versions
  with `prompts/list` and `prompts/get`. Workflows account for the key's scope, available invocation
  routes, and step prerequisites. Prompts validate arguments, and Guide tool calls are audited.
- **Direct tool listing.** The full catalog has 48 directly listed tools, up from 46 in v0.2.5.
  Each key sees the tools allowed by its scope. Tools removed from the direct listing remain
  callable through `hermes_call` when the key permits that route and the target tool. The
  [changelog](../CHANGELOG.md#026) lists the changes. The usage recount and hint review are still
  tracked in [#239](https://github.com/HearthCore/hermcp/issues/239).
- **Structured `tools_list`.** The default platform is now `api_server`. Pass `platform: "cli"` for
  the previous default. Check `parse_status` for `complete`, `partial`, or `unparsed`. Partial output
  includes recognized rows and a bounded text fallback in `listing`. Unparsed output uses that
  fallback. MCP filters are reported only for recognized rows.
- **Plugin-host health.** A confirmed crash loop in a profile the key can see degrades an otherwise
  healthy gateway and Ledger verdict. A down verdict stays down. The gateway and opt-in Ledger
  metadata report partial or unknown evidence from a single log read of up to 512 KiB.
- **Workboard and cron.** Workboard adds health, failure details, and visibility limits. Unreadable
  cron or session stores are reported as section errors while the board can still show other results.
  Cron views share the rule that a job must be enabled and in a state that still schedules to count
  as active. Historical failures remain visible.
- **Sign-in and keys.** The connector's OAuth and OIDC pages use the GDev sign-in styling. OAuth
  access updates the key's `last_used` with a per-key write throttle.

## Upgrading and acceptance

Reload the MCP connector after upgrading so it refreshes tool and prompt discovery. Clients that
consume `tools_list` programmatically should handle the structured response and text fallback.
The [tool-surface guide](tool-surface.md) documents the response fields.

Live acceptance for Guide, `tools_list`, Login, Approvals, and Health remains pending after deployment.
The native Ledger dashboard tab and Marketplace Stage A are outside this release.
