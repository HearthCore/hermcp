"""Single durable outbox worker; bounded, at-least-once delivery of signals only."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Callable

from . import mcp_events, mcp_events_transport
from .subscriptions import revalidate_subscription

log = logging.getLogger("hermcp.events")
MAX_ATTEMPTS = 5
RETRY_DELAYS_S = (5, 15, 60, 300)


class DeliveryWorker:
    def __init__(self, inbox, keystore, *, post: Callable = mcp_events_transport.post,
                 clock: Callable = time.time):
        self.inbox, self.keystore, self.post, self.clock = inbox, keystore, post, clock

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
        if sub is None or not revalidate_subscription(sub, self.keystore, self.inbox, now=now):
            self.inbox.finish_delivery(claim, now=now, outcome="cancelled")
            return True
        try:
            payload = json.loads(claim["payload"])
            if (set(payload) != {"run_id", "profile", "status"} or payload["run_id"] != sub["run_id"]
                    or payload["profile"] != sub["profile"]):
                raise ValueError("Invalid outbox payload")
            observed_at = datetime.fromisoformat(claim["event_timestamp"].replace("Z", "+00:00")).timestamp()
            event = mcp_events.run_settled(payload["run_id"], payload["profile"], payload["status"], observed_at)
            body, headers = mcp_events.signed_delivery(sub["id"], sub["signing_secret"], event, int(self.clock()))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.inbox.finish_delivery(claim, now=self.clock(), outcome="failed")
            return True
        # Re-read current subscription and key immediately before the send. Do not send if
        # a refresh, unsubscribe, lease expiry or credential change happened during preparation.
        now = self.clock()
        fresh = self.inbox.get_subscription(sub["id"], owner_key_id=sub["owner_key_id"], now=now)
        if (fresh != sub or not revalidate_subscription(sub, self.keystore, self.inbox, now=now)
                or not self.inbox.delivery_claim_current(claim, now=now)):
            if fresh is not None and fresh != sub and revalidate_subscription(fresh, self.keystore, self.inbox, now=now):
                self.inbox.finish_delivery(claim, now=now, outcome="retry", retry_at=now + 5)
            else:
                self.inbox.finish_delivery(claim, now=now, outcome="cancelled")
            return True
        status = None
        try:
            status, _ = self.post(sub["callback_url"], body, headers, timeout=5.0, max_response=4096)
        except Exception:  # noqa: BLE001 - never emit network exception details or response bodies
            pass
        now = self.clock()
        if type(status) is int and 200 <= status < 300:
            self.inbox.finish_delivery(claim, now=now, outcome="delivered", response_code=status)
        elif (claim["attempts"] < MAX_ATTEMPTS and
              (status is None or status in (408, 429) or (type(status) is int and 500 <= status < 600))):
            self.inbox.finish_delivery(claim, now=now, outcome="retry",
                                       retry_at=now + RETRY_DELAYS_S[claim["attempts"] - 1])
        else:
            self.inbox.finish_delivery(claim, now=now, outcome="failed",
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
