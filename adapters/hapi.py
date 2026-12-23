"""Client for Hermes' api_server (chat completions / runs).

The api_server authorizes `/p/<profile>/...` against that profile's own `API_SERVER_KEY`, so the
key is resolved per profile (and re-read at call time; see `profile_keys`). Keys are never returned
to callers or logged, and a 401 names the profile plus the sources that were tried — never a value.
"""
from __future__ import annotations

import json
import http.client
import time
import urllib.error
import urllib.request
from contextlib import suppress
from typing import Any, Iterable

from ..profile_keys import resolve
from ..registry import AdapterError, ToolError
from ..settings import Settings


def api_key(settings: Settings, profile: str = "default") -> str:
    """The api_server key for *profile* (override > profile .env > global). Never logged."""
    return resolve(settings, profile).key


def auth_error(settings: Settings, profile: str, code: int) -> ToolError:
    """401/403 for *profile*: names the profile and the sources tried, without any key value."""
    res = resolve(settings, profile)
    found = (f"resolved from {res.source} (fingerprint {res.fingerprint})" if res.present
             else "no key found for this profile")
    return ToolError("api_auth",
                     f"Hermes api_server rejected the credentials for profile {res.profile!r} "
                     f"(HTTP {code}); {found}. Sources tried in order: {'; '.join(res.tried)}. "
                     "Fix it with `python -m hermcp profile-keys status` and "
                     "`python -m hermcp profile-keys setup`. No key values are logged.")


def request(settings: Settings, method: str, path: str, *, profile: str = "default",
            body: dict | None = None, timeout: float = 30.0, headers: dict[str, str] | None = None) -> Any:
    prefix = "" if profile in ("", "default") else f"/p/{profile}"
    url = f"{settings.hermes_api_url}{prefix}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for hk, hv in (headers or {}).items():
        req.add_header(hk, hv)
    key = api_key(settings, profile)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        if exc.code in (401, 403):
            raise auth_error(settings, profile, exc.code) from None
        raise ToolError("api_error", f"Hermes api_server HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AdapterError(f"Hermes api_server unreachable at {settings.hermes_api_url}: {exc}") from exc
    except ValueError as exc:
        raise AdapterError(f"Hermes api_server returned invalid JSON: {exc}") from exc


def request_status(settings: Settings, method: str, path: str, *, profile: str = "default",
                   body: dict | None = None, timeout: float = 10.0,
                   headers: dict[str, str] | None = None) -> tuple[int | None, Any]:
    """Like `request`, but never raises: returns (http_status, parsed_json_or_None).
    http_status is None when the api_server could not be reached at all (network error/timeout)."""
    prefix = "" if profile in ("", "default") else f"/p/{profile}"
    req = urllib.request.Request(f"{settings.hermes_api_url}{prefix}{path}",
                                 data=json.dumps(body).encode() if body is not None else None, method=method)
    req.add_header("Content-Type", "application/json")
    for hk, hv in (headers or {}).items():
        req.add_header(hk, hv)
    key = api_key(settings, profile)
    if key:
        req.add_header("Authorization", f"Bearer {key}")

    def parse(raw: bytes):
        try:
            return json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
        except ValueError:
            return None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, parse(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, parse(exc.read()[:20000])
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None, None


# ---- server-sent events (GET /v1/runs/{id}/events) ------------------------------------------------
# Native Hermes contract (gateway/platforms/api_server_runs.py `_handle_run_events`, `_sse_frame`): the run's
# event stream replays from the first retained event (per-subscriber, several subscribers allowed), frames are
# `id: <seq>` + `data: <json>` (+ optional `event:`), comment frames (`: open`, `: keepalive`, `: stream
# closed`) carry no payload, and the run's send-side sentinel ends the body. Closing the socket only detaches
# the subscriber — it never stops the run.

class EventStream:
    """A live `text/event-stream` response; every read carries its own socket timeout."""

    def __init__(self, resp, prefix: str):
        self._resp, self._prefix = resp, prefix

    @property
    def status(self) -> int:
        return int(self._resp.status)

    @staticmethod
    def _frames(chunk: bytes) -> list[tuple[int | None, list[str]]]:
        """`(id, data_lines)` of every complete frame in one chunk; comments and other fields are dropped."""
        out: list[tuple[int | None, list[str]]] = []
        data: list[str] = []
        seq: int | None = None
        for raw in chunk.decode("utf-8", "replace").splitlines():
            if not raw.strip():                     # blank line = end of one frame
                if data:
                    out.append((seq, data))
                data, seq = [], None
            elif raw.startswith("data:"):
                data.append(raw[5:].lstrip(" ") if raw[5:6] == " " else raw[5:])
            elif raw.startswith("id:") and not data:
                value = raw[3:].strip()
                seq = int(value) if value.lstrip("-").isdigit() else None
        return out

    def events(self, timeout: float, *, deadline: float | None = None) -> Iterable[dict]:
        """Yield the decoded `data:` payloads as they arrive, one frame per stream read.

        A run event stream is a wake-up channel: every frame (or the gateway's periodic keepalive) ends one
        read, so the caller regains control once per event and enforces its own time window. Only a frame cut
        across reads is completed first. `deadline` (a monotonic time) bounds the pass: `http.client` marks a
        response unusable once one of its reads timed out ("cannot read from timed out object"), so each read
        gets the time that is *left* and the first timeout ends the iteration — quiet is not a signal, and it
        is never an error. Without a deadline every read gets `timeout`. The frame's `id:` — the gateway's
        sequence number — rides along as `seq` (the native stream puts it in the frame, never the payload)."""
        buf = b""
        try:
            while True:
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return
                    wait = max(0.1, left)
                else:
                    wait = timeout
                cut = buf.find(b"\n\n")
                if cut < 0:
                    chunk = self._read(wait)
                    if not chunk:
                        if buf.strip():
                            for seq, lines in self._frames(buf + b"\n\n"):
                                yield from self._decode(seq, lines)
                        return
                    buf += chunk
                    continue
                frame, buf = buf[:cut + 2], buf[cut + 2:]
                for seq, lines in self._frames(frame):
                    yield from self._decode(seq, lines)
        except (TimeoutError, OSError):
            return                 # a quiet or dropped stream is no evidence, never an error

    def close(self) -> None:
        """Detach the subscriber. The run keeps going (the gateway only removes our queue)."""
        with suppress(Exception):
            self._resp.close()

    def _read(self, timeout: float) -> bytes:
        sock = getattr(self._resp, "fp", None)
        sock = getattr(getattr(sock, "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(max(0.1, timeout))
        return self._resp.read1(65536) if hasattr(self._resp, "read1") else self._resp.read(65536)

    @staticmethod
    def _decode(seq: int | None, data_lines: list[str]) -> Iterable[dict]:
        if not data_lines:
            return
        try:
            event = json.loads("\n".join(data_lines))
        except ValueError:
            return
        if isinstance(event, dict):
            if seq is not None:
                event.setdefault("seq", seq)
            yield event


def event_stream(settings: Settings, path: str, *, profile: str = "default",
                 timeout: float = 5.0) -> tuple[int | None, EventStream | None]:
    """Open an SSE stream. `(status, stream)`; status is None when the api_server could not be reached at all,
    and a non-200 answer is returned with its status and no stream (never raises)."""
    prefix = "" if profile in ("", "default") else f"/p/{profile}"
    req = urllib.request.Request(f"{settings.hermes_api_url}{prefix}{path}", method="GET")
    req.add_header("Accept", "text/event-stream")
    req.add_header("Cache-Control", "no-cache")
    key = api_key(settings, profile)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # the body is never used: close the error response directly instead of draining it (a drain can block
        # on a slow or large error body and would spend budget this call does not have)
        with suppress(Exception):
            exc.close()
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None, None
    ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if resp.status != 200 or ctype != "text/event-stream":
        resp.close()
        return resp.status, None
    return resp.status, EventStream(resp, prefix)
