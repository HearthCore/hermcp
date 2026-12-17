#!/usr/bin/env python3
"""claude-hermcp SessionStart hook (Entwurf 0.1.0).

Holt per MCP (Streamable HTTP) einmal hermes_status vom lokalen hermcp
und gibt eine gekürzte Zusammenfassung als additionalContext aus.

Konfiguration nur über Umgebungsvariablen (nichts im Repo):
  HERMCP_URL      Standard: http://127.0.0.1:9230/mcp
  HERMCP_API_KEY  hmcp_... Key mit read-Zugriff, nur Toolsets status/inbox
Fehlt etwas oder antwortet hermcp nicht, gibt das Skript nichts aus und
endet mit Exit 0, damit der Session-Start nie blockiert.
"""
import json
import os
import sys
import urllib.request

URL = os.environ.get("HERMCP_URL", "http://127.0.0.1:9230/mcp")
KEY = os.environ.get("HERMCP_API_KEY", "")
TIMEOUT = 4
MAX_CHARS = 800


def _parse(body: str):
    """Antwort kann JSON oder SSE (data: ...) sein."""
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


def _post(payload: dict, session: str | None):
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


def _num(v, default=0):
    return v if isinstance(v, int) else default


def build_digest(raw: str) -> str:
    """Kompakte Textzeilen aus hermes_status. Keine PIDs, keine Rohdaten."""
    try:
        data = json.loads(raw)
        r = data.get("result", data)
    except Exception:
        # Unbekanntes Format: an Zeilengrenze kürzen, nie mitten im Wort.
        cut = raw.strip()[:MAX_CHARS]
        if "\n" in cut:
            cut = cut[: cut.rfind("\n")]
        return ("hermcp-Status (Rohformat, gekürzt):\n" + cut) if cut.strip() else ""

    gw = r.get("gateway", {}) or {}
    prof = r.get("profiles", {}) or {}
    runs = r.get("runs", {}) or {}
    appr = r.get("approvals_pending", {}) or {}
    inbox = r.get("inbox", {}) or {}

    unread = _num(inbox.get("unread"))
    failed = _num(inbox.get("failed_runs_24h"))
    appr_wait = _num(inbox.get("approvals_waiting"))
    appr_total = _num(appr.get("total"))

    lines = ["hermcp-Status (Session-Start, read-only):"]
    lines.append(
        "- Verdict {v}, Gateway {gs}, Plattformen {pc}/{pt}".format(
            v=r.get("verdict", "unbekannt"),
            gs=gw.get("state", "unbekannt"),
            pc=_num(gw.get("platforms_connected")),
            pt=_num(gw.get("platforms_total")),
        )
    )
    nr = prof.get("not_reachable") or []
    nr_txt = (" (nicht erreichbar: " + ", ".join(str(x) for x in nr) + ")") if nr else ""
    lines.append(
        "- Profile {rc}/{tt} erreichbar{nr}".format(
            rc=_num(prof.get("reachable")), tt=_num(prof.get("total")), nr=nr_txt
        )
    )
    lines.append(
        "- Runs: {m} eigene, {w} wartend auf Freigabe, {o} fremde; Freigaben offen: {a}".format(
            m=_num(runs.get("mine")),
            w=_num(runs.get("waiting_for_approval")),
            o=_num(runs.get("other_keys")),
            a=appr_total,
        )
    )
    if unread > 0 or failed > 0 or appr_wait > 0 or appr_total > 0:
        lines.append(
            "- Aufmerksamkeit: Inbox ungelesen {u}, Fehlerläufe 24h {f}, Freigaben wartend {w}".format(
                u=unread, f=failed, w=appr_wait
            )
        )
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
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "claude-hermcp", "version": "0.1.0"},
                },
            },
            None,
        )
        _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        _, res = _post(
            {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "hermes_status", "arguments": {}},
            },
            sid,
        )
    except Exception:
        return 0  # still: nie blockieren

    try:
        raw = "\n".join(p.get("text", "") for p in res["result"]["content"] if p.get("type") == "text")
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
