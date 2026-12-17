# hermcp-status (Claude-Code-Plugin)

SessionStart-Hook: beim Start einer Claude-Code-Session holt er einmal
`hermes_status` vom hermcp und legt eine kompakte Zusammenfassung als Kontext ab
(Verdict, Gateway, Plattformen, erreichbare Profile, Runs, Freigaben, Inbox-Aufmerksamkeit).
Nur lesend, keine Secrets im Plugin.

## Installation

```text
/plugin marketplace add HearthCore/hermcp
/plugin install hermcp-status@hermcp
```

Danach `/reload-plugins` oder eine neue Session starten.

## Konfiguration (nur Umgebungsvariablen)

```bash
export HERMCP_API_KEY='hmcp_...'               # read-Key, Toolsets status (und inbox)
export HERMCP_URL='https://<dein-host>/mcp'    # optional, Standard: http://127.0.0.1:9230/mcp
```

Den Key legst du lokal an, er gehört nicht ins Repo oder in Plugin-Dateien:

```bash
hermes hermcp keys create --name claude-hermcp-status --access read --toolsets status,inbox --expires 30d
```

Ohne `HERMCP_API_KEY` tut der Hook nichts. Bei Fehlern (hermcp nicht erreichbar,
Timeout, unerwartete Antwort) gibt er nichts aus und endet mit Exit 0.

## Testen

1. Ohne Key: `HERMCP_API_KEY= python3 claude-plugin/scripts/session_start.py; echo $?` → keine Ausgabe, `0`.
2. Mit Key: `python3 claude-plugin/scripts/session_start.py` → eine JSON-Zeile mit `hookSpecificOutput.additionalContext`.
3. Neue Session starten und fragen: „Was steht im hermcp-Status?“

## Hinweise

- Der Hook nutzt das MCP-Protokoll direkt (Streamable HTTP, nur Python-Standardbibliothek).
- Das Plugin ist ein Entwurf (0.1.0). Die Ausgabe kann sich noch ändern.
