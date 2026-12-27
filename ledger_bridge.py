"""Read-only Ledger bridge: a host-local peer-identity channel to the standalone Ledger.

The dashboard plugin route runs inside the **gateway's** interpreter and cannot reach the
standalone ``hermcp serve`` process's Ledger state: different process, different memory, no shared
store. What the two processes *do* share is the Unix kernel.

So the standalone server publishes its Ledger projections on a ``0600`` ``AF_UNIX`` socket and
answers exactly two read operations. Identity is the peer credential, which the kernel attests:
``SO_PEERCRED`` yields the connecting process's pid/uid/gid, and a caller whose uid is not the
socket owner's is refused before a single byte is read. Nothing the caller can put in the request
-- header, token, body field -- is consulted for identity. There is no write operation to attempt.

This deliberately reuses the approvals bridge's proven arrangement (``bridge.py``): ``0600`` socket
in an ``0700`` directory, ``SO_PEERCRED`` uid check, one JSON object per line, bounded line length,
fail-closed on any parsing doubt. What it does NOT reuse is the approval *semantics*: this channel
reports Ledger facts and accepts no mutation.

Why peer uid is authentication here and a forwarded ticket is not: the gateway's
``native_http_principal`` is a dict the middleware placed in memory, so serialising and posting it
proves nothing -- any local process could post the same body. The peer credential is attested by
the kernel for the specific connection, so it cannot be forged by the connecting process.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import socketserver
import struct
import threading
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("hermcp.ledger_bridge")

MAX_LINE = 64 * 1024
SOCK_NAME = "ledger.sock"
IO_TIMEOUT = 5.0          # a peer may not hold a connection open indefinitely
MAX_CONNECTIONS = 8       # concurrent handlers; more is refused, not queued

# The complete surface. Anything not in this tuple is refused, so a caller cannot talk this
# channel into a shape it was not designed for.
READ_OPS = ("status", "projections")


class BridgeRefused(Exception):
    """The request is well-formed but not permitted. Never answered with data."""


def socket_path(data_dir: Path) -> Path:
    """The socket lives in hermcp's own data dir — ``settings.data``, already ``<home>/plugin-data/hermcp``."""
    return Path(data_dir) / SOCK_NAME


# The serving process publishes what it actually holds here: run_server calls ``publish`` with its
# own ``Settings`` and ``Registry``. No module of its own is needed, and nothing is invented when it
# has not published -- an unpublished bridge is a refusal, never a zero.
_published_settings = None
_published_registry = None


def publish(settings, registry) -> None:
    """Bind this process's live objects for the bridge. Called by the server once it serves."""
    global _published_settings, _published_registry
    _published_settings, _published_registry = settings, registry


def unpublish() -> None:
    global _published_settings, _published_registry
    _published_settings, _published_registry = None, None


def _published():
    return _published_settings, _published_registry


def _serve_status() -> dict:
    """Projection 1: is there a Ledger to talk to, and on which surface it is authoritative."""
    settings, registry = _published()
    return {
        "ok": True,
        "authoritative": "standalone",
        "published": settings is not None,
        "sessions_bound": registry is not None,
    }


def _serve_projections() -> dict:
    """Projection 2: the identity-free facts the dashboard route needs.

    Only booleans and counts leave this process. In particular no session key, no token
    fingerprint, no key name, no principal: the bridge reports *whether* the Ledger is live, not
    *who* is in it. Anything richer would move Ledger data into a second trust domain for no
    functional gain, since the browser still authenticates against hermcp's own surface.
    """
    settings, registry = _published()
    if settings is None:
        raise BridgeRefused("ledger not published in the standalone process")
    try:
        # The real attribute is ``ledger_window_hours``; ``window_hours`` does not exist.
        window = int(getattr(settings, "ledger_window_hours", 0) or 0)
    except (TypeError, ValueError):
        window = 0
    tools = 0
    if registry is not None:
        try:
            tools = len(getattr(registry, "tools", {}) or {})
        except TypeError:
            tools = 0
    return {
        "ok": True,
        "window_hours": window,
        "sessions_bound": registry is not None,
        "tools_known": tools,
    }


_HANDLERS: dict[str, Callable[[], dict]] = {
    "status": _serve_status,
    "projections": _serve_projections,
}


def handle_request(req: Any) -> dict:
    """Dispatch one already-authenticated request. Raises BridgeRefused for everything else."""
    if not isinstance(req, dict):
        raise BridgeRefused("bad request")
    op = req.get("op")
    if op not in READ_OPS:
        # Includes any write-shaped op ("answer", "write", "set", ...). Refused by name, not
        # ignored, so the refusal is legible in the log line.
        raise BridgeRefused(f"op not permitted: {op!r}")
    if set(req) - {"op"}:
        raise BridgeRefused("unexpected fields: this channel takes an op and nothing else")
    return _HANDLERS[op]()


_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        if not _slots.acquire(blocking=False):
            # At capacity: refuse without reading, rather than queueing unbounded work.
            log.warning("ledger bridge: refused a connection, %d already in flight", MAX_CONNECTIONS)
            return
        try:
            self._serve_one()
        finally:
            _slots.release()

    def _serve_one(self) -> None:
        try:
            cred = self.request.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _pid, uid, _gid = struct.unpack("3i", cred)
        except (OSError, AttributeError):
            # No peer credential available at all: fail closed, say nothing.
            return
        if uid != os.geteuid():
            log.warning("ledger bridge: rejected peer uid %s", uid)
            return
        # Bound the time a peer may hold the connection open.
        self.request.settimeout(IO_TIMEOUT)
        line = self.rfile.readline(MAX_LINE + 1)
        if not line or len(line) > MAX_LINE:
            return
        try:
            req = json.loads(line)
        except ValueError:
            resp = {"ok": False, "error": "bad request"}
        else:
            try:
                resp = handle_request(req)
            except BridgeRefused as exc:
                resp = {"ok": False, "refused": str(exc)}
            except Exception as exc:  # noqa: BLE001 - never raise into the server
                resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.wfile.write((json.dumps(resp) + "\n").encode())


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    # A local reader needs one connection at a time; a small bound keeps a misbehaving client
    # from turning the publisher into a thread factory.
    request_queue_size = 8


_started: Optional[_Server] = None
_start_lock = threading.Lock()


def start(data_dir: Path) -> Optional[Path]:
    """Publish the read-only listener once per process. Idempotent; None on failure.

    A path that already answers belongs to a live publisher, and is left alone: unlinking it would
    steal the socket from a serving process rather than replace a dead one.
    """
    global _started
    with _start_lock:
        path = socket_path(data_dir)
        if _started is not None:
            return path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(path.parent, 0o700)
            if path.exists() or path.is_symlink():
                if alive(path):
                    log.warning("ledger bridge already served at %s; not replacing it", path)
                    return None
                path.unlink()
            srv = _Server(str(path), _Handler)
            os.chmod(path, 0o600)
        except OSError as exc:
            log.warning("ledger bridge not started at %s: %s", path, exc)
            return None
        thread = threading.Thread(target=srv.serve_forever, name="hermcp-ledger-bridge",
                                  daemon=True)
        thread.start()
        _started = srv
        return path


def stop() -> None:
    """Shutdown the listener and remove its socket, so a later start is not blocked by a stale path."""
    global _started
    with _start_lock:
        if _started is not None:
            path = Path(_started.server_address)
            _started.shutdown()
            _started.server_close()
            _started = None
            with contextlib.suppress(OSError):
                path.unlink()


def alive(path: Path) -> bool:
    """True when something is listening on ``path`` (used to avoid a double publisher)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def query(data_dir: Path, op: str, timeout: float = 2.0) -> dict:
    """Client half: one read op over the bridge. An absent socket is a refusal, not a default."""
    if op not in READ_OPS:
        return {"ok": False, "refused": f"op not permitted: {op!r}"}
    path = socket_path(data_dir)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(path))
        sock.sendall((json.dumps({"op": op}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_LINE:
                # A response larger than a request line is not one of ours: stop reading.
                return {"ok": False, "error": "response too large"}
        return json.loads(buf or b"{}")
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        sock.close()


async def query_async(data_dir: Path, op: str, timeout: float = 2.0) -> dict:
    """``query`` without blocking the event loop.

    The socket round trip is short but synchronous; a dashboard route runs in the gateway's event
    loop, so it is offloaded rather than called inline.
    """
    import asyncio

    return await asyncio.to_thread(query, data_dir, op, timeout)
