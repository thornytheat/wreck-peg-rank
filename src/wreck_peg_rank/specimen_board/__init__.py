"""Per-specimen evaluation boards with grade temperature zones and reading trust."""

from .contracts import (
    BOARD_STATUS_BLOCKED,
    BOARD_STATUS_RECOMMENDED,
    BoardCandidate,
    BoardEntry,
    BoardReconciliation,
    GradeZone,
    GradeZoneVerdict,
    RecommendationChange,
    SpecimenBoard,
    SpecimenBoardSet,
)
from .grade_zones import (
    adjudicate_grade_zone,
    grade_numeric_token,
    is_within_grade_zone,
    load_grade_zones,
    resolve_grade_key,
)
from .service import (
    TIE_QUANTUM,
    board_content_digest,
    board_score_sort_key,
    boards_from_ranked_items,
    build_board_set_from_gated,
    build_specimen_boards,
    candidates_from_gated,
    reconcile_boards,
)

__all__ = [
    "BOARD_STATUS_BLOCKED",
    "BOARD_STATUS_RECOMMENDED",
    "BoardCandidate",
    "BoardEntry",
    "BoardReconciliation",
    "GradeZone",
    "GradeZoneVerdict",
    "RecommendationChange",
    "SpecimenBoard",
    "SpecimenBoardSet",
    "TIE_QUANTUM",
    "adjudicate_grade_zone",
    "board_content_digest",
    "board_score_sort_key",
    "boards_from_ranked_items",
    "build_board_set_from_gated",
    "build_specimen_boards",
    "candidates_from_gated",
    "grade_numeric_token",
    "is_within_grade_zone",
    "load_grade_zones",
    "reconcile_boards",
    "resolve_grade_key",
    # naming aliases
    "rank_specimen_boards",
    "build_specimen_boards_for_gated",
    "rank_per_specimen",
]

# Common alternative naming for the same deterministic per-specimen projection.
rank_specimen_boards = build_specimen_boards
build_specimen_boards_for_gated = build_board_set_from_gated
rank_per_specimen = boards_from_ranked_items
