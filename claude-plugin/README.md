# hermcp Claude-Code-Plugin (0.1.0)

Ein SessionStart-Hook. Beim Start einer Claude-Code-Session holt er einmal
`hermes_status` vom laufenden hermcp (read-only) und gibt eine kurze
Zusammenfassung als Session-Kontext aus. Kein Schreibzugriff, keine Secrets im Plugin.

## Installation

```bash
claude plugin marketplace add HearthCore/hermcp
claude plugin install hermcp@hermcp
```

## Konfiguration (nur Umgebungsvariablen)

```bash
export HERMCP_API_KEY='hmcp_...'                 # Key mit read-Zugriff auf status und inbox
export HERMCP_URL='http://127.0.0.1:9230/mcp'    # optional, Standard wie angegeben
```

Ohne `HERMCP_API_KEY` tut der Hook nichts. Fehler (hermcp nicht erreichbar, Timeout,
unbekanntes Format) führen zu keiner Ausgabe und Exit 0, der Session-Start hängt nicht.

## Test

```bash
echo '{}' | HERMCP_API_KEY=... python3 claude-plugin/scripts/session_start.py
```

Eine JSON-Zeile mit `hookSpecificOutput.additionalContext` ist die erwartete Ausgabe.

## Dateien

| Pfad | Zweck |
|---|---|
| `claude-plugin/.claude-plugin/plugin.json` | Plugin-Manifest |
| `claude-plugin/hooks/hooks.json` | SessionStart-Hook, Timeout 6 s |
| `claude-plugin/scripts/session_start.py` | MCP-Aufruf (Streamable HTTP), nur stdlib |
| `.claude-plugin/marketplace.json` | Marketplace-Eintrag, zeigt auf `./claude-plugin` |
