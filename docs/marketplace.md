# Marketplace and independent setup skill

H.E.R.MCP is an independent community project. This candidate prepares the native Hermes plugin and a reviewable catalog entry; it does **not** mean that Nous Research has listed, endorsed or approved it.

## Native plugin

Supported SDK floor: Hermes Agent v1.1.1. The native package is the repository root with `plugin.yaml` and `__init__.py`. The plugin declares the existing approval/session observers, gateway bridge startup, local CLI and bundled `hermcp:setup`. Its MCP tools live in a separate process and are not registered as Hermes model tools.

The existing [initial install](install.md), [upgrade instructions](../README.md) and standalone `python -m hermcp` CLI remain available on a supported Hermes runtime. Installing/enabling the plugin does not automatically start a listener, issue credentials, expose the host to the internet or restart the gateway.

## Install only the setup guide

With a reviewed release's full commit SHA (not a branch), run:

```bash
hermes skills install https://raw.githubusercontent.com/HearthCore/hermcp/<full-release-sha>/skills/setup/SKILL.md
```

Replace the placeholder before running; the command uses the documented native URL skill installer, which scans and seeks confirmation. Load `hermcp-setup` in the agent or through its skill interface. No plugin install or network service is implied by installing this skill; follow the guide and approve individual setup actions. The native plugin publishes the same source file as `hermcp:setup`. The source and release-specific documentation links are in the [canonical guide](../skills/setup/SKILL.md).

## Disclosure and limitations

- H.E.R.MCP intentionally reads Hermes state and delegates authorized operations through the installed Hermes runtime; it can call local APIs, invoke shell/CLI and manipulate configuration only when its scoped authorization and operator-approved safeguards allow it. See [keys and scopes](keys-and-scopes.md), [security policy](../SECURITY.md) and [approval flow](approvals.md).
- It stores its own credential hashes, OAuth state and audit/event data; the existing deployment also uses configured profile API credentials. Do not copy real credentials into CI or a connector. OAuth and remote exposure are optional and require deliberate setup.
- The gateway bridge uses a local, access-controlled Unix socket and observes approval state. The MCP server is a separate long-running process (loopback by default); remote network access requires the operator's protected HTTPS edge. A service installation or restart is an explicit action.
- Native registration now targets the public SDK. This initial SDK/CI checkpoint does not claim that every existing host adapter is supported by the SDK, nor that the bridge works in the out-of-process plugin host. The actual strict validator and isolation audit determine outstanding findings in the following review stage.
- H.E.R.MCP does not register telemetry or provider subscriptions through this manifest. Hermes itself may have its own opt-in settings.

## Catalog review / exact pin

Use `scripts/render_marketplace_entry.py --sha <full-release-sha> --output /path/to/hermcp.yaml` against the approved release checkout. The renderer rejects a non-exact pin or drift in compatibility/version/capabilities. A draft or candidate entry is not a submission. After the exact release commit has passed the required admission and existing CI gates and the owner approves, propose the rendered file to `NousResearch/hermes-agent` at `plugin-catalog/hermcp.yaml`. The official catalog requires maintainer review and its own CI. Community tier only; new pins require another reviewed catalog PR. Never substitute a moving branch or tag.

The [upstream catalog guide](https://hermesagent.com/docs/developer-guide/plugins/catalog-submission) describes the external review. A direct skill URL is independently installable but does not publish to the official plugin catalog.
