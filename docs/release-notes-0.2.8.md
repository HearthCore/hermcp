# H.E.R.MCP 0.2.8

This patch clarifies Ledger session status labels and field help in German and English ([#257](https://github.com/HearthCore/hermcp/issues/257), [#287](https://github.com/HearthCore/hermcp/pull/287)). The labels describe recency, origin and client attribution; exact timestamps remain available. Existing filter values, permissions and server reads are unchanged. Labels do not imply a running worker, unread work or resumability.

## Verification and limitations

The change was exercised with synthetic data in offline Chromium, and by automated Ledger tests. Production acceptance and the controlled production smoke remain separate from this release preparation. No event subscription changes, native tab integration or other new feature are included in this patch.
