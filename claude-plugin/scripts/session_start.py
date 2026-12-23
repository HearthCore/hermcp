#!/usr/bin/env python3
"""hermcp-status: SessionStart-Hook fuer Claude Code (Version 0.1.0).

Ruft einmal `ledger` per MCP (Streamable HTTP) am lokalen oder
entfernten hermcp auf und gibt eine kompakte Zusammenfassung als
`additionalContext` aus. Nur lesend.

Konfiguration ausschliesslich ueber Umgebungsvariablen, nichts im Repo:
  HERMCP_URL      Standard: http://127.0.0.1:9230/mcp
  HERMCP_API_KEY  Key mit read-Zugriff, Toolsets status (und inbox)

Ohne Key, bei nicht erreichbarem hermcp oder unerwarteter Antwort gibt das
Skript nichts aus und endet mit Exit 0, damit der Session-Start nie haengt.
"""
import json
import os
import sys
import urllib.request

URL = os.environ.get("HERMCP_URL", "http://127.0.0.1:9230/mcp")
KEY = os.environ.get("HERMCP_API_KEY", "")
TIMEOUT = 4
MAX_CHARS = 800
PROTOCOL = "2025-06-18"


def _parse(body: str):
    """Antwort ist JSON oder SSE (Zeilen `data: ...`)."""
    body = body.strip()
    if not body:
        return None
    if body.startswith("{"):
        return json.loads(body)
    for line in body.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    return None


def _post(payload: dict, session):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {KEY}",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(
        URL, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        sid = resp.headers.get("Mcp-Session-Id") or session
        return sid, _parse(resp.read().decode("utf-8", "replace"))


def _num(value, default=0):
    return value if isinstance(value, int) else default


def build_digest(raw: str) -> str:
    """Kompakte Zeilen aus der `ledger`-Antwort (#152). Keine PIDs, keine Rohdaten."""
    try:
        data = json.loads(raw)
        r = data.get("result", data)
    except Exception:
        cut = raw.strip()[:MAX_CHARS]
        if "\n" in cut:
            cut = cut[: cut.rfind("\n")]
        return ("hermcp-Status (Rohformat, gekuerzt):\n" + cut) if cut.strip() else ""

    verdict = r.get("verdict", "unbekannt")
    running = _num(r.get("running"))
    attention = r.get("attention") or []
    nexts = [str(n) for n in (r.get("next") or []) if str(n) != "nothing to do"]

    def count(kind):
        return sum(_num(a.get("count")) for a in attention
                   if isinstance(a, dict) and a.get("kind") == kind)

    lines = ["hermcp-Status (Session-Start, read-only):"]
    lines.append("- Verdict {v}, laufende eigene Runs {r}".format(v=verdict, r=running))
    counts = [("- Fehlerlaeufe 24h {n}".format(n=count("failed_runs_24h")), count("failed_runs_24h")),
              ("- Freigaben wartend {n}".format(n=count("approvals")), count("approvals")),
              ("- Cron-Jobs mit Fehler {n}".format(n=count("failed_cron")), count("failed_cron"))]
    lines += [text for text, n in counts if n > 0]
    if nexts:
        lines.append("- Naechster Schritt: " + "; ".join(nexts))
    text = "\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
        text = text[: text.rfind("\n")] if "\n" in text else text
    return text


def main() -> int:
    if not KEY:
        return 0
    try:
        sid, _ = _post(
            {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "hermcp", "version": "0.1.0"},
                },
            },
            None,
        )
        _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        _, res = _post(
            {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "ledger", "arguments": {}},
            },
            sid,
        )
        raw = "\n".join(
            p.get("text", "") for p in res["result"]["content"] if p.get("type") == "text"
        )
    except Exception:
        return 0

    digest = build_digest(raw)
    if not digest:
        return 0
    out = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": digest,
        }
    }
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
