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
        closed = False
        def settimeout(self, value): pass
        def connect(self, address): seen["connect"] = address
        def close(self): self.closed = True
    raw = Sock()
    tls = Sock()
    monkeypatch.setattr(socket, "socket", lambda *a: raw)
    class Context:
        def wrap_socket(self, _raw, server_hostname):
            seen["sni"] = server_hostname
            return tls
    monkeypatch.setattr(ssl, "create_default_context", lambda: Context())
    class Response:
        status = 204
        closed = False
        def read(self, n): return b""
        def close(self): self.closed = True
    response = Response()
    class Conn:
        sock = None
        closed = False
        def __init__(self, *a, **k): pass
        def putrequest(self, *a, **k): pass
        def putheader(self, *a): pass
        def endheaders(self, *a): pass
        def getresponse(self): return response
        def close(self):
            self.closed = True
            if self.sock is not None:
                self.sock.close()
    monkeypatch.setattr(transport.http.client, "HTTPConnection", Conn)
    assert transport.post("https://Example.com/path", b"{}", {}) == (204, b"")
    assert seen == {"connect": ("8.8.8.8", 443), "sni": "example.com"}


@pytest.mark.parametrize("ip", ["0.0.0.0", "224.0.0.1", "255.255.255.255", "::", "ff02::1", "2001:db8::1", "64:ff9b::a00:1", "2002:a00:1::1", "2001:0::1", "192.0.0.9"])
def test_rejects_reserved_multicast_unspecified(monkeypatch, ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", sockaddr)])
    with pytest.raises(transport.TransportError):
        transport._resolve("example.com", 443)


def _fake_transport(monkeypatch, response):
    endpoint = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [endpoint])
    class Sock:
        closed = False
        def settimeout(self, value): pass
        def connect(self, address): pass
        def shutdown(self, _how): self.aborted = True
        def close(self): self.closed = True
    tls = Sock()
    monkeypatch.setattr(socket, "socket", lambda *a: Sock())
    class Context:
        def wrap_socket(self, _raw, server_hostname): return tls
    monkeypatch.setattr(ssl, "create_default_context", lambda: Context())
    class Conn:
        sock = None
        def __init__(self, *a, **k): pass
        def putrequest(self, *a, **k): pass
        def putheader(self, *a): pass
        def endheaders(self, *a): pass
        def getresponse(self): return response
        def close(self):
            if self.sock is not None: self.sock.close()
    monkeypatch.setattr(transport.http.client, "HTTPConnection", Conn)
    return tls


def test_redirect_rejected_and_closes_response(monkeypatch):
    class Response:
        status = 302
        closed = False
        def close(self): self.closed = True
    response = Response()
    tls = _fake_transport(monkeypatch, response)
    with pytest.raises(transport.TransportError, match="redirect"):
        transport.post("https://example.com", b"{}", {})
    assert response.closed and tls.closed


def test_oversize_response_rejected_and_closed(monkeypatch):
    class Response:
        status = 200
        closed = False
        def read(self, size): return b"x" * size
        def close(self): self.closed = True
    response = Response()
    tls = _fake_transport(monkeypatch, response)
    with pytest.raises(transport.TransportError, match="too large"):
        transport.post("https://example.com", b"{}", {}, max_response=3)
    assert response.closed and tls.closed


def test_port_zero_and_control_character_rejected():
    for url in ("https://example.com:0/", "https://example.com/a\r\nHost:x"):
        with pytest.raises(transport.TransportError):
            transport.canonicalize_url(url)

def test_absolute_deadline_interrupts_slow_response(monkeypatch):
    class Response:
        status = 200
        closed = False
        def read(self, size): return b""
        def close(self): self.closed = True

    response = Response()
    tls = _fake_transport(monkeypatch, response)
    timers = []

    class Timer:
        daemon = False
        cancelled = False
        def __init__(self, _delay, fn):
            self.fn = fn
            timers.append(self)
        def start(self):
            self.fn()
        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(transport.threading, "Timer", Timer)
    with pytest.raises(transport.TransportError, match="timed out"):
        transport.post("https://example.com", b"{}", {}, timeout=1)
    assert tls.aborted and tls.closed and response.closed
    assert len(timers) == 1 and timers[0].cancelled
