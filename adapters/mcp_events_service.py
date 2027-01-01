"""Authenticated MCP Events RPC service and signed callback verification."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import threading
from datetime import datetime, timezone
from typing import Callable

from . import context_events, mcp_events, mcp_events_transport, session_return
from .subscriptions import bind_subscription, owner_fingerprint
from ..registry import ToolError


class CallbackVerificationError(Exception):
    """Callback challenge could not be verified; safe for categorized RPC reporting."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class EventsService:
    def __init__(self, inbox, keystore, *, post: Callable = mcp_events_transport.post,
                 clock: Callable = time.time, challenge_ttl: float = 30.0,
                 verification_ttl: float = 300.0, default_ttl: float = 86400.0,
                 max_ttl: float = 30 * 86400, lifecycle_ready: Callable[[], bool] | None = None,
                 on_reject: Callable | None = None):
        self.inbox, self.keystore, self.post, self.clock = inbox, keystore, post, clock
        self.challenge_ttl, self.verification_ttl = challenge_ttl, verification_ttl
        self.default_ttl, self.max_ttl = default_ttl, max_ttl
        self._verified: dict[tuple[str, str, str, str], float] = {}
        self._verification_lock = threading.Lock()
        self.lifecycle_ready = lifecycle_ready
        # Optional categorical diagnostic sink for rejected subscribes; None keeps behaviour identical.
        self.on_reject = on_reject

    def list(self, principal):
        record = self._record(principal)
        if record is None:
            return None
        result = mcp_events.catalog()
        from . import lifecycle_events

        allowed = self._available_lifecycle(record)
        events = []
        for entry in result["events"]:
            name = entry["name"]
            if name not in lifecycle_events.STATUSES:
                events.append(entry)
            elif name in allowed:
                if name == lifecycle_events.AVAILABILITY_CHANGED:
                    targets = allowed[name]
                    schema = entry["inputSchema"]
                    props = schema["properties"]
                    # Never mutate the shared catalog's schema when only one
                    # target has a producer baseline.
                    visible_status = frozenset().union(*(lifecycle_events.TARGET_STATUSES[t] for t in targets))
                    entry = {**entry, "inputSchema": {**schema, "properties": {
                        **props, "target_kind": {**props["target_kind"], "enum": sorted(targets)},
                        "to_status": {**props["to_status"], "enum": sorted(visible_status)}}}}
                events.append(entry)
        result["events"] = events
        return result

    def _available_lifecycle(self, record):
        from . import lifecycle_events

        if not lifecycle_events.can_monitor(record) or not self.lifecycle_ready:
            return {}
        if not mcp_events.authorized(self.lifecycle_ready):
            return {}
        return lifecycle_events.available_sources(self.inbox)

    def _require_lifecycle(self, record, types, keys) -> None:
        from . import lifecycle_events

        requested = set(types) & lifecycle_events.STATUSES.keys()
        if not requested:
            return
        available = self._available_lifecycle(record)
        for name in requested:
            if (name not in available or name == lifecycle_events.AVAILABILITY_CHANGED
                    and keys.get("target_kind") not in available[name]):
                raise PermissionError("lifecycle producer unavailable or baseline not initialized")

    def _record(self, principal):
        if principal is None:
            return None
        try:
            record = self.keystore.get(principal.id)
        except Exception:  # noqa: BLE001 - unavailable key store is denied
            return None
        now = self.clock()
        if record.id != principal.id or record.disabled or record.expired(now):
            return None
        if principal.key_fingerprint and not hmac.compare_digest(principal.key_fingerprint, owner_fingerprint(record.hash)):
            return None
        if (record.scopes.to_dict() != principal.scopes.to_dict()
                or "inbox" not in record.scopes.toolsets and "*" not in record.scopes.toolsets
                or any(name in record.scopes.deny_tools for name in ("inbox_poll", "events/list", "events/subscribe"))):
            return None
        return record

    @staticmethod
    def _subscription_id(owner_id, callback_url, name, args):
        identity = json.dumps([owner_id, callback_url, name, args], sort_keys=True, separators=(",", ":"))
        return "sub_" + hashlib.sha256(identity.encode()).hexdigest()

    def subscribe(self, principal, params: dict):
        try:
            return self._subscribe_impl(principal, params)
        except (ValueError, PermissionError) as exc:
            # A rejected subscribe returns an unlogged JSON-RPC error in an HTTP 200 body. Let an
            # optional sink record *categorical shape only* (no values); never change the outcome.
            if self.on_reject is not None:
                try:
                    self.on_reject(principal, params, exc)
                except Exception:  # noqa: BLE001 - a diagnostic must never alter the real error
                    pass
            raise

    def _subscribe_impl(self, principal, params: dict):
        record = self._record(principal)
        if not record:
            raise PermissionError("events scope required")
        if not isinstance(params, dict):
            raise ValueError("invalid event parameters")
        if params.get("cursor") is not None:
            raise ValueError("event replay cursor is not supported")
        name, args, typed = self._selection(record, params)
        include_context = params.get("includeContext", False)
        if type(include_context) is not bool:
            raise ValueError("includeContext must be boolean")
        # The raw top-level includeContext stays exactly as it was. The advertised optional per-event
        # argument (``include_context``) is a request option carried in the catalog-shaped
        # ``arguments``; it can only add the opt-in, and only for an event that actually offers a
        # snapshot. A label there is not a selector key, so it never reaches ``selector_keys``.
        argued = typed[4]          # None = absent, True/False = present with that boolean value
        if argued is not None:
            # Flat events carry the label in ``arguments``; the native run path has no eventTypes
            # tuple, so its single event is the run event itself. Both must be honoured or refused
            # the same way -- the run event is snapshot-capable, a plain kanban/turn label is not.
            labelled_types = typed[2] if typed[2] is not None else (name,)
            if any(t not in context_events.SUPPORTED for t in labelled_types):
                raise ValueError("include_context is not supported for these event types")
            # Two opt-in signals (raw top-level includeContext and the argued include_context) must
            # never silently override each other: if both are present with different boolean values,
            # fail closed instead of picking one.
            if "includeContext" in params and include_context != argued:
                raise ValueError("include_context conflicts with includeContext")
            if argued:
                include_context = True
        delivery = params.get("delivery")
        now = self.clock()
        if typed[0] is None:
            run_id, profile = args["run_id"], args["profile"]
            watch = self.inbox.get_watch(run_id)
            if (not watch or watch.get("run_id") != run_id or watch.get("profile") != profile
                    or watch.get("key_id") != record.id or watch.get("expires_at", 0) <= now):
                raise PermissionError("run is not an owned watch")
        else:
            kind, keys, types, definition, _ = typed
            self._require_lifecycle(record, types or (), keys)
            if not mcp_events.authorized(definition.authorize_subscribe, self.inbox, record, keys, types, now):
                raise PermissionError("selector is not authorized")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise ValueError("webhook delivery required")
        canonical = self._callback_url(delivery.get("url"))
        secret = delivery.get("secret")
        mcp_events.decode_secret(secret)
        sub_id = self._subscription_id(record.id, canonical, name, args)
        now = self.clock()
        ttl = params.get("ttlMs")
        if ttl is None:
            expires_at = now + self.default_ttl
        elif type(ttl) is not int or ttl <= 0:
            raise ValueError("ttlMs must be a positive integer or null")
        else:
            expires_at = now + min(ttl, int(self.max_ttl * 1000)) / 1000
        # The independent subscription TTL must be able to outlive the watched run's TTL
        # so a still-authorized client can receive the watch-expired terminal signal.
        expires_at = min(expires_at, now + self.max_ttl)
        if record.expires is not None:
            expires_at = min(expires_at, record.expires)
        generation = owner_fingerprint(record.hash)
        secret_fingerprint = hashlib.sha256(mcp_events.decode_secret(secret)).hexdigest()
        cache_key = (record.id, canonical, generation, secret_fingerprint)
        with self._verification_lock:
            self._verified = {k: v for k, v in self._verified.items() if v > now}
            cached = cache_key in self._verified
        if not cached:
            self._verify(sub_id, canonical, secret)
            with self._verification_lock:
                if len(self._verified) >= 1024:
                    self._verified.pop(min(self._verified, key=self._verified.get))
                self._verified[cache_key] = self.clock() + self.verification_ttl
        # The challenge may have taken seconds. Re-read key generation, scopes and watch.
        now = self.clock()
        fresh = self._record(principal)
        if fresh is None or not hmac.compare_digest(owner_fingerprint(fresh.hash), generation) or expires_at <= now:
            raise PermissionError("subscription authorization expired or changed")
        session = None
        # Before the upsert overwrites it: is this a refresh, and since when may deliveries have been lost?
        refreshed = self.inbox.refresh_point(owner_key_id=fresh.id, subscription_id=sub_id, now=now,
                                             run_id=args["run_id"] if typed[0] is None else None)
        try:
            if typed[0] is None:
                # bind_subscription returns the stored subscription id (it may adopt an existing
                # row when the same owner re-subscribes the same run with a fresh callback URL), so
                # the id we return to the client is the one actually persisted.
                bound = bind_subscription(self.inbox, fresh, run_id=args["run_id"], profile=args["profile"],
                                          callback_url=canonical, signing_secret=secret, expires_at=expires_at,
                                          subscription_id=sub_id, now=now, include_context=include_context)
                if not bound:
                    raise PermissionError("subscription authorization changed")
                sub_id = bound
            else:
                kind, keys, types, definition, _ = typed
                self._require_lifecycle(fresh, types, keys)
                if not mcp_events.authorized(definition.authorize_subscribe, self.inbox, fresh, keys, types, now):
                    raise PermissionError("subscription authorization changed")
                if kind in session_return.ROOT_KEYS:
                    session = session_return.subscription_identity(self.inbox, keys, kind)
                    if session is None:
                        raise PermissionError("session lineage unavailable")
                self.inbox.upsert_subscription(reasons=args.get("reasons"),
                                               subscription_id=sub_id, owner_key_id=fresh.id,
                                               key_fingerprint=generation, callback_url=canonical,
                                               signing_secret=secret, expires_at=expires_at, now=now,
                                               selector_kind=kind, selector_keys=keys, event_types=types, include_context=include_context)
        except ToolError as exc:
            if exc.code == "subscription_denied":
                raise PermissionError("run is not an owned watch") from None
            raise ValueError("subscription invalid or conflicts with an existing run subscription") from None
        refresh = datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z")
        result = {"id": sub_id, "refreshBefore": refresh, "cursor": None,
                  "truncated": self.inbox.delivery_gap(sub_id, since=refreshed, now=now)}
        if refreshed is not None:
            # hermcp never suspends a subscription, so `active` stays true while it is registered.
            health = self.inbox.delivery_health(sub_id)
            result["deliveryStatus"] = {
                "active": True, "lastDeliveryAt": health["lastDeliveryAt"], "lastError": health["lastError"],
                **({"failedSince": health["failedSince"]} if health["lastError"] else {})}
        if session is not None:
            result["session"] = session
        if typed[0] is not None and "reasons" in args:
            result["reasons"] = args["reasons"]
        return result

    def unsubscribe(self, principal, params: dict):
        record = self._record(principal)
        if not record or "events/unsubscribe" in record.scopes.deny_tools:
            raise PermissionError("events scope required")
        if not isinstance(params, dict):
            raise ValueError("invalid event parameters")
        name, args, _typed = self._selection(record, params)
        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise ValueError("webhook delivery required")
        canonical = self._callback_url(delivery.get("url"))
        sub_id = self._subscription_id(record.id, canonical, name, args)
        self.inbox.unsubscribe(sub_id, owner_key_id=record.id)
        return {}

    @staticmethod
    def _selection(record, params):
        """``_parse_selection``, with wrongly typed parameters answered like any other invalid ones."""
        if not isinstance(params, dict):
            raise ValueError("unsupported event or arguments")
        try:
            return EventsService._parse_selection(record, params)
        except (TypeError, AttributeError) as exc:
            raise ValueError("unsupported event or arguments") from exc

    @staticmethod
    def _approval_selector_hint(name):
        """Static key alternatives only: never reflect request values or change validation."""
        if not isinstance(name, str) or not name.startswith("hermes.approval."):
            return ""
        alternatives = mcp_events.FLAT_SELECTORS.get(name)
        if not alternatives:
            return ""
        keys = " or ".join(" + ".join(keys) for keys in alternatives)
        return f"; accepted approval selector keys: {keys} (nonempty string identifiers, no wildcards)"

    @staticmethod
    def _parse_selection(record, params):
        """``(name, arguments, typed)``; ``typed`` is ``(kind, keys, types, definition, argued)``.

        ``argued`` is the tri-state of the advertised optional per-event argument
        ``include_context`` (see ``mcp_events.selector_labels``): ``None`` when absent,
        ``True``/``False`` when present with that value. It is a request option: it never enters the
        selector, the subscription identity or the filed-event mapping.
        """
        name, args = params.get("name"), params.get("arguments")
        # Only the catalog-shaped approval request gets this hint. The legacy typed selector
        # and mixed-envelope errors keep their existing diagnostic and authorization paths.
        approval_hint = (EventsService._approval_selector_hint(name)
                         if "selector" not in params and "eventTypes" not in params else "")
        reasons = None
        if name == session_return.UPDATED and isinstance(args, dict) and "reasons" in args:
            # A filter, not a selector key: normalized here so equivalent lists are one subscription.
            reasons = session_return.normalize_reasons(args["reasons"])
            args = {key: value for key, value in args.items() if key != "reasons"}
        kind = mcp_events.flat_selector_kind(name, args)
        # The label travels inside the catalog-shaped arguments; drop it before it can be a key.
        # A malformed label (non-boolean) is refused here rather than coerced. Tri-state: None =
        # absent (typed requests carry no ``arguments`` at all), True/False = present with that value.
        labels = mcp_events.selector_labels(args) if isinstance(args, dict) else (args, None)
        if labels is None:
            raise ValueError("unsupported event or arguments" + approval_hint)
        argued, labelled = labels
        if kind and "selector" not in params and "eventTypes" not in params:
            # Same identity, authorization, storage and revocation as the typed request.
            params = {"selector": {"kind": kind, "keys": argued}, "eventTypes": [name]}
        if "selector" in params or "eventTypes" in params:
            selector, types = params.get("selector"), params.get("eventTypes")
            if ("name" in params or "arguments" in params or not isinstance(selector, dict)
                    or set(selector) != {"kind", "keys"} or not isinstance(types, list)):
                raise ValueError("exact selector and explicit eventTypes required")
            kind, keys = selector["kind"], selector["keys"]
            # The raw selector slot is semantic: a label there is not what the catalog advertises.
            if mcp_events.OPT_IN_KEY in keys:
                raise ValueError("unsupported selector or event types")
            try:
                definition = mcp_events.validated_selector(kind, keys, types)
            except ValueError as exc:
                if approval_hint:
                    raise ValueError(str(exc) + approval_hint) from exc
                raise
            types = tuple(sorted(set(types)))
            identity = {"selector": {"kind": kind, "keys": keys}, "eventTypes": types}
            if reasons is not None:
                identity["reasons"] = reasons  # part of the subscription identity; absent keeps old ids
            return None, identity, (
                kind, keys, types, definition, labelled)
        if name != mcp_events.RUN_SETTLED or set(argued) != {"run_id", "profile"}:
            raise ValueError("unsupported event or arguments" + approval_hint)
        run_id, profile = args["run_id"], args["profile"]
        if not isinstance(run_id, str) or not isinstance(profile, str) or not record.scopes.profile_allowed(profile):
            raise PermissionError("event arguments are not authorized")
        mcp_events._identifier(run_id)
        mcp_events._identifier(profile)
        return name, argued, (None, argued, None, None, labelled)

    @staticmethod
    def _callback_url(url):
        try:
            canonical, _, _, _ = mcp_events_transport.canonicalize_url(url)
        except mcp_events_transport.TransportError:
            raise ValueError("invalid HTTPS callback URL") from None
        if len(canonical) > 2048:
            raise ValueError("invalid HTTPS callback URL")
        return canonical

    def _verify(self, subscription_id: str, url: str, secret: str):
        challenge = secrets.token_urlsafe(32)
        payload = {"type": "verification", "challenge": challenge}
        body, headers = mcp_events.signed_delivery(
            subscription_id[:256], secret, payload, int(self.clock()),
            verification_id="msg_verification_" + secrets.token_hex(16))
        try:
            status, response = self.post(url, body, headers, timeout=self.challenge_ttl, max_response=4096)
        except Exception as exc:  # noqa: BLE001 - don't expose transport details or callback data
            raise CallbackVerificationError("timeout" if "timed out" in str(exc).lower() else "challenge_failed") from None
        if not 200 <= status < 300:
            raise CallbackVerificationError("challenge_failed")
        try:
            echoed = json.loads(response).get("challenge")
        except (ValueError, AttributeError, UnicodeDecodeError):
            echoed = None
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
            raise CallbackVerificationError("challenge_failed")
