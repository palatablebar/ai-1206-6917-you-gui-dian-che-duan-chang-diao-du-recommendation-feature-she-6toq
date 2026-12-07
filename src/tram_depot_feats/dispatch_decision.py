"""Compatibility shim for decision-oriented imports of the dispatch scoring API."""

from tram_depot_feats.dispatch_scoring import (
    DispatchDecision,
    DispatchScoreResult,
    DispatchScorer,
    DispatchStatus,
    score_dispatch_frame,
)

__all__ = [
    "DispatchDecision",
    "DispatchScoreResult",
    "DispatchScorer",
    "DispatchStatus",
    "score_dispatch_frame",
]
