# H.E.R.MCP 0.2.9

- The Hermes WebApp can show a read-only Ledger connection/status preview when the dashboard plugin is enabled. It uses the host's authenticated requests and existing access checks. The standalone Ledger remains separate: the preview does not hand off a browser session or expose additional Ledger data. [#290](https://github.com/HearthCore/hermcp/pull/290), integrated in [#291](https://github.com/HearthCore/hermcp/pull/291).
- Invalid flat approval event selectors now name the accepted key alternatives in the validation error. Permissions and subscription identity are unchanged. [#289](https://github.com/HearthCore/hermcp/pull/289), integrated in [#291](https://github.com/HearthCore/hermcp/pull/291).

## Architecture

![H.E.R.MCP architecture: scoped client access and self-hosted Hermes execution](https://raw.githubusercontent.com/HearthCore/hermcp/v0.2.8/docs/architecture.svg)

[Read the architecture overview](https://github.com/HearthCore/hermcp#readme). The diagram shows the existing deployment and trust boundaries, not new capabilities in this release.

## Verification and limitations

The integrated preview was exercised in a native Hermes WebApp, where the endpoint also refused anonymous access. This does not verify the packaged release on production, the Desktop plugin's own authenticated transport, or a full native Ledger session handoff. See [Ledger documentation](https://github.com/HearthCore/hermcp/blob/4a6ee11fdaf887d30c5609bec6a4897c878ffae1/docs/ledger.md#native-hermes-webapp-preview-bounded) for the supported path and its limits.
