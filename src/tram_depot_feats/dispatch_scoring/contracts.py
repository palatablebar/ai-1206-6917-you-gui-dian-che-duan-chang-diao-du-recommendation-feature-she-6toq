"""Contracts for per-trip dispatch scoring and normal/degraded/manual triage."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class DispatchStatus(str, Enum):
    """Per-trip dispatch verdict returned by the segment-yard feature service."""

    NORMAL = "NORMAL"
    DEGRADED = "DEGRADED"
    MANUAL_REVIEW = "MANUAL_REVIEW"

    # Common external spellings accepted as aliases of the canonical verdict.
    MANUAL = "MANUAL_REVIEW"
    PENDING_MANUAL = "MANUAL_REVIEW"
    NEEDS_MANUAL = "MANUAL_REVIEW"
    REVIEW = "MANUAL_REVIEW"


# Canonical Chinese labels used by dispatch operator consoles.
STATUS_ZH_LABELS: Mapping[str, str] = {
    "NORMAL": "正常",
    "DEGRADED": "降级",
    "MANUAL_REVIEW": "待人工确认",
}

# Maps loose request/input tokens (English and Chinese) onto canonical statuses.
STATUS_ALIASES: Mapping[str, str] = {
    "normal": "NORMAL",
    "ok": "NORMAL",
    "healthy": "NORMAL",
    "nominal": "NORMAL",
    "正常": "NORMAL",
    "正常分": "NORMAL",
    "degraded": "DEGRADED",
    "degrade": "DEGRADED",
    "partial": "DEGRADED",
    "fallback": "DEGRADED",
    "降级": "DEGRADED",
    "降级分": "DEGRADED",
    "manual_review": "MANUAL_REVIEW",
    "manual": "MANUAL_REVIEW",
    "manual_confirm": "MANUAL_REVIEW",
    "manual_confirmation": "MANUAL_REVIEW",
    "pending_manual": "MANUAL_REVIEW",
    "needs_manual": "MANUAL_REVIEW",
    "review": "MANUAL_REVIEW",
    "待人工确认": "MANUAL_REVIEW",
    "人工确认": "MANUAL_REVIEW",
    "转人工": "MANUAL_REVIEW",
}


def normalize_status_token(token: Any) -> str | None:
    """Resolve a loose status token (enum, English alias, or Chinese label)."""
    if token is None:
        return None
    if isinstance(token, DispatchStatus):
        return token.value
    text = str(token).strip().lower()
    if not text:
        return None
    if text in STATUS_ZH_LABELS:
        return text.upper() if text.upper() in STATUS_ZH_LABELS else STATUS_ALIASES.get(text)
    return STATUS_ALIASES.get(text)


@dataclass(frozen=True)
class DispatchScorePolicyConfig:
    """Thresholds and weights for the transparent dispatch score / triage policy."""

    # A standardized channel at |z| >= z_tolerance contributes zero timing health.
    z_tolerance: float = 3.0
    # OOD energy threshold used when the frame only carries the mux energy score.
    ood_energy_threshold: float = 16.0
    # Final readiness blend: timing (Welford schedule features), signal availability,
    # turnout position, and interlocking aspect/lock safety.
    weight_timing: float = 0.30
    weight_signal: float = 0.40
    weight_position: float = 0.15
    weight_interlocking: float = 0.15
    # Availability score blend (the explicit "可用评分" surface).
    availability_weight_signal: float = 0.55
    availability_weight_position: float = 0.15
    availability_weight_interlocking: float = 0.30
    # Signal health floor multipliers per resolution tier.
    tier_signal_base: Mapping[str, float] = field(
        default_factory=lambda: {
            "L1_LIVE": 1.0,
            "L2_NEIGHBOR": 0.88,
            "L3_BASELINE": 0.70,
            "OOD_REJECTED": 0.10,
        }
    )
    # Evidence confidence discounts the ranking score for fallback-derived frames.
    tier_confidence: Mapping[str, float] = field(
        default_factory=lambda: {
            "L1_LIVE": 1.0,
            "L2_NEIGHBOR": 0.90,
            "L3_BASELINE": 0.75,
            "OOD_REJECTED": 0.25,
        }
    )
    # Aspect severity >= this value (STOP/R/unknown) forces manual confirmation.
    manual_aspect_severity: float = 1.0
    # lock_integrity below this value (route unlocked) forces manual confirmation.
    manual_lock_integrity_below: float = 0.5
    # Timing channel coverage below this ratio is too thin for automatic scoring.
    manual_min_timing_coverage: float = 0.5
    # A history-bearing tram on outage whose turnout position health is below this
    # cannot be safely ranked from fallback evidence alone -> manual confirmation.
    history_outage_manual_position_health: float = 0.40
    # Sanitized null count at/above this marks the frame as degraded.
    degraded_sanitized_null_threshold: int = 1
    # Confidence penalty per sanitized null / missing timing channel.
    null_confidence_penalty: float = 0.02
    missing_channel_confidence_penalty: float = 0.08

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "DispatchScorePolicyConfig":
        """Build policy config from the ``dispatch_scoring`` policy section."""
        if not raw:
            return cls()

        def _weights(prefix: str, defaults: tuple[float, ...]) -> tuple[float, ...]:
            block = raw.get(prefix)
            if isinstance(block, Mapping):
                keys = ("timing", "signal", "position", "interlocking")
                return tuple(float(block.get(k, d)) for k, d in zip(keys, defaults))
            if isinstance(block, (list, tuple)) and len(block) >= 4:
                return tuple(float(v) for v in block[:4])
            return defaults

        main_weights = _weights("weights", (0.30, 0.40, 0.15, 0.15))
        avail_block = raw.get("availability_weights")
        if isinstance(avail_block, Mapping):
            avail_weights = (
                float(avail_block.get("signal", 0.55)),
                float(avail_block.get("position", 0.15)),
                float(avail_block.get("interlocking", 0.30)),
            )
        elif isinstance(avail_block, (list, tuple)) and len(avail_block) >= 3:
            avail_weights = tuple(float(v) for v in avail_block[:3])  # type: ignore[assignment]
        else:
            avail_weights = (0.55, 0.15, 0.30)

        tier_base_raw = raw.get("tier_signal_base")
        tier_conf_raw = raw.get("tier_confidence")
        tier_signal_base = dict(cls().tier_signal_base)
        tier_confidence = dict(cls().tier_confidence)
        if isinstance(tier_base_raw, Mapping):
            tier_signal_base.update({str(k): float(v) for k, v in tier_base_raw.items()})
        if isinstance(tier_conf_raw, Mapping):
            tier_confidence.update({str(k): float(v) for k, v in tier_conf_raw.items()})

        return cls(
            z_tolerance=float(raw.get("z_tolerance", 3.0)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", 16.0)),
            weight_timing=main_weights[0],
            weight_signal=main_weights[1],
            weight_position=main_weights[2],
            weight_interlocking=main_weights[3],
            availability_weight_signal=avail_weights[0],
            availability_weight_position=avail_weights[1],
            availability_weight_interlocking=avail_weights[2],
            tier_signal_base=tier_signal_base,
            tier_confidence=tier_confidence,
            manual_aspect_severity=float(raw.get("manual_aspect_severity", 1.0)),
            manual_lock_integrity_below=float(raw.get("manual_lock_integrity_below", 0.5)),
            manual_min_timing_coverage=float(raw.get("manual_min_timing_coverage", 0.5)),
            history_outage_manual_position_health=float(
                raw.get("history_outage_manual_position_health", 0.40)
            ),
            degraded_sanitized_null_threshold=int(
                raw.get("degraded_sanitized_null_threshold", 1)
            ),
            null_confidence_penalty=float(raw.get("null_confidence_penalty", 0.02)),
            missing_channel_confidence_penalty=float(
                raw.get("missing_channel_confidence_penalty", 0.08)
            ),
        )

    def tier_signal_base_for(self, tier: str) -> float:
        """Return signal readiness base for a mux tier, defaulting conservatively."""
        return float(self.tier_signal_base.get(str(tier), 0.5))

    def tier_confidence_for(self, tier: str) -> float:
        """Return ranking confidence multiplier for a mux tier."""
        return float(self.tier_confidence.get(str(tier), 0.6))


@dataclass(frozen=True)
class DispatchScoreResult:
    """JSON-ready per-trip dispatch score with verdict, components, and audit linkage."""

    tram_id: str
    status: str
    score: float
    score_01: float
    availability_score: float
    confidence: float
    timing_score: float
    signal_score: float
    position_score: float
    interlocking_score: float
    dispatch_logit: float | None
    reasons: tuple[str, ...]
    manual_reasons: tuple[str, ...]
    degraded_reasons: tuple[str, ...]
    gates: dict[str, Any] = field(default_factory=dict)
    factors: dict[str, Any] = field(default_factory=dict)
    participants: tuple[str, ...] = ()
    history_event_count: int = 0
    has_history_events: bool = False
    history_incident_count: int = 0
    fallback_tier: str = "L1_LIVE"
    fallback_used: bool = False
    ood_judged: bool = False
    ood_rejected: bool = False
    ood_score: float = 0.0
    request_id: str | None = None
    dispatchable: bool = True
    requires_manual: bool = False
    deduped: bool = False
    audit_seq: int | None = None
    audit_frame_id: str | None = None
    policy_version: str = "dispatch-scoring-v1"

    @property
    def status_zh(self) -> str:
        """Return the Chinese operator label for the canonical status."""
        return STATUS_ZH_LABELS.get(self.status, self.status)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the score result to a JSON-ready dictionary."""
        return {
            "tram_id": self.tram_id,
            "request_id": self.request_id,
            "status": self.status,
            "status_zh": self.status_zh,
            # Common aliases so downstream callers can read either vocabulary.
            "verdict": self.status,
            "grade": self.status,
            "classification": self.status,
            "score": round(float(self.score), 4),
            "score_01": round(float(self.score_01), 6),
            "normalized_score": round(float(self.score_01), 6),
            "availability_score": round(float(self.availability_score), 6),
            "confidence": round(float(self.confidence), 6),
            "timing_score": round(float(self.timing_score), 6),
            "signal_score": round(float(self.signal_score), 6),
            "position_score": round(float(self.position_score), 6),
            "interlocking_score": round(float(self.interlocking_score), 6),
            "dispatch_logit": self.dispatch_logit,
            "reasons": list(self.reasons),
            "manual_reasons": list(self.manual_reasons),
            "degraded_reasons": list(self.degraded_reasons),
            "gates": dict(self.gates),
            "factors": dict(self.factors),
            "participants": list(self.participants),
            "history_event_count": self.history_event_count,
            "has_history_events": self.has_history_events,
            "history_incident_count": self.history_incident_count,
            "fallback_tier": self.fallback_tier,
            "fallback_used": self.fallback_used,
            "ood_judged": self.ood_judged,
            "ood_rejected": self.ood_rejected,
            "ood_score": round(float(self.ood_score), 4),
            "dispatchable": bool(self.dispatchable),
            "requires_manual": bool(self.requires_manual),
            "review_required": bool(self.requires_manual),
            "manual_review": bool(self.requires_manual),
            "deduped": bool(self.deduped),
            "audit_seq": self.audit_seq,
            "audit_frame_id": self.audit_frame_id,
            "policy_version": self.policy_version,
        }
