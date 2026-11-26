"""Background search, recommendation, and application orchestration.

The package deliberately depends on small repository protocols rather than the
web API or ORM.  This keeps the Playwright automation reusable from the CLI,
FastAPI's embedded worker, or a standalone worker process.
"""

from automation.classification import (
    CandidateSnapshot,
    ClassificationResult,
    RecommendationState,
    apply_user_override,
    classify_job,
    classify_jobs,
    preflight_bulk_selection,
)

__all__ = [
    "CandidateSnapshot",
    "ClassificationResult",
    "RecommendationState",
    "apply_user_override",
    "classify_job",
    "classify_jobs",
    "preflight_bulk_selection",
]
