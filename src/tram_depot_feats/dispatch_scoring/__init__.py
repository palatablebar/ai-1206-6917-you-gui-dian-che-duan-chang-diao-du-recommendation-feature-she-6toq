"""Per-trip dispatch scoring with NORMAL / DEGRADED / MANUAL_REVIEW triage.

The scorer is the shared decision choke point for both the single-trip frame
endpoint and the dynamic batch endpoint.  It enforces the OOD no-normal-score
invariant for every path and makes fallback signals plus turnout position
participate in the availability score for history-bearing outage trams.
"""

from tram_depot_feats.dispatch_scoring.contracts import (
    STATUS_ALIASES,
    STATUS_ZH_LABELS,
    DispatchScorePolicyConfig,
    DispatchScoreResult,
    DispatchStatus,
    normalize_status_token,
)
from tram_depot_feats.dispatch_scoring.dedup import (
    canonical_request_fingerprint,
    resolve_dedup_key,
    resolve_request_key,
)
from tram_depot_feats.dispatch_scoring.service import (
    DispatchScorer,
    count_history_incidents,
    mark_deduped,
    position_health,
    score_dispatch_frame,
)

# Descriptive aliases for callers that prefer service/engine/verdict vocabulary.
DispatchScoreService = DispatchScorer
DispatchScoringService = DispatchScorer
DispatchScoreEngine = DispatchScorer
DispatchTriageEngine = DispatchScorer
DispatchDecisionEngine = DispatchScorer
DispatchScore = DispatchScoreResult
DispatchDecision = DispatchScoreResult
DispatchVerdictResult = DispatchScoreResult
TriageResult = DispatchScoreResult
DispatchVerdict = DispatchStatus
DispatchGrade = DispatchStatus
DispatchScoringConfig = DispatchScorePolicyConfig
DispatchScoreConfig = DispatchScorePolicyConfig
DispatchScoringPolicyConfig = DispatchScorePolicyConfig

__all__ = [
    "STATUS_ALIASES",
    "STATUS_ZH_LABELS",
    "DispatchDecision",
    "DispatchDecisionEngine",
    "DispatchGrade",
    "DispatchScore",
    "DispatchScoreConfig",
    "DispatchScoreEngine",
    "DispatchScorePolicyConfig",
    "DispatchScoreResult",
    "DispatchScoreService",
    "DispatchScorer",
    "DispatchScoringConfig",
    "DispatchScoringPolicyConfig",
    "DispatchScoringService",
    "DispatchStatus",
    "DispatchTriageEngine",
    "DispatchVerdict",
    "DispatchVerdictResult",
    "TriageResult",
    "canonical_request_fingerprint",
    "count_history_incidents",
    "mark_deduped",
    "normalize_status_token",
    "position_health",
    "resolve_dedup_key",
    "resolve_request_key",
    "score_dispatch_frame",
]
