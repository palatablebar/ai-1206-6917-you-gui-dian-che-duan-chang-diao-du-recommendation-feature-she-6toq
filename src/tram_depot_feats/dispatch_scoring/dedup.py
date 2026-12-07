"""Idempotency-key resolution so one logical request is audited once across paths."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

# Request fields that carry a caller-supplied idempotency / retry correlation key.
REQUEST_KEY_FIELDS: tuple[str, ...] = (
    "request_id",
    "requestId",
    "idempotency_key",
    "idempotencyKey",
    "idempotency-key",
    "request_key",
    "requestKey",
    "dedup_key",
    "dedupKey",
    "client_request_id",
    "clientRequestId",
    "client_req_id",
)


def resolve_request_key(request: Mapping[str, Any] | None) -> str | None:
    """Return the stable idempotency key embedded in a single/batch request.

    The same logical trip request retried through the single-frame endpoint and
    inside a batch payload must carry the same key; the hub uses it to suppress
    duplicate audit records.
    """
    if not isinstance(request, Mapping):
        return None
    for field_name in REQUEST_KEY_FIELDS:
        value = request.get(field_name)
        if value is None:
            continue
        text = str(value).strip()
        if text and text.lower() not in {"null", "none", "undefined"}:
            return text
    return None


def canonical_request_fingerprint(request: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint of a request payload for content dedup."""
    canonical = json.dumps(
        request,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:24]


def resolve_dedup_key(request: Mapping[str, Any] | None) -> str | None:
    """Resolve an explicit key, or a content fingerprint when dedupe is requested."""
    explicit = resolve_request_key(request)
    if explicit is not None:
        return f"req:{explicit}"
    if isinstance(request, Mapping) and bool(request.get("idempotent") or request.get("dedupe")):
        return f"fp:{canonical_request_fingerprint(request)}"
    return None
