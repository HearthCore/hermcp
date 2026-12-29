"""Single durable outbox worker; bounded, at-least-once delivery of signals only."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Callable

from . import context_events, delivery_health, mcp_events, mcp_events_transport
from .subscriptions import revalidate_key, revalidate_subscription

log = logging.getLogger("hermcp.events")
MAX_ATTEMPTS = 5
RETRY_DELAYS_S = (5, 15, 60, 300)


def _filed_under(filed, kind, keys) -> bool:
    """Whether an event was filed under exactly this subscription's selector.

    A plain subscription (the required keys only) matches the event filed under exactly those keys.
    A subscription that adds one of the kind's optional filter keys (the contract's status variant)
    matches only an event filed under exactly that same variant, so the filter is enforced by the
    filing, not by a prefix or subset match.
    """
    event_keys = filed.get(kind) if isinstance(filed, dict) else None
    return isinstance(event_keys, dict) and event_keys == keys


class DeliveryWorker:
    def __init__(self, inbox, keystore, *, post: Callable = mcp_events_transport.post,
                 clock: Callable = time.time, settings=None):
        self.inbox, self.keystore, self.post, self.clock = inbox, keystore, post, clock
        self.settings = settings

    def tick(self) -> bool:
        """Process at most one claim without holding a SQLite transaction across HTTP."""
        now = self.clock()
        claim = self.inbox.claim_delivery(now=now)
        if claim is None:
            self.inbox.prune_deliveries(now=now)
            return False
        if claim["attempts"] > MAX_ATTEMPTS:
            self.inbox.finish_delivery(claim, now=now, outcome="failed")
            return True
        sub = self.inbox.get_subscription(claim["subscription_id"], owner_key_id=claim["owner_key_id"], now=now)
        if (sub is None or sub["revocation_generation"] != claim["revocation_generation"]
                or not revalidate_key(sub, self.keystore, now=now)
                or (sub["selector_kind"] == "run" and
                    not revalidate_subscription(sub, self.keystore, self.inbox, now=now))):
            self.inbox.finish_delivery(claim, now=now, outcome="cancelled")
            return True
        try:
            payload = json.loads(claim["payload"])
            kind, name = sub["selector_kind"], claim["event_type"]
            definition = None
            if kind == "run":
                if (name != mcp_events.RUN_SETTLED or set(payload) != {"run_id", "profile", "status"}
                        or payload["run_id"] != sub["run_id"] or payload["profile"] != sub["profile"]):
                    raise ValueError("Invalid run payload")
                observed_at = datetime.fromisoformat(claim["event_timestamp"].replace("Z", "+00:00")).timestamp()
                event = mcp_events.run_settled(payload["run_id"], payload["profile"], payload["status"], observed_at)
            else:
                keys = json.loads(sub["selector_keys"])
                types = json.loads(sub["event_types"])
                definition = mcp_events.validated_selector(kind, keys, types)
                filed = json.loads(claim["event_selectors"])
                if (name not in types or not _filed_under(filed, kind, keys)
                        or not isinstance(payload, dict) or not definition.events[name].validate_payload(payload)):
                    raise ValueError("Invalid typed event")
                event = mcp_events.typed_event(name, claim["event_identity"], claim["event_timestamp"], payload)
            body, headers = mcp_events.signed_delivery(sub["id"], sub["signing_secret"], event, int(self.clock()))
            snapshot = (context_events.delivery_snapshot(claim.get("event_context_snapshot"), name=name,
                                                         payload=payload, session_id=claim.get("event_session_id"))
                        if sub.get("include_context") else None)
            enriched = None
            initial_key = revalidate_key(sub, self.keystore, now=self.clock()) if snapshot else None
            if initial_key and context_events.session_permission(initial_key.scopes, snapshot["profile"], self.settings):
                try:
                    enriched = mcp_events.signed_delivery(
                        sub["id"], sub["signing_secret"],
                        {**event, "data": {**event["data"], "context_snapshot": snapshot}}, int(self.clock()))
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    pass  # malformed optional data must not prevent the original event

        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.inbox.finish_delivery(claim, now=self.clock(), outcome="failed")
            return True
        # Key mutations and subscription updates are serialized with a durable admission.
        # The guard is released before HTTP: admitted attempts may complete, never new ones.
        can_send_context = False

        def authorize(candidate, at):
            nonlocal can_send_context
            key = revalidate_key(candidate, self.keystore, now=at)
            if key is None:
                can_send_context = False
                return False
            can_send_context = bool(enriched and candidate.get("include_context")
                                    and context_events.session_permission(key.scopes, snapshot["profile"], self.settings))
            if definition is None:
                return candidate["selector_kind"] == "run"
            if any(candidate[f] != sub[f] for f in ("selector_kind", "selector_keys", "event_types")):
                return False
            return mcp_events.authorized(definition.authorize_delivery, self.inbox, key, keys, name, payload, at)
        with self.keystore.delivery_admission_guard():
            admission = self.inbox.admit_delivery(claim, sub, authorize=authorize, clock=self.clock)
            if admission == "retry":
                now = self.clock()
                self.inbox.finish_delivery(claim, now=now, outcome="retry", retry_at=now + 5,
                                           retry_authorize=authorize, expected=sub, retry_clock=self.clock)
            elif admission == "cancelled":
                self.inbox.finish_delivery(claim, now=self.clock(), outcome="cancelled")
        if admission != "admitted":
            return True
        if can_send_context:
            body, headers = enriched
        status = failure = None
        try:
            status, _ = self.post(sub["callback_url"], body, headers, timeout=5.0, max_response=4096)
        except Exception as exc:  # noqa: BLE001 - never emit network exception details or response bodies
            failure = exc
        error = delivery_health.category(status, failure)
        now = self.clock()
        if type(status) is int and 200 <= status < 300:
            self.inbox.finish_delivery(claim, now=now, outcome="delivered", response_code=status)
        elif (claim["attempts"] < MAX_ATTEMPTS and
              (status is None or status in (408, 429) or (type(status) is int and 500 <= status < 600))):
            with self.keystore.delivery_admission_guard():
                now = self.clock()
                self.inbox.finish_delivery(claim, now=now, outcome="retry",
                                           retry_at=now + RETRY_DELAYS_S[claim["attempts"] - 1],
                                           retry_authorize=authorize, expected=sub, retry_clock=self.clock,
                                           error=error)
        else:
            self.inbox.finish_delivery(claim, now=now, outcome="failed", error=error,
                                       response_code=status if type(status) is int else None)
        return True

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                processed = await asyncio.to_thread(self.tick)
            except Exception:  # noqa: BLE001 - let the lease expire; no raw exception or secret in log
                log.warning("MCP event worker tick failed; will retry")
                processed = False
            if processed:
                # Single worker with a bounded dispatch rate, even with a large backlog.
                delay = 0.1
            else:
                delay = 2.0
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
