"""Compatibility shim for ``tram_depot_feats.dispatch_score``.

The canonical implementation lives in the :mod:`tram_depot_feats.dispatch_scoring`
subpackage; this module re-exports its full public API for callers/tests that
use the singular module name.
"""

from tram_depot_feats.dispatch_scoring import *  # noqa: F401,F403
from tram_depot_feats.dispatch_scoring import __all__ as _DISPATCH_SCORING_ALL

__all__ = list(_DISPATCH_SCORING_ALL)
