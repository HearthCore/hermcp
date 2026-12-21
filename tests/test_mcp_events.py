"""Deterministic MCP Events wire-contract tests; no network or credentials."""
import base64
import hashlib
import hmac
import json

import pytest

from hermcp.adapters.mcp_events import RUN_SETTLED, catalog, decode_secret, run_settled, signed_delivery

KEY = b"synthetic-webhook-key-32-bytes!!!"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


def test_catalog_is_narrow():
    event = catalog()["events"][0]
    assert event["name"] == RUN_SETTLED
    assert event["delivery"] == ["webhook"]
    assert set(event["inputSchema"]["required"]) == {"run_id", "profile"}
    assert event["inputSchema"]["additionalProperties"] is False


def test_settled_payload_is_stable_and_minimal():
    event = run_settled("run_abc", "default", "completed", 1760000000)
    assert event == run_settled("run_abc", "default", "completed", 1760000000)
    assert event["data"] == {"run_id": "run_abc", "profile": "default", "status": "completed"}
    assert event["eventId"] != run_settled("run_abc", "other", "completed", 1760000000)["eventId"]
    assert event["cursor"] is None


@pytest.mark.parametrize("status", ["running", "queued", "waiting_for_approval"])
def test_nonterminal_not_an_event(status):
    with pytest.raises(ValueError):
        run_settled("run_abc", "default", status, 1760000000)


@pytest.mark.parametrize("secret", ["", "not-prefixed", "whsec_!", "whsec_YQ=="])
def test_bad_keys_are_rejected(secret):
    with pytest.raises(ValueError, match="Invalid webhook signing secret"):
        decode_secret(secret)


def test_signs_exact_bytes_and_preserves_event_identity_on_retry():
    event = run_settled("run_abc", "default", "completed", 1760000000)
    body, headers = signed_delivery("sub_abc", SECRET, event, 1760000001)
    assert json.loads(body) == event
    signed = headers["webhook-id"].encode() + b".1760000001." + body
    expected = base64.b64encode(hmac.new(KEY, signed, hashlib.sha256).digest()).decode()
    assert headers["webhook-signature"] == "v1," + expected
    assert headers["X-MCP-Subscription-Id"] == "sub_abc"
    retried, again = signed_delivery("sub_abc", SECRET, event, 1760000002)
    assert retried == body
    assert again["webhook-id"] == headers["webhook-id"]
    assert again["webhook-signature"] != headers["webhook-signature"]


def test_header_injection_and_size_rejected():
    event = run_settled("run_abc", "default", "completed", 1760000000)
    with pytest.raises(ValueError):
        signed_delivery("bad\r\nheader", SECRET, event, 1760000001)
    with pytest.raises(ValueError):
        signed_delivery("sub_abc", SECRET, {**event, "extra": "x" * (256 * 1024)}, 1760000001)
