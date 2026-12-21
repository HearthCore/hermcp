"""MCP Events protocol primitives (#124).

Pure functions only. This module does not advertise any server capability, register a
subscription, or send network requests. Authorization, persistence and safe delivery are
separate integration gates.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from datetime import datetime, timezone

RUN_SETTLED = "hermes.run.settled"
TERMINAL = ("completed", "failed", "cancelled", "interrupted", "lost")
MAX_PAYLOAD = 256 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid event identifier")
    return value


def catalog() -> dict:
    identifier = {"type": "string", "minLength": 1, "maxLength": 256}
    return {"events": [{
        "name": RUN_SETTLED,
        "description": "A watched Hermes run reached a terminal or lost state.",
        "delivery": ["webhook"],
        "inputSchema": {"type": "object", "properties": {"run_id": identifier, "profile": identifier},
                        "required": ["run_id", "profile"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            "run_id": identifier, "profile": identifier, "status": {"type": "string", "enum": list(TERMINAL)}},
            "required": ["run_id", "profile", "status"], "additionalProperties": False},
    }]}


def run_settled(run_id: str, profile: str, status: str, observed_at: float) -> dict:
    """Only scoped identifiers and status; never gateway output or errors.

    The caller must pass the persisted original observation time on every retry.
    """
    _identifier(run_id)
    _identifier(profile)
    if status not in TERMINAL:
        raise ValueError("Run is not settled")
    identity = json.dumps([RUN_SETTLED, profile, run_id, status], separators=(",", ":"))
    event_id = "evt_" + hashlib.sha256(identity.encode()).hexdigest()
    timestamp = datetime.fromtimestamp(observed_at, timezone.utc).isoformat().replace("+00:00", "Z")
    return {"eventId": event_id, "name": RUN_SETTLED, "timestamp": timestamp,
            "data": {"run_id": run_id, "profile": profile, "status": status}, "cursor": None}


def decode_secret(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Invalid webhook signing secret")
    try:
        key = base64.b64decode(secret[6:], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid webhook signing secret") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("Invalid webhook signing secret")
    return key


def signed_delivery(subscription_id: str, secret: str, event: dict, signed_at: int, *, verification_id: str | None = None) -> tuple[bytes, dict[str, str]]:
    """Produce the exact serialized body and Standard Webhooks headers, without sending."""
    event_id = _identifier(verification_id if verification_id is not None else event.get("eventId"))
    if verification_id is not None and (set(event) != {"type", "challenge"} or event.get("type") != "verification"):
        raise ValueError("Invalid verification payload")
    _identifier(subscription_id)
    if type(signed_at) is not int or signed_at < 0:
        raise ValueError("Invalid signing timestamp")
    key = decode_secret(secret)
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > MAX_PAYLOAD:
        raise ValueError("Event payload too large")
    stamp = str(signed_at)
    signed = b".".join((event_id.encode(), stamp.encode(), body))
    signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode("ascii")
    return body, {"Content-Type": "application/json", "webhook-id": event_id,
                  "webhook-timestamp": stamp, "webhook-signature": f"v1,{signature}",
                  "X-MCP-Subscription-Id": subscription_id}
