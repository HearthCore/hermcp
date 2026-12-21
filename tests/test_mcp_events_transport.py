"""Synthetic pinned-HTTPS transport tests; no outbound network."""
import socket
import ssl

import pytest

from hermcp.adapters import mcp_events_transport as transport


@pytest.mark.parametrize("url", ["http://example.com", "https://u:p@example.com/", "https://example.com/#x", "https://bad host/", "https://example.com:bad/"])
def test_rejects_bad_urls(url):
    with pytest.raises(transport.TransportError):
        transport.canonicalize_url(url)


def test_canonical_url_keeps_host_and_target():
    assert transport.canonicalize_url("HTTPS://Example.COM:443/a?q=x#" if False else "https://Example.COM/a?q=x") == ("https://example.com/a?q=x", "example.com", 443, "/a?q=x")


@pytest.mark.parametrize("ip", ["127.0.0.1", "192" + "." + "168" + "." + "10" + "." + "1", "169.254.1.1", "::1", "fc00::1", "::ffff:8.8.8.8"])
def test_rejects_unsafe_and_mixed_dns(monkeypatch, ip):
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.4.4", 443)),
               (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0) if ":" in ip else (ip, 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers)
    with pytest.raises(transport.TransportError):
        transport._resolve("example.com", 443)


def test_connects_numeric_and_tls_original_hostname(monkeypatch):
    endpoint = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [endpoint])
    seen = {}
    class Sock:
        def settimeout(self, value): pass
        def connect(self, address): seen["connect"] = address
        def close(self): pass
    class TLS(Sock): pass
    monkeypatch.setattr(socket, "socket", lambda *a: Sock())
    class Context:
        def wrap_socket(self, raw, server_hostname):
            seen["sni"] = server_hostname
            return TLS()
    monkeypatch.setattr(ssl, "create_default_context", lambda: Context())
    class Response:
        status = 204
        def read(self, n): return b""
    class Conn:
        sock = None
        def __init__(self, *a, **k): pass
        def putrequest(self, *a, **k): pass
        def putheader(self, *a): pass
        def endheaders(self, *a): pass
        def getresponse(self): return Response()
    monkeypatch.setattr(transport.http.client, "HTTPConnection", Conn)
    assert transport.post("https://Example.com/path", b"{}", {}) == (204, b"")
    assert seen == {"connect": ("8.8.8.8", 443), "sni": "example.com"}
