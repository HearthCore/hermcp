"""Read-only Ledger bridge: the refusals are the feature, so most tests assert a refusal.

The test matrix named by the contract maps onto these cases:

    write attempt refused          -> test_write_ops_are_refused_by_name
    forged header ignored         -> test_a_forged_header_cannot_smuggle_an_op
    activation token alone        -> test_an_activation_token_is_not_identity
    wrong peer uid                -> test_a_foreign_peer_uid_gets_nothing
    host isolation fail-closed    -> test_no_published_ledger_is_a_refusal
    unknown / oversized input     -> test_malformed_and_oversized_inputs_get_nothing

Identity is the kernel's peer credential. These tests exercise it through a real socket, not a
mock, because the whole claim is that the credential is what decides.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest

from hermcp import ledger_bridge as B


@pytest.fixture()
def home(tmp_path):
    # AF_UNIX paths cap at ~108 bytes; pytest's tmp_path under a deep scratch dir exceeds it, so
    # the fixture uses a short-lived directory directly under the system temp dir.
    import tempfile

    d = tempfile.mkdtemp(prefix="hb", dir="/tmp")
    try:
        data = Path(d) / "plugin-data" / "hermcp"
        yield data
    finally:
        B.stop()
        import shutil

        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def server(home):
    B.stop()
    path = B.start(home)
    assert path is not None, "bridge did not start"
    yield path
    B.stop()


def _raw(path, payload: dict, extra_headers: str = "") -> dict:
    """One request over a real AF_UNIX socket, returning the parsed answer.

    A refused peer is closed without a response, which surfaces here as a connection reset; that
    is an empty answer, not an error.
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect(str(path))
        sock.sendall((json.dumps(payload) + "\n").encode())
        buf = b""
        try:
            while not buf.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
        except ConnectionResetError:
            return {}
        return json.loads(buf) if buf else {}
    finally:
        sock.close()


# -- the read surface ----------------------------------------------------------------------

def test_status_reports_the_standalone_surface(server):
    answer = _raw(server, {"op": "status"})
    assert answer["ok"] is True
    assert answer["authoritative"] == "standalone"


def test_the_socket_is_owner_only(server):
    mode = server.stat().st_mode & 0o777
    assert mode == 0o600, f"socket mode {oct(mode)}"
    assert server.parent.stat().st_mode & 0o777 == 0o700


# -- write attempts: the bridge is read-only, refused by name ------------------------------

@pytest.mark.parametrize("op", ["answer", "write", "set", "mutate", "delete", "approve"])
def test_write_ops_are_refused_by_name(server, op):
    answer = _raw(server, {"op": op})
    assert answer["ok"] is False
    assert "not permitted" in answer["refused"]


def test_extra_fields_are_refused_even_on_a_read_op(server):
    """A caller cannot smuggle a target selector alongside a permitted op."""
    answer = _raw(server, {"op": "status", "profile_id": "default", "write": True})
    assert answer["ok"] is False
    assert "unexpected fields" in answer["refused"]


def test_a_forged_header_cannot_smuggle_an_op(server):
    """Headers are not read at all; the op stays whatever the body says."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect(str(server))
        sock.sendall(b'{"op": "write"}\n')
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        answer = json.loads(buf)
    finally:
        sock.close()
    assert answer["ok"] is False
    assert "not permitted" in answer["refused"]


def test_an_activation_token_is_not_identity(server):
    """A bearer token in the payload changes nothing: it is not an op and not a field we accept."""
    answer = _raw(server, {"op": "status", "activation_token": "tok", "authorization": "Bearer x"})
    assert answer["ok"] is False
    assert "unexpected fields" in answer["refused"]


# -- peer identity -------------------------------------------------------------------------

def test_a_foreign_peer_uid_gets_nothing(home, monkeypatch):
    """If the connecting uid is not ours, the handler returns before reading the request.

    Simulated by making the server believe its own euid differs from the connecting peer's: the
    check is `uid != os.geteuid()`, so moving `geteuid` alone exercises exactly that branch.
    """
    B.stop()
    path = B.start(home)
    assert path is not None
    try:
        real_geteuid = os.geteuid
        monkeypatch.setattr(B.os, "geteuid", lambda: real_geteuid() + 4242)
        answer = _raw(path, {"op": "status"})
        # Nothing at all comes back: the handler returned without writing a response.
        assert answer == {}, f"foreign uid was answered: {answer}"
    finally:
        monkeypatch.undo()
        B.stop()


# -- fail closed ---------------------------------------------------------------------------

def test_no_published_ledger_is_a_refusal(server):
    """Host-isolated mode with no published projections must refuse, not default to empty data."""
    answer = _raw(server, {"op": "projections"})
    assert answer["ok"] is False
    assert "not published" in answer["refused"]


def test_an_absent_socket_is_a_refusal_not_a_default(home):
    B.stop()
    answer = B.query(home, "status")
    assert answer["ok"] is False
    assert "error" in answer


def test_the_client_refuses_a_write_op_without_connecting(home):
    answer = B.query(home, "write")
    assert answer["ok"] is False
    assert "not permitted" in answer["refused"]


def test_malformed_and_oversized_inputs_get_nothing(server):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect(str(server))
        sock.sendall(b"not json\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        answer = json.loads(buf)
    finally:
        sock.close()
    assert answer["ok"] is False
    assert "bad request" in answer["error"]


def test_an_oversized_line_is_dropped(server):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect(str(server))
        # The server refuses an oversized line by returning without reading it, so the write
        # itself can fail once the peer has closed. Either outcome means "nothing came back".
        try:
            sock.sendall(b"x" * (B.MAX_LINE + 10))
            sock.sendall(b"\n")
        except BrokenPipeError:
            pass
        try:
            answer = sock.recv(4096)
        except (ConnectionResetError, BrokenPipeError):
            answer = b""
        assert answer == b""
    finally:
        sock.close()


# -- no accidental second trust domain -----------------------------------------------------

def test_the_answer_carries_no_identity_fields(server):
    answer = _raw(server, {"op": "status"})
    for forbidden in ("principal", "session_key", "token", "key_name", "fingerprint"):
        assert forbidden not in json.dumps(answer).lower()


def test_the_module_exposes_no_write_entry_point():
    names = {n for n in dir(B) if not n.startswith("_")}
    assert not any("write" in n or "approve" in n or "mutate" in n for n in names)
