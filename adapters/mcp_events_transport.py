"""DNS-pinned HTTPS transport for MCP event callbacks (stdlib only)."""
from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import ipaddress
import socket
import ssl
import time
import threading
from urllib.parse import urlsplit, urlunsplit

MAX_RESPONSE = 64 * 1024
DEFAULT_TIMEOUT = 5.0


class TransportError(Exception):
    """Safe-to-report callback transport failure."""


def canonicalize_url(url: str) -> tuple[str, str, int, str]:
    """Return canonical URL, original hostname, port and request target."""
    if not isinstance(url, str) or len(url) > 4096:
        raise TransportError("Invalid callback URL")
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.netloc or parts.username is not None or parts.password is not None or parts.fragment:
            raise ValueError
        host = parts.hostname
        port = parts.port or 443
        if (not host or parts.port == 0 or port < 1 or port > 65535 or "\\" in parts.netloc or "%" in host or
                any(ord(c) < 32 or ord(c) == 127 for c in url)):
            raise ValueError
        host = host.encode("idna").decode("ascii").lower()
        if len(host) > 253 or not all(label and len(label) <= 63 and label[0].isalnum() and label[-1].isalnum() and all(c.isalnum() or c == "-" for c in label) for label in host.rstrip(".").split(".")):
            raise ValueError
        host = host.rstrip(".")
        path = parts.path or "/"
        target = path + (("?" + parts.query) if parts.query else "")
        authority = f"{host}:{port}" if port != 443 else host
        canonical = urlunsplit(("https", authority, path, parts.query, ""))
        return canonical, host, port, target
    except (ValueError, UnicodeError):
        raise TransportError("Invalid callback URL") from None


def _resolve(host: str, port: int):
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise TransportError("Callback DNS resolution failed") from None
    if not answers:
        raise TransportError("Callback DNS resolution failed")
    validated = []
    try:
        for family, socktype, proto, _canon, sockaddr in answers:
            address = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
            if isinstance(address, ipaddress.IPv6Address):
                # Translation/tunnel prefixes can encode a different destination
                # (including a private v4 address), and are not ordinary public v6.
                if (address.ipv4_mapped or address.sixtofour or address.teredo or
                        address not in ipaddress.ip_network("2000::/3") or
                        address in ipaddress.ip_network("2001::/23")):
                    raise ValueError
            elif (address in ipaddress.ip_network("192.0.0.0/24") or
                  address in ipaddress.ip_network("192.88.99.0/24")):
                raise ValueError
            # Keep the deny policy explicit rather than relying only on the
            # Python version's evolving is_global classifications.
            if (address.is_private or address.is_link_local or address.is_loopback or
                    address.is_reserved or address.is_multicast or address.is_unspecified or
                    not address.is_global):
                raise ValueError
            validated.append((family, socktype, proto, sockaddr))
    except (ValueError, IndexError, TypeError):
        raise TransportError("Callback host resolves to an unsafe address") from None
    return validated


def post(url: str, body: bytes, headers: dict[str, str], *, timeout: float = DEFAULT_TIMEOUT,
         max_response: int = MAX_RESPONSE) -> tuple[int, bytes]:
    """POST to one validated numeric endpoint; never proxy or follow redirects."""
    if (not 0 < timeout <= 30 or not 0 <= max_response <= MAX_RESPONSE or
            not isinstance(body, bytes) or len(body) > MAX_RESPONSE or not isinstance(headers, dict)):
        raise TransportError("Invalid callback transport bounds")
    start = time.monotonic()
    deadline = start + timeout
    canonical, host, port, target = canonicalize_url(url)
    # getaddrinfo is synchronous, so isolate it behind a worker and bound its wait.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_resolve, host, port)
    try:
        endpoints = future.result(timeout=max(0.01, deadline - time.monotonic()))
    except concurrent.futures.TimeoutError:
        future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        raise TransportError("Callback DNS resolution timed out") from None
    else:
        pool.shutdown(wait=True)
    context = ssl.create_default_context()
    error = "Callback request failed"
    for family, socktype, proto, sockaddr in endpoints:
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            raise TransportError("Callback request timed out")
        raw = wrapped = conn = response = timer = None
        expired = threading.Event()
        try:
            raw = socket.socket(family, socktype, proto)
            raw.settimeout(max(0.01, deadline - time.monotonic()))
            raw.connect(sockaddr)
            wrapped = context.wrap_socket(raw, server_hostname=host)
            wrapped.settimeout(max(0.01, deadline - time.monotonic()))
            conn = http.client.HTTPConnection(host, port, timeout=max(0.01, deadline - time.monotonic()))
            conn.sock = wrapped
            # A socket timeout alone bounds idle reads, not a slow-drip HTTP
            # response. Interrupt the actual TLS socket at the absolute deadline.
            def abort(sock=wrapped, flag=expired):
                flag.set()
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise TransportError("Callback request timed out")
            timer = threading.Timer(remaining_time, abort)
            timer.daemon = True
            timer.start()
            wrapped = None
            authority = f"{host}:{port}" if port != 443 else host
            conn.putrequest("POST", target, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", authority)
            conn.putheader("Connection", "close")
            for name, value in headers.items():
                if name.lower() in {"host", "connection", "transfer-encoding"} or "\r" in name + value or "\n" in name + value:
                    raise TransportError("Invalid callback headers")
                conn.putheader(name, value)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            if expired.is_set() or time.monotonic() >= deadline:
                raise TransportError("Callback request timed out")
            if 300 <= response.status < 400:
                raise TransportError("Callback redirect rejected")
            chunks = []
            size = 0
            while True:
                remaining = max_response + 1 - size
                if remaining <= 0:
                    raise TransportError("Callback response too large")
                chunk = response.read(min(8192, remaining))
                if expired.is_set() or time.monotonic() >= deadline:
                    raise TransportError("Callback request timed out")
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > max_response:
                    raise TransportError("Callback response too large")
                if time.monotonic() >= deadline:
                    raise TransportError("Callback request timed out")
            return response.status, b"".join(chunks)
        except TransportError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            if expired.is_set() or time.monotonic() >= deadline:
                raise TransportError("Callback request timed out") from None
            error = "Callback TLS failed" if isinstance(exc, ssl.SSLError) else "Callback request failed"
        finally:
            if timer is not None:
                timer.cancel()
            if response is not None:
                with contextlib.suppress(Exception):
                    response.close()
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            elif wrapped is not None:
                wrapped.close()
            elif raw is not None:
                raw.close()
    raise TransportError(error)
