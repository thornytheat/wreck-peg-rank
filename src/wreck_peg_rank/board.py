"""Convenience top-level facade for per-specimen boards and drift/retest adjudication.

The canonical implementation lives in :mod:`wreck_peg_rank.specimen_board`; this
module re-exports the public surface for callers that prefer a short import path.
"""

from wreck_peg_rank.decay_gate.drift import (
    apply_retest_overlays,
    build_trust_index,
    evaluate_drift_baseline,
    normalize_trust_status,
    resolve_record_trust,
)
from wreck_peg_rank.specimen_board import (
    BoardCandidate,
    BoardEntry,
    BoardReconciliation,
    GradeZone,
    SpecimenBoard,
    SpecimenBoardSet,
    adjudicate_grade_zone,
    boards_from_ranked_items,
    build_board_set_from_gated,
    build_specimen_boards,
    is_within_grade_zone,
    load_grade_zones,
    reconcile_boards,
    resolve_grade_key,
)

__all__ = [
    "BoardCandidate", "BoardEntry", "BoardReconciliation", "GradeZone",
    "SpecimenBoard", "SpecimenBoardSet",
    "adjudicate_grade_zone", "apply_retest_overlays", "boards_from_ranked_items",
    "build_board_set_from_gated", "build_specimen_boards", "build_trust_index",
    "evaluate_drift_baseline", "is_within_grade_zone", "load_grade_zones",
    "normalize_trust_status", "reconcile_boards", "resolve_grade_key",
    "resolve_record_trust",
]
