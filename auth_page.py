"""The connector sign-in pages (OAuth consent and OIDC consent) in the GDev login look.

Markup only: no script, no external request. The pages are served under
``default-src 'none'``, so the sheet is inline and fonts are the system's.
Every value a caller passes into ``body`` must already be escaped.
"""
from __future__ import annotations

CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px 14px;background:#070a08;
  color:#d6e4d8;font:14px/1.6 Sora,system-ui,sans-serif}
main{width:min(420px,100%);min-width:0;background:#101711;border:1px solid rgba(0,255,65,.32);
  border-radius:10px;padding:26px;box-shadow:0 12px 48px rgba(0,0,0,.24)}
header{display:flex;align-items:center;gap:12px;margin-bottom:12px}
header span{width:38px;height:38px;display:grid;place-items:center;flex-shrink:0;background:#00ff41;
  color:#070a08;font:800 21px "JetBrains Mono",ui-monospace,monospace;border-radius:6px}
h1{margin:0;font:700 17px "JetBrains Mono",ui-monospace,monospace}
p{margin:0 0 14px;font-size:12.5px;color:#7e9384;overflow-wrap:anywhere}
code,pre{font:12px "JetBrains Mono",ui-monospace,monospace;color:#d6e4d8}
pre{margin:0 0 16px;padding:8px 10px;background:#050806;border:1px solid rgba(0,255,65,.16);
  border-radius:3px;white-space:pre-wrap;overflow-wrap:anywhere}
form{display:flex;flex-direction:column;gap:13px;margin:0}
label{display:grid;gap:5px;font:600 11px "JetBrains Mono",ui-monospace,monospace}
input[type=password]{width:100%;min-height:44px;background:#0c110d;color:#d6e4d8;
  border:1px solid rgba(0,255,65,.32);border-radius:3px;padding:10px 12px;
  font:14px "JetBrains Mono",ui-monospace,monospace}
input:focus{border-color:#00ff41;outline:1px solid #00ff41;outline-offset:1px}
button{min-height:44px;width:100%;border-radius:3px;padding:10px 12px;cursor:pointer;
  font:600 13px Sora,system-ui,sans-serif;background:#00ff41;color:#070a08;border:1px solid #00ff41}
button:hover{background:#52ff7e}
button.alt{background:transparent;color:#d6e4d8;border-color:rgba(0,255,65,.32)}
button.alt:hover{border-color:#00ff41;color:#00ff41}
button.deny{background:rgba(255,92,92,.1);color:#ff5c5c;border-color:rgba(255,92,92,.35)}
button:focus-visible{outline:2px solid #00ff41;outline-offset:3px}
.or{display:flex;align-items:center;gap:10px;margin:13px 0;font:11px "JetBrains Mono",ui-monospace,monospace}
.or::before,.or::after{content:"";height:1px;background:rgba(0,255,65,.32);flex:1}
.err{border:1px solid #ff5c5c;background:rgba(255,92,92,.07);color:#ffb2b2;border-radius:3px;
  padding:9px 10px}
"""


def render(title: str, body: str) -> str:
    """One centred card; ``title`` is fixed text, ``body`` is prepared HTML."""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title} · hermcp</title><style>{CSS}</style></head><body><main>'
            f'<header><span aria-hidden="true">&gt;</span><h1>{title}</h1></header>{body}</main></body></html>')
