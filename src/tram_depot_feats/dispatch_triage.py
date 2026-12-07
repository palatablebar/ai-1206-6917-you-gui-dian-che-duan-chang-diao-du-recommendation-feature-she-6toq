"""Compatibility shim for triage-oriented imports of the dispatch scoring API."""

from tram_depot_feats.dispatch_scoring import (
    DispatchScorePolicyConfig,
    DispatchScoreResult,
    DispatchScoreService,
    DispatchScorer,
    DispatchStatus,
    score_dispatch_frame,
)

__all__ = [
    "DispatchScorePolicyConfig",
    "DispatchScoreResult",
    "DispatchScoreService",
    "DispatchScorer",
    "DispatchStatus",
    "score_dispatch_frame",
]
