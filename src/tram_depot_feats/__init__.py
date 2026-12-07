"""Tram depot dispatch feature assembly, contract versioning, signal outage fallback,
and per-trip dispatch scoring with normal/degraded/manual triage."""

from tram_depot_feats.dispatch_scoring import (
    DispatchScorePolicyConfig,
    DispatchScoreResult,
    DispatchScorer,
    DispatchStatus,
)
from tram_depot_feats.feature_hub import TramFeatureHub
from tram_depot_feats.wal_store import TramWalStore

__version__ = "0.1.0"

__all__ = [
    "DispatchScorePolicyConfig",
    "DispatchScoreResult",
    "DispatchScorer",
    "DispatchStatus",
    "TramFeatureHub",
    "TramWalStore",
    "__version__",
]
