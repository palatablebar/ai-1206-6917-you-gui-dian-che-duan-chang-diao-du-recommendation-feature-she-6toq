"""Deterministic per-trip dispatch scoring with normal/degraded/manual triage.

The scorer consumes the assembled feature frame (stream guard snapshot, canonical
interlocking, signal mux resolution, Welford standardization, projection logit)
and produces one transparent score plus a verdict.  The triage policy is the
single choke point shared by the single-trip and batch paths, so an OOD sensor
verdict can never downgrade into a NORMAL score on either route.

For trams that carry causal history events and hit a signal stream outage, the
resolved fallback sensor channels (L2 neighbor / L3 baseline) and the canonical
turnout position are both explicit factors of the availability score.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Mapping, Sequence

from tram_depot_feats.dispatch_scoring.contracts import (
    DispatchScorePolicyConfig,
    DispatchScoreResult,
    DispatchStatus,
    normalize_status_token,
)
from tram_depot_feats.dispatch_scoring.dedup import resolve_request_key


_SENSOR_CHANNELS: tuple[str, ...] = (
    "headway_sec",
    "dwell_sec",
    "turnout_temp_c",
    "axle_voltage_v",
    "track_circuit_ma",
)

_DEFAULT_SENSOR_MU: Mapping[str, float] = {
    "headway_sec": 325.0,
    "dwell_sec": 47.0,
    "turnout_temp_c": 22.0,
    "axle_voltage_v": 24.0,
    "track_circuit_ma": 310.0,
}

_DEFAULT_SENSOR_STD: Mapping[str, float] = {
    "headway_sec": 30.0,
    "dwell_sec": 7.0,
    "turnout_temp_c": 8.0,
    "axle_voltage_v": 2.5,
    "track_circuit_ma": 40.0,
}

_HISTORY_KEYS: tuple[str, ...] = (
    "historical_events",
    "history_events",
    "incident_history",
    "historical_incidents",
    "past_incidents",
    "past_events",
)

_INCIDENT_KEYWORDS: tuple[str, ...] = (
    "incident",
    "fault",
    "alarm",
    "error",
    "outage",
    "failure",
    "derail",
    "conflict",
    "故障",
    "事件",
    "报警",
    "断流",
    "异常",
)

_POSITION_NORMAL_TOKENS = {"NORMAL", "N", "0", "0.0"}
_POSITION_REVERSE_TOKENS = {"REVERSE", "R", "1", "1.0"}
_POSITION_MID_TOKENS = {"MID", "MIDDLE", "TRANSITION", "OUT_OF_CORRESPONDENCE", "2", "2.0"}


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if not math.isfinite(value):
        return lo
    return max(lo, min(hi, value))


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _z_health(z: float, tolerance: float) -> float:
    """Map a standardized deviation to [0,1] readiness (1 at the mean)."""
    tol = max(0.5, float(tolerance))
    return _clamp(1.0 - abs(float(z)) / tol)


def position_health(raw_position: Any, position_code: float, warnings: Sequence[str]) -> tuple[float, str]:
    """Score turnout position alignment in [0,1] and return a machine-readable code.

    NORMAL is the aligned route position.  REVERSE is a valid but non-default
    route pose (caution, still scored).  MID / transition / unknown positions are
    the weakest evidence because the point may be between correspondence states.
    """
    text = str(raw_position if raw_position is not None else "").strip().upper()
    if text in _POSITION_NORMAL_TOKENS:
        return 1.0, "POSITION_NORMAL"
    if text in _POSITION_REVERSE_TOKENS:
        return 0.72, "POSITION_REVERSE"
    if text in _POSITION_MID_TOKENS:
        return 0.35, "POSITION_MID_TRANSITION"
    code = _finite_float(position_code)
    code = 0.0 if code is None else code
    if code >= 0.999:
        return 0.72, "POSITION_REVERSE_CODE"
    if abs(code - 0.5) < 1e-9:
        if any("unknown_turnout_position" in str(w) for w in warnings):
            return 0.30, "POSITION_UNKNOWN_FALLBACK"
        return 0.35, "POSITION_MID_CODE"
    return _clamp(1.0 - 0.5 * code), "POSITION_ENCODED"


def count_history_incidents(request: Mapping[str, Any] | None) -> int:
    """Count explicit historical incident records and incident-typed stream events."""
    if not isinstance(request, Mapping):
        return 0
    count = 0
    for key in _HISTORY_KEYS:
        value = request.get(key)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, Mapping)):
            count += sum(1 for item in value if isinstance(item, Mapping))
    events = request.get("events")
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes, Mapping)):
        for evt in events:
            if not isinstance(evt, Mapping):
                continue
            haystack = " ".join(
                str(evt.get(k, "")) for k in ("event_kind", "kind", "type", "severity", "note")
            ).lower()
            meta = evt.get("metadata")
            if isinstance(meta, Mapping):
                haystack += " " + " ".join(str(v) for v in meta.values()).lower()
            if any(kw in haystack for kw in _INCIDENT_KEYWORDS):
                count += 1
    return count


class DispatchScorer:
    """Compute the dispatch score and triage verdict for one assembled frame."""

    def __init__(
        self,
        policy: DispatchScorePolicyConfig | Mapping[str, Any] | None = None,
        depot_baselines: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        if policy is None:
            self.policy = DispatchScorePolicyConfig()
        elif isinstance(policy, DispatchScorePolicyConfig):
            self.policy = policy
        else:
            self.policy = DispatchScorePolicyConfig.from_mapping(policy)
        self._baselines: dict[str, dict[str, float]] = {
            "DEFAULT": dict(_DEFAULT_SENSOR_MU)
        }
        if depot_baselines:
            for track_id, stats in depot_baselines.items():
                if isinstance(stats, Mapping):
                    self._baselines[str(track_id).upper()] = {
                        str(k): float(v) for k, v in stats.items() if _finite_float(v) is not None
                    }

    def _baseline_for_track(self, track_id: str) -> dict[str, float]:
        base = dict(_DEFAULT_SENSOR_MU)
        base.update({k: float(v) for k, v in _DEFAULT_SENSOR_STD.items()})
        specific = self._baselines.get(str(track_id).upper())
        if specific:
            # Track-specific channel means and explicit *_std keys override defaults.
            for key, value in specific.items():
                base[str(key)] = float(value)
        return base

    def _sensor_consistency(self, track_id: str, resolved: Mapping[str, Any]) -> tuple[float, dict[str, float]]:
        """Mean channel health of resolved readings against the track baseline."""
        baseline = self._baseline_for_track(track_id)
        health_by_channel: dict[str, float] = {}
        for channel in _SENSOR_CHANNELS:
            value = _finite_float(resolved.get(channel))
            if value is None:
                health_by_channel[channel] = 0.0
                continue
            mu = float(baseline.get(channel, _DEFAULT_SENSOR_MU[channel]))
            std_key = {
                "headway_sec": "headway_std",
                "dwell_sec": "dwell_std",
                "turnout_temp_c": "temp_std",
                "axle_voltage_v": "voltage_std",
                "track_circuit_ma": "current_std",
            }[channel]
            sigma = max(1.0, float(baseline.get(std_key, _DEFAULT_SENSOR_STD[channel])))
            z = (value - mu) / sigma
            health_by_channel[channel] = _z_health(z, self.policy.z_tolerance)
        return sum(health_by_channel.values()) / len(health_by_channel), health_by_channel

    def score_frame(
        self,
        frame: Mapping[str, Any],
        request: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        *,
        deduped: bool = False,
        audit_seq: int | None = None,
        audit_frame_id: str | None = None,
    ) -> DispatchScoreResult:
        """Score one serialized feature frame (the output of ``TramFeatureHub``)."""
        policy = self.policy
        mux = frame.get("signal_mux") if isinstance(frame.get("signal_mux"), Mapping) else {}
        interlocking = (
            frame.get("interlocking") if isinstance(frame.get("interlocking"), Mapping) else {}
        )
        guard = frame.get("stream_guard") if isinstance(frame.get("stream_guard"), Mapping) else {}
        welford = frame.get("welford") if isinstance(frame.get("welford"), Mapping) else {}
        projection = frame.get("projection") if isinstance(frame.get("projection"), Mapping) else {}
        raw_request = request if isinstance(request, Mapping) else {}
        raw_interlocking = (
            raw_request.get("interlocking")
            if isinstance(raw_request.get("interlocking"), Mapping)
            else {}
        )

        tram_id = str(frame.get("tram_id") or raw_request.get("tram_id") or "UNKNOWN")
        req_key = request_id or resolve_request_key(raw_request)

        tier = str(mux.get("tier") or "L1_LIVE")
        fallback_used = bool(mux.get("fallback_used", tier != "L1_LIVE"))
        ood_rejected_flag = bool(mux.get("ood_rejected", False))
        ood_reasons = tuple(str(r) for r in (mux.get("ood_reasons") or ()))
        ood_score = _finite_float(mux.get("ood_score")) or 0.0
        ood_judged = (
            tier == "OOD_REJECTED"
            or ood_rejected_flag
            or bool(ood_reasons)
            or ood_score > policy.ood_energy_threshold
        )

        track_id = str(mux.get("track_id") or interlocking.get("track_id") or "T-01")
        resolved = (
            mux.get("resolved_features")
            if isinstance(mux.get("resolved_features"), Mapping)
            else {}
        )
        coverage_channels = [
            ch for ch in _SENSOR_CHANNELS if _finite_float(resolved.get(ch)) is not None
        ]
        signal_coverage = len(coverage_channels) / len(_SENSOR_CHANNELS)
        consistency, channel_health = self._sensor_consistency(track_id, resolved)
        tier_base = policy.tier_signal_base_for(tier)
        signal_score = _clamp(tier_base * signal_coverage * consistency)

        # Turnout position and interlocking safety factors (always participate).
        position_code = _finite_float(interlocking.get("position_code"))
        position_code = 0.0 if position_code is None else position_code
        position_warnings = tuple(
            str(w) for w in (interlocking.get("compatibility_warnings") or ())
        )
        pos_health, pos_code = position_health(
            raw_interlocking.get("turnout_position"), position_code, position_warnings
        )
        aspect_severity = _finite_float(interlocking.get("aspect_severity"))
        aspect_severity = 0.0 if aspect_severity is None else aspect_severity
        aspect_health = _clamp(1.0 - aspect_severity)
        lock_integrity = _finite_float(interlocking.get("lock_integrity"))
        lock_integrity = 1.0 if lock_integrity is None else lock_integrity
        interlocking_score = _clamp(0.5 * aspect_health + 0.5 * _clamp(lock_integrity))

        # Welford timing health over channels that actually had observations.
        normalized = (
            welford.get("normalized_values")
            if isinstance(welford.get("normalized_values"), Mapping)
            else {}
        )
        missing_channels = tuple(str(c) for c in (welford.get("missing_channels") or ()))
        missing_set = set(missing_channels)
        timing_health_values: list[float] = []
        for channel, z_value in normalized.items():
            if str(channel) in missing_set:
                continue
            z = _finite_float(z_value)
            if z is None:
                continue
            timing_health_values.append(_z_health(z, policy.z_tolerance))
        timing_feature_count = len(normalized) or 4
        timing_coverage = (
            max(0, timing_feature_count - len(missing_set)) / max(1, timing_feature_count)
        )
        timing_score = (
            sum(timing_health_values) / len(timing_health_values)
            if timing_health_values
            else 0.0
        )

        history_event_count = int(guard.get("kept_event_count") or 0)
        explicit_history = sum(
            1
            for key in _HISTORY_KEYS
            if isinstance(raw_request.get(key), Sequence)
            and not isinstance(raw_request.get(key), (str, bytes, Mapping))
        )
        history_incident_count = count_history_incidents(raw_request)
        has_history = history_event_count > 0 or explicit_history > 0

        # Evidence confidence discounts ranking scores built on fallback/partial data.
        confidence = policy.tier_confidence_for(tier)
        confidence *= _clamp(
            1.0 - policy.missing_channel_confidence_penalty * len(missing_channels), 0.4, 1.0
        )
        sanitized_nulls = int(guard.get("sanitized_null_count") or 0)
        confidence *= _clamp(
            1.0 - policy.null_confidence_penalty * max(0, sanitized_nulls), 0.85, 1.0
        )
        confidence = _clamp(confidence)

        availability_score = _clamp(
            policy.availability_weight_signal * signal_score
            + policy.availability_weight_position * pos_health
            + policy.availability_weight_interlocking * interlocking_score
        )
        readiness = _clamp(
            policy.weight_timing * timing_score
            + policy.weight_signal * signal_score
            + policy.weight_position * pos_health
            + policy.weight_interlocking * interlocking_score
        )
        score_01 = _clamp(readiness * confidence)
        score = round(100.0 * score_01, 2)

        # ---- Policy triage: explicit manual / hard safety gates first ----------
        manual_reasons: list[str] = []
        degraded_reasons: list[str] = []

        explicit_manual = bool(
            raw_request.get("manual_review")
            or raw_request.get("require_manual_confirmation")
            or raw_request.get("force_manual_review")
            or raw_request.get("needs_manual_review")
            or normalize_status_token(raw_request.get("dispatch_status")) == "MANUAL_REVIEW"
        )
        if explicit_manual:
            manual_reasons.append("EXPLICIT_MANUAL_CONFIRMATION")

        # Hard invariant: an actual OOD sensor rejection can never be NORMAL.
        if tier == "OOD_REJECTED":
            manual_reasons.append("OOD_SENSOR_OUT_OF_DISTRIBUTION")
        elif ood_judged:
            # The stale/offline raw reading looked OOD but the mux served a valid
            # fallback tier; the frame stays degradable, never normal.
            degraded_reasons.append("RAW_SENSOR_OOD_WITH_FALLBACK")

        if aspect_severity >= policy.manual_aspect_severity:
            manual_reasons.append("INTERLOCKING_ASPECT_STOP_OR_UNKNOWN")
        if lock_integrity < policy.manual_lock_integrity_below:
            manual_reasons.append("ROUTE_NOT_LOCKED")
        if signal_coverage < policy.manual_min_timing_coverage:
            manual_reasons.append("SIGNAL_CHANNEL_COVERAGE_INSUFFICIENT")
        if timing_coverage < policy.manual_min_timing_coverage:
            manual_reasons.append("TIMING_FEATURE_COVERAGE_INSUFFICIENT")

        if has_history and fallback_used and pos_health < policy.history_outage_manual_position_health:
            manual_reasons.append("HISTORY_OUTAGE_TURNOUT_POSITION_UNVERIFIED")

        # ---- Degraded (still auto-rankable) conditions ------------------------
        if tier in ("L2_NEIGHBOR", "L3_BASELINE") or (fallback_used and tier != "OOD_REJECTED"):
            degraded_reasons.append(f"SIGNAL_FALLBACK_{tier}")
        if missing_channels:
            degraded_reasons.append("PARTIAL_TIMING_FEATURES:" + ",".join(missing_channels))
        if sanitized_nulls >= policy.degraded_sanitized_null_threshold:
            degraded_reasons.append(f"SANITIZED_NULL_VALUES:{sanitized_nulls}")
        if 0.0 < lock_integrity < 1.0:
            degraded_reasons.append("PARTIAL_LOCK_OR_TRACK_OCCUPIED")
        if pos_code in ("POSITION_MID_TRANSITION", "POSITION_MID_CODE", "POSITION_UNKNOWN_FALLBACK"):
            degraded_reasons.append("TURNOUT_POSITION_NOT_IN_CORRESPONDENCE")

        # Preserve a deterministic, de-duplicated reason ordering.
        manual_reasons = list(dict.fromkeys(manual_reasons))
        degraded_reasons = list(dict.fromkeys(degraded_reasons))
        reasons = manual_reasons + degraded_reasons

        if manual_reasons:
            status = DispatchStatus.MANUAL_REVIEW.value
        elif degraded_reasons:
            status = DispatchStatus.DEGRADED.value
        else:
            status = DispatchStatus.NORMAL.value

        dispatch_logit = _finite_float(projection.get("dispatch_logit"))

        factors: dict[str, Any] = {
            "timing_health_channels": {
                str(ch): round(_z_health(_finite_float(z) or 0.0, policy.z_tolerance), 6)
                for ch, z in normalized.items()
                if str(ch) not in missing_set and _finite_float(z) is not None
            },
            "signal_channel_health": {k: round(v, 6) for k, v in channel_health.items()},
            "fallback_signals": {ch: _finite_float(resolved.get(ch)) for ch in _SENSOR_CHANNELS},
            "fallback_source_track": str(mux.get("source_track_id") or track_id),
            "turnout_position_code": round(position_code, 6),
            "turnout_position_health": round(pos_health, 6),
            "turnout_position_code_label": pos_code,
            "aspect_severity": round(aspect_severity, 6),
            "lock_integrity": round(lock_integrity, 6),
            "sensor_consistency": round(consistency, 6),
            "tier_signal_base": tier_base,
            "timing_coverage": round(timing_coverage, 6),
            "signal_coverage": round(signal_coverage, 6),
            "sanitized_null_count": sanitized_nulls,
        }

        participants = (
            "stream_guard.kept_events",
            "welford.normalized_values",
            f"signal_mux.resolved_features[{','.join(_SENSOR_CHANNELS)}]",
            "signal_mux.tier",
            "interlocking.position_code",
            "interlocking.aspect_severity",
            "interlocking.lock_integrity",
        )

        gates = {
            "ood_judged": ood_judged,
            "ood_rejected": ood_rejected_flag or tier == "OOD_REJECTED",
            "ood_score_threshold": policy.ood_energy_threshold,
            "tier": tier,
            "fallback_used": fallback_used,
            "history_event_count": history_event_count,
            "has_history_events": has_history,
            "history_incident_count": history_incident_count,
            "position_health_threshold_manual": policy.history_outage_manual_position_health,
            "manual_rules_triggered": list(manual_reasons),
            "degraded_rules_triggered": list(degraded_reasons),
        }

        result = DispatchScoreResult(
            tram_id=tram_id,
            status=status,
            score=score,
            score_01=score_01,
            availability_score=availability_score,
            confidence=confidence,
            timing_score=_clamp(timing_score),
            signal_score=signal_score,
            position_score=pos_health,
            interlocking_score=interlocking_score,
            dispatch_logit=dispatch_logit,
            reasons=tuple(reasons),
            manual_reasons=tuple(manual_reasons),
            degraded_reasons=tuple(degraded_reasons),
            gates=gates,
            factors=factors,
            participants=participants,
            history_event_count=history_event_count,
            has_history_events=has_history,
            history_incident_count=history_incident_count,
            fallback_tier=tier,
            fallback_used=fallback_used,
            ood_judged=ood_judged,
            ood_rejected=ood_rejected_flag or tier == "OOD_REJECTED",
            ood_score=ood_score,
            request_id=req_key,
            dispatchable=status != DispatchStatus.MANUAL_REVIEW.value,
            requires_manual=status == DispatchStatus.MANUAL_REVIEW.value,
            deduped=deduped,
            audit_seq=audit_seq,
            audit_frame_id=audit_frame_id,
        )
        return result

    def score(
        self,
        frame: Mapping[str, Any],
        request: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        **kwargs: Any,
    ) -> DispatchScoreResult:
        """Short alias of :meth:`score_frame`."""
        return self.score_frame(frame, request, request_id, **kwargs)

    def evaluate(
        self,
        frame: Mapping[str, Any],
        request: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        **kwargs: Any,
    ) -> DispatchScoreResult:
        """Alias of :meth:`score_frame`."""
        return self.score_frame(frame, request, request_id, **kwargs)

    def score_many(
        self,
        frames: Sequence[Mapping[str, Any]],
        requests: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[DispatchScoreResult]:
        """Score a sequence of frames with an optional aligned request sequence."""
        results: list[DispatchScoreResult] = []
        for idx, frame in enumerate(frames):
            req = requests[idx] if requests is not None and idx < len(requests) else None
            results.append(self.score_frame(frame, req))
        return results


def score_dispatch_frame(
    frame: Mapping[str, Any],
    request: Mapping[str, Any] | None = None,
    policy: DispatchScorePolicyConfig | Mapping[str, Any] | None = None,
    depot_baselines: Mapping[str, Mapping[str, float]] | None = None,
) -> DispatchScoreResult:
    """Convenience functional entry point for scoring one assembled frame."""
    return DispatchScorer(policy=policy, depot_baselines=depot_baselines).score_frame(frame, request)


def mark_deduped(
    result: DispatchScoreResult,
    *,
    audit_seq: int | None,
    audit_frame_id: str | None,
) -> DispatchScoreResult:
    """Return a copy of a score result linked to the original audit record."""
    return replace(
        result,
        deduped=True,
        audit_seq=audit_seq,
        audit_frame_id=audit_frame_id,
        dispatchable=result.dispatchable,
        requires_manual=result.requires_manual,
    )
