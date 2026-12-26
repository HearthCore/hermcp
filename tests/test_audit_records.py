"""Audit record contract across MCP entry points (#200).

One bounded record per call, the same shape whether the call arrived as `tools/call`, through
`hermes_call` or through the approvals bridge. The record names what ran; it never carries the
argument values, the tool's result, a credential or an identifier that only the data would explain.

Meta tools are the one intentional exception: `hermes_search_tools`, `hermes_describe_tool`,
`hermes_call` and `hermes_whoami` are advertised on every connection and every scoped key can reach
them, so logging them would let one scoped key observe another's search terms and call traffic. The
call they dispatch is recorded once, at the tool that actually ran. That distinction is pinned below
so nobody "fixes" it into a duplicate line later.
"""
import json
import logging

import pytest

from fastapi.testclient import TestClient

from hermcp.audit import MAX_DETAIL, AuditLog, arg_keys
from hermcp.scopes import Scopes


# ---- helpers ---------------------------------------------------------------------------
def rpc(client, token, method, params=None, id_=1):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
                       headers=h)


def call(client, token, name, /, **args):
    """`(ok, payload)` for one tool call. `ok` mirrors `isError`, payload is result-or-error."""
    r = rpc(client, token, "tools/call", {"name": name, "arguments": args})
    res = r.json()["result"]
    body = json.loads(res["content"][0]["text"])
    return (not res["isError"]), body.get("result", body.get("error"))


def recs(happ, tool=None):
    return happ.audit.tail(500, tool=tool) if tool else happ.audit.tail(500)


def one(happ, tool):
    """The single record for `tool`; asserts exactly one, so a duplicate line fails here."""
    got = recs(happ, tool)
    assert len(got) == 1, f"{tool}: expected exactly one audit record, got {len(got)}"
    return got[0]


def scan_log(happ):
    try:
        return happ.audit.path.read_text(encoding="utf-8")
    except OSError:
        return ""


def admin_key(happ, name="k", **extra):
    return happ.keystore.create(name, Scopes(access="admin", toolsets=["*"], **extra))[1]


# ---- shape ---------------------------------------------------------------------------
def test_record_shape_is_the_same_for_a_read_a_write_and_an_admin_call(happ):
    """A read, a write and an admin call produce the same keys — no per-toolset record drift."""
    tok = admin_key(happ, inbox_push=True)
    c = TestClient(happ.app)
    assert call(c, tok, "gateway")[0]                                    # status / read class
    assert call(c, tok, "inbox_push", source="audit200", kind="note", summary="shape check")[0]
    assert call(c, tok, "keys_list")[0]                                  # admin class
    read_rec, write_rec, admin_rec = one(happ, "gateway"), one(happ, "inbox_push"), one(happ, "keys_list")
    for rec in (read_rec, write_rec, admin_rec):
        assert {"ts", "key_id", "key_name", "tool", "arg_keys", "profile", "status",
                "duration_ms", "access", "via", "dry_run"} <= set(rec)
        assert isinstance(rec["arg_keys"], list) and "args" not in rec
        assert rec["via"] == "tools_call" and rec["key_name"] == "k"
    assert read_rec["dry_run"] is False and write_rec["status"] == "ok" and admin_rec["status"] == "ok"
    assert len({tuple(sorted(r)) for r in (read_rec, write_rec, admin_rec)}) == 1


def test_representative_tool_families_all_leave_one_record_each(happ):
    """Status, inbox, admin and read families: one record each, named by tool, no duplicates."""
    tok = admin_key(happ, inbox_push=True)
    c = TestClient(happ.app)
    calls = [("gateway", {}), ("inbox_push", {"source": "audit200", "kind": "note", "summary": "s"}),
             ("audit_tail", {"lines": 1}), ("keys_list", {})]
    for name, args in calls:
        ok, payload = call(c, tok, name, **args)
        assert ok, (name, payload)
    for name, _ in calls:
        rec = one(happ, name)                                   # exactly one, not zero and not two
        assert rec["key_name"] == "k" and rec["status"] == "ok"


def test_scope_denial_is_recorded_with_the_door_that_refused_it(happ):
    """A scope refusal is still one bounded record: status `forbidden`, the path it came through, no values."""
    tok = happ.keystore.create("rd", Scopes(access="read"))[1]
    c = TestClient(happ.app)
    ok, err = call(c, tok, "config_set", key="model.default", value="x")
    assert not ok and err["code"] == "forbidden"
    rec = one(happ, "config_set")
    assert rec["status"] == "forbidden" and rec["via"] == "tools_call"
    assert rec["arg_keys"] == ["key", "value"] and "model.default" not in json.dumps(rec)


def test_unknown_tool_is_recorded_and_the_call_still_fails_normally(happ):
    tok = happ.keystore.create("k", Scopes(access="read"))[1]
    c = TestClient(happ.app)
    ok, err = call(c, tok, "no_such_tool_200", secret_param="SEKRET200")
    assert not ok and err["code"] == "unknown_tool"
    rec = one(happ, "?no_such_tool_200")
    assert rec["status"] == "unknown_tool" and "SEKRET200" not in json.dumps(rec)


# ---- redaction -----------------------------------------------------------------------
def test_argument_values_never_reach_the_log(happ):
    """A prompt-like body and a secret-looking value are visible to the tool, invisible to the audit sink."""
    body = "review this: password=hunter2 and Bearer abc.def.ghi"
    tok = admin_key(happ, inbox_push=True)
    c = TestClient(happ.app)
    assert call(c, tok, "inbox_push", source="audit200", kind="note", summary=body)[0]
    log = scan_log(happ)
    assert "hunter2" not in log and "abc.def.ghi" not in log and "review this" not in log
    rec = one(happ, "inbox_push")
    assert rec["arg_keys"] == ["source", "kind", "summary"]      # names travel, values do not
    assert "hunter2" not in json.dumps(rec)


def test_secrets_class_record_does_not_even_name_the_parameter(happ, scratch_tools):
    """A secrets tool that writes a credential names no argument at all, not even the variable."""
    from hermcp.registry import Tool
    scratch_tools(Tool(name="zz_secrets200", toolset="providers", access="admin", secrets=True, description="t",
                       properties={"name": {"type": "string"}, "value": {"type": "string"}},
                       handler=lambda ctx, **kw: {"ok": True}))
    tok = admin_key(happ, secrets_write=True)
    c = TestClient(happ.app)
    ok, _ = call(c, tok, "zz_secrets200", name="ACME_API_KEY", value="TOPSECRET200", dry_run=True)
    assert ok
    rec = one(happ, "zz_secrets200")
    assert rec["arg_keys"] == [] and rec["access"] == "admin" and rec["dry_run"] is True
    log = scan_log(happ)
    assert "TOPSECRET200" not in log and "ACME_API_KEY" not in log


def test_result_and_error_text_stay_out_and_error_detail_is_masked(happ, scratch_tools):
    """Tool output never enters the record; a failing tool leaves a masked, truncated code/message."""
    from hermcp.registry import Tool, ToolError

    def boom(ctx, **kw):
        raise ToolError("adapter_error", "value=vault200 Authorization: Bearer tok200.abc.def")

    scratch_tools(Tool(name="zz_boom200", toolset="sessions", access="write", description="t",
                       properties={"note": {"type": "string"}}, handler=boom))
    tok = happ.keystore.create("k", Scopes(access="write"))[1]
    c = TestClient(happ.app)
    ok, err = call(c, tok, "zz_boom200", note="payload-200")
    assert not ok and err["code"] == "adapter_error"
    rec = one(happ, "zz_boom200")
    assert rec["status"] == "adapter_error"
    # The tool's own message, including what it put in it, never reaches the sink; the record's status is
    # the code and the caller's response keeps the message.
    assert "detail" not in rec
    assert "vault200" not in json.dumps(rec) and "tok200" not in json.dumps(rec)
    assert "payload-200" not in json.dumps(rec) and len(json.dumps(rec)) < 1000


def test_diagnostic_masker_drops_serialized_secrets_entirely():
    """A log line keeps the sentence but not the token: no four-character edges, no Bearer value."""
    from hermcp.redact import redact_diagnostic
    line = redact_diagnostic("value=vault200 Authorization: Bearer tok200.abc.def")
    assert "tok200" not in line and "abc.def" not in line and "Bearer ..." in line
    assert len(line) < 120
    assert redact_diagnostic("token=hmcp_abcdef0123456789") .count("hmcp_") == 0
    assert redact_diagnostic("plain sentence about profiles") == "plain sentence about profiles"
    assert len(redact_diagnostic("x" * 500)) <= MAX_DETAIL


def test_arg_names_are_ordered_deduplicated_and_capped():
    """Names come through one masker, ordered and unique, capped even when a client floods them."""
    assert arg_keys({"b": 1, "a": 2, "c": 3}) == ["b", "a", "c"]
    assert arg_keys({"api_key": "x"}) == ["api_key"]           # the name is fine; a value there is not
    assert len(arg_keys({f"p{i}": i for i in range(200)})) <= 50
    assert arg_keys(["not", "a", "dict"]) == [] and arg_keys(None) == []
    assert "secret200" not in arg_keys({'token="secret200"': 1})[0]


# ---- sink failure --------------------------------------------------------------------
def test_sink_failure_never_changes_the_tool_result(happ, monkeypatch, caplog):
    """A dead audit sink: the call still succeeds and returns its normal result; one bounded diagnostic."""
    tok = admin_key(happ, inbox_push=True)
    c = TestClient(happ.app)

    def dead(*a, **kw):
        raise OSError("disk is on fire /var/nonexistent200/audit.jsonl")

    monkeypatch.setattr("builtins.open", dead)
    with caplog.at_level(logging.WARNING, logger="hermcp.audit"):
        ok, res = call(c, tok, "gateway")
        ok2, res2 = call(c, tok, "inbox_push", source="audit200", kind="note", summary="still works")
    assert ok and res and ok2 and res2["stored"] is True
    warnings = [r for r in caplog.records if r.name == "hermcp.audit"]
    assert len(warnings) == 1, "one diagnostic per window, not one per failed call"
    assert "audit sink write failed" in warnings[0].getMessage()
    assert "/var/nonexistent200/audit.jsonl" in warnings[0].getMessage()   # bounded: path, no traceback
    assert len(warnings[0].getMessage()) < 400


def test_sink_failure_recovery_resumes_normal_auditing(tmp_path, monkeypatch, caplog):
    """After a failure window the next successful write heals the log and clears the diagnostic state."""
    log = AuditLog(tmp_path / "audit.jsonl")
    real_open = open

    def dead_once(*a, **kw):
        raise PermissionError("audit200")

    monkeypatch.setattr("builtins.open", dead_once)
    with caplog.at_level(logging.WARNING, logger="hermcp.audit"):
        for _ in range(2):
            log.write(key_id="k", key_name="k", tool="gateway", args={"section": "health"}, profile=None,
                      status="ok", duration_ms=1.0)
    assert len([r for r in caplog.records if r.name == "hermcp.audit"]) == 1
    assert log.tail(10) == []                                   # nothing reached the sink
    monkeypatch.setattr("builtins.open", real_open)
    log.write(key_id="k", key_name="k", tool="gateway", args={"section": "health"}, profile=None,
              status="ok", duration_ms=1.0)
    got = log.tail(10)
    assert len(got) == 1 and got[0]["tool"] == "gateway"
    assert log._failed_at is None and log._dropped == 0


def test_unwritable_parent_directory_is_handled_like_a_dead_sink(tmp_path, caplog):
    """A sink path that cannot be created costs the record, never the call."""
    blocker = tmp_path / "notadir"
    blocker.write_text("i am a file")
    log = AuditLog(blocker / "audit.jsonl")
    with caplog.at_level(logging.WARNING, logger="hermcp.audit"):
        log.write(key_id="k", key_name="k", tool="gateway", args={}, profile=None, status="ok", duration_ms=1.0)
    assert log.tail(10) == []
    assert [r for r in caplog.records if r.name == "hermcp.audit"], "the failure must be diagnosable"


# ---- intentional exceptions ----------------------------------------------------------
def test_meta_tools_are_not_audited_but_the_call_they_dispatch_is(happ):
    """`hermes_call` stays out of the log; the tool it invoked appears exactly once (no duplicate)."""
    tok = admin_key(happ)
    c = TestClient(happ.app)
    ok, res = call(c, tok, "hermes_call", name="gateway", args={})
    assert ok and res["state"] is not None                       # the inner tool's own result, unwrapped
    assert recs(happ, "hermes_call") == []                       # meta tool: intentionally silent
    rec = one(happ, "gateway")                                   # the dispatched call: exactly one
    assert rec["via"] == "hermes_call"


def test_meta_search_and_whoami_leave_no_record(happ):
    """The advertised meta surface cannot be used to observe other keys' traffic through the audit log."""
    tok = admin_key(happ)
    c = TestClient(happ.app)
    assert call(c, tok, "hermes_search_tools", query="config secrets200")[0]
    assert call(c, tok, "hermes_whoami")[0]
    log = scan_log(happ)
    assert "hermes_search_tools" not in log and "hermes_whoami" not in log
    assert "secrets200" not in log


def test_bound_profile_refusal_records_the_requested_profile_and_no_other(happ):
    """A call refused for its profile leaves one record naming only what was asked, status `forbidden`."""
    tok = happ.keystore.create("r", Scopes(access="read", profiles=["researcher"]))[1]
    c = TestClient(happ.app)
    ok, err = call(c, tok, "gateway", profile="default")
    assert not ok and err["code"] == "forbidden"
    rec = one(happ, "gateway")
    assert rec["profile"] == "default" and rec["status"] == "forbidden"
    assert "detail" not in rec                                   # the code is the status; no scope listing


# ---- decisions and shared-log visibility ----------------------------------------------
@pytest.fixture()
def short_home(monkeypatch):
    """A short HERMES_HOME: AF_UNIX socket paths are limited to ~107 bytes."""
    import shutil
    import tempfile
    from pathlib import Path
    h = Path(tempfile.mkdtemp(prefix="ha", dir="/tmp"))
    (h / "profiles" / "researcher").mkdir(parents=True)
    (h / "config.yaml").write_text("model:\n  default: m\n")
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMCP_HERMES_BIN", str(Path(__file__).with_name("fake_hermes.py")))
    yield h
    shutil.rmtree(h, ignore_errors=True)


def _bridge(short_home, monkeypatch):
    """Start the approvals bridge against a fake gateway module; returns (app, fake, socket)."""
    import sys
    import types
    from hermcp import bridge
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    import threading

    class Fake:
        def __init__(self):
            self.resolved = []
            self._lock = threading.Lock()
            self._gateway_queues = {"tg:900": [{"request_id": "req-secret-900",
                                                "command": "systemctl restart demo200",
                                                "description": "d", "pattern_key": "systemctl",
                                                "allowed_choices": ["once", "session", "deny", "always"],
                                                "timeout_seconds": 300}]}
            self._q = self._gateway_queues

        def list_gateway_approvals(self, key):
            return [dict(e) for e in self._q.get(key, [])]

        def resolve_gateway_approval(self, key, choice, resolve_all=False, reason=None, request_id=None):
            hit = [e for e in self._q.get(key, []) if e["request_id"] == request_id]
            for e in hit:
                self._q[key].remove(e)
            self.resolved.append((key, choice, request_id))
            return len(hit)

    fake = Fake()
    pkg = types.ModuleType("tools")
    pkg.approval = fake
    monkeypatch.setitem(sys.modules, "tools", pkg)
    monkeypatch.setitem(sys.modules, "tools.approval", fake)
    path = bridge.start(short_home)
    assert path is not None
    app = create_app(load_settings({"HERMES_HOME": str(short_home), "HERMCP_ALLOWED_HOSTS": "testserver"}))
    return app, fake, path


def test_an_unrelated_admin_key_cannot_read_another_keys_approval_identifiers(short_home, monkeypatch):
    """The point of the change: an admin key tailing the log learns the decision, never whose conversation it was."""
    from hermcp import bridge
    app, fake, _ = _bridge(short_home, monkeypatch)
    try:
        actor = app.keystore.create("actor", Scopes(access="admin", approvals=True, approvals_always=True))[1]
        bystander = app.keystore.create("bystander", Scopes(access="admin"))[1]
        c = TestClient(app.app)
        ok, res = call(c, actor, "approvals_answer", session_key="tg:900", request_id="req-secret-900", choice="always")
        assert ok and res["resolved"] == 1 and fake.resolved == [("tg:900", "always", "req-secret-900")]

        # The bystander IS an admin key: it may read the log. It must not learn the identifiers or the payload.
        ok, tail = call(c, bystander, "audit_tail", lines=50)
        assert ok
        seen = json.dumps(tail)
        assert "tg:900" not in seen and "req-secret-900" not in seen
        assert "systemctl restart demo200" not in seen and "session_key" not in seen and "request_id" not in seen
        # ... but the decision itself is there, and it is attributable to the key that made it.
        mine = [r for r in tail["records"] if r.get("tool") == "approvals_answer"]
        assert mine and mine[-1]["decision"] == "always" and mine[-1]["key_name"] == "actor"
        assert mine[-1]["access"] == "write" and mine[-1]["via"] == "tools_call"
    finally:
        bridge.stop()


def test_bridge_socket_record_carries_the_decision_and_no_identifiers(short_home, monkeypatch):
    """The socket entry point: same decision field, same withheld identifiers, answer unchanged."""
    from hermcp import bridge
    app, fake, path = _bridge(short_home, monkeypatch)
    try:
        assert bridge.call(path, {"op": "answer", "session_key": "tg:900", "request_id": "req-secret-900",
                                  "choice": "deny", "key_id": "k-socket"})["ok"] is True
        rec = [r for r in app.audit.tail(50) if r["tool"] == "bridge.answer"]
        assert rec and rec[-1]["decision"] == "deny" and rec[-1]["resolved"] == 1
        assert rec[-1]["via"] == "approvals_bridge" and rec[-1]["status"] == "ok"
        assert "tg:900" not in json.dumps(rec[-1]) and "req-secret-900" not in json.dumps(rec[-1])
        assert {"session_key", "request_id"} & set(rec[-1]["arg_keys"]) == set()
    finally:
        bridge.stop()


def test_bridge_refusal_is_recorded_as_a_bounded_decision(short_home, monkeypatch):
    """An answer for something no longer pending still leaves a bounded decision record, not a message."""
    from hermcp import bridge
    app, fake, path = _bridge(short_home, monkeypatch)
    try:
        assert bridge.call(path, {"op": "answer", "session_key": "tg:900", "request_id": "gone-200",
                                  "choice": "once", "key_id": "k2"})["ok"] is False
        rec = [r for r in app.audit.tail(50) if r["tool"] == "bridge.answer"][-1]
        assert rec["decision"] == "once" and rec["status"] == "approval_not_pending"
        assert "gone-200" not in json.dumps(rec)
    finally:
        bridge.stop()


def test_a_refused_choice_is_recorded_as_invalid_not_as_a_free_form_string(short_home, monkeypatch):
    """An option outside the enum never reaches the record verbatim: it is bounded to `invalid`."""
    from hermcp import bridge
    app, fake, path = _bridge(short_home, monkeypatch)
    try:
        assert bridge.call(path, {"op": "answer", "session_key": "tg:900", "request_id": "req-secret-900",
                                  "choice": "always; DROP TABLE", "key_id": "k3"})["ok"] is False
        rec = [r for r in app.audit.tail(50) if r["tool"] == "bridge.answer"][-1]
        assert rec["decision"] == "invalid" and "DROP TABLE" not in json.dumps(rec)
    finally:
        bridge.stop()


def test_decision_field_only_accepts_the_fixed_vocabulary(tmp_path):
    """A caller cannot use `meta` to put arbitrary text into the record."""
    log = AuditLog(tmp_path / "audit.jsonl")
    log.write(key_id="k", key_name="k", tool="bridge.answer", args={}, profile=None, status="ok",
              duration_ms=0.0, meta={"decision": "whatever the user typed", "resolved": 99})
    rec = log.tail(5)[0]
    assert "decision" not in rec and "resolved" not in rec
    log.write(key_id="k", key_name="k", tool="bridge.answer", args={}, profile=None, status="ok",
              duration_ms=0.0, meta={"decision": "always", "resolved": 1})
    assert log.tail(5)[-1]["decision"] == "always" and log.tail(5)[-1]["resolved"] == 1


def test_refused_approval_records_the_attempted_decision_next_to_its_refusal_code(happ):
    """A refusal must stay attributable to WHAT was attempted: refused `always` differs from refused `deny`.

    The refusal code keeps saying why it was refused; `decision` says which option the call asked for. Both
    are bounded vocabularies, so the record stays categorical and still carries no identifiers or payload.
    """
    reader = happ.keystore.create("reader", Scopes(access="write", approvals=True))[1]
    c = TestClient(happ.app)

    ok, err = call(c, reader, "approvals_answer", session_key="tg:901", request_id="req-needle-901",
                   choice="always")
    assert not ok and err["code"] == "choice_not_allowed"
    rec = one(happ, "approvals_answer")
    assert rec["decision"] == "always" and rec["status"] == "choice_not_allowed"
    assert rec["key_name"] == "reader" and rec["access"] == "write"
    assert "req-needle-901" not in json.dumps(rec) and "tg:901" not in json.dumps(rec)
    assert {"session_key", "request_id"} & set(rec["arg_keys"]) == set()

    # A different option refused on the same key produces a different decision, not the same generic line.
    # (No gateway is present here, so `deny` gets past the checks and fails at the adapter: still a refusal.)
    ok, err = call(c, reader, "approvals_answer", session_key="tg:901", request_id="req-needle-901", choice="deny",
                   reason="not this one")
    assert not ok and err["code"] in ("choice_not_allowed", "forbidden", "approval_not_pending", "adapter_error")
    recs = [r for r in happ.audit.tail(50) if r["tool"] == "approvals_answer"]
    assert recs[-1]["decision"] == "deny" and recs[-1]["key_name"] == "reader"
    assert "not this one" not in json.dumps(recs[-1])

    # An option outside the vocabulary is bounded, never stored verbatim.
    ok, err = call(c, reader, "approvals_answer", session_key="tg:901", request_id="req-needle-901",
                   choice="always OR 1=1")
    assert not ok
    assert "OR 1=1" not in json.dumps(happ.audit.tail(50))
