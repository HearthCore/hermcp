"""Categorical, value-free shape evidence for rejected ``events/subscribe`` requests.

Why: a rejected subscribe only returns a JSON-RPC error in an HTTP 200 body and is never audited,
so a real client failure ("generic task-service error") leaves no server-side trace. This module
builds a *diagnostic record* that says which containers were present and how the opt-in looked,
without ever copying a request value.

Hard rules (enforced by construction and tests):
- Never emit a request value: no run_id, profile, card, workstream, job, session, key id/name,
  callback URL, signing secret, token or arbitrary key name.
- Only emit: booleans for "present", a short fixed type label, a fixed enum for ``delivery.mode``
  and the top-level ``eventTypes`` length bucket, and a categorical ``reason`` from a fixed set.
- The classifier is pure; bounding (rate/verbosity) lives in the sink, not here.
"""
from __future__ import annotations

# Fixed categorical reasons; anything else collapses to "other". Keeping this closed stops a
# future validation message from leaking specifics through the diagnostic by accident.
REASONS = frozenset({
    "not_object", "cursor_present", "unsupported_shape", "selector_and_name",
    "selector_keys_label", "selector_invalid", "include_context_not_supported",
    "include_context_not_bool", "include_context_conflict", "include_context_shape",
    "includeContext_not_bool", "delivery_not_webhook", "ttl_invalid",
    "run_not_owned_watch", "selector_not_authorized", "events_scope_required",
    "callback_invalid", "secret_invalid", "conflict", "subscription_identity_conflict", "other",
})

# Type labels only -- never the value. bool is checked before int because bool is an int subclass.
def _type(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if value is None:
        return "null"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "other"


def shape(params) -> dict:
    """Build categorical shape evidence from a subscribe request, without any request value."""
    if not isinstance(params, dict):
        return {"is_object": False, "reason_hint": "not_object"}

    arguments = params.get("arguments")
    selector = params.get("selector")
    sel_keys = selector.get("keys") if isinstance(selector, dict) else None
    delivery = params.get("delivery")
    mode = delivery.get("mode") if isinstance(delivery, dict) else None
    types = params.get("eventTypes")

    # Where does the opt-in appear, and as what type? Presence + type label only.
    def _optin(container):
        if isinstance(container, dict) and "include_context" in container:
            return {"present": True, "type": _type(container.get("include_context"))}
        return {"present": False}

    flat_vs_typed = ("none"
                     if "selector" not in params and "arguments" not in params
                     else "typed" if isinstance(selector, dict)
                     else "flat" if isinstance(arguments, dict)
                     else "mixed")
    return {
        "is_object": True,
        "has_name": isinstance(params.get("name"), str),
        "has_arguments": "arguments" in params,
        "arguments_type": _type(arguments) if "arguments" in params else "absent",
        "has_selector": isinstance(selector, dict),
        "selector_keys_type": _type(sel_keys) if selector is not None else "absent",
        "has_eventTypes": isinstance(types, list),
        "eventTypes_len_bucket": ("0" if not isinstance(types, list) or not types
                                  else "1" if len(types) == 1 else "many"),
        "flat_vs_typed": flat_vs_typed,
        "include_context_in_arguments": _optin(arguments),
        "include_context_in_selector_keys": _optin(sel_keys),
        "includeContext_top_level": ({"present": True, "type": _type(params.get("includeContext"))}
                                     if "includeContext" in params else {"present": False}),
        "has_delivery": isinstance(delivery, dict),
        # delivery.mode is a fixed enum ("webhook" | "none" here); never other delivery fields.
        "delivery_mode": mode if mode in ("webhook", None) else "other",
        "has_ttlMs": "ttlMs" in params,
        "ttlMs_type": _type(params.get("ttlMs")) if "ttlMs" in params else "absent",
        "has_cursor": params.get("cursor") is not None,
    }


def categorise(reason: str) -> str:
    """Collapse an arbitrary validation message to a closed categorical reason."""
    if reason in REASONS:
        return reason
    text = (reason or "").lower()
    # Ordered, specific-first mappings. Each maps a *known* internal message to its category.
    table = (
        ("events scope required", "events_scope_required"),
        ("not an object", "not_object"),
        ("cursor", "cursor_present"),
        ("include_context is not supported", "include_context_not_supported"),
        ("include_context must be boolean", "include_context_not_bool"),
        ("includeContext must be boolean", "includeContext_not_bool"),
        ("unsupported selector or event types", "selector_invalid"),
        ("exact selector and explicit eventTypes required", "selector_and_name"),
        ("unsupported event or arguments", "unsupported_shape"),
        ("webhook delivery required", "delivery_not_webhook"),
        ("ttlMs", "ttl_invalid"),
        ("run is not an owned watch", "run_not_owned_watch"),
        ("selector is not authorized", "selector_not_authorized"),
        ("conflicts with an existing run subscription", "subscription_identity_conflict"),
        ("invalid HTTPS callback", "callback_invalid"),
        ("secret", "secret_invalid"),
        ("conflict", "conflict"),
    )
    for needle, label in table:
        if needle in text:
            return label
    return "other"
