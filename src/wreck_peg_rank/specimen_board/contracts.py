"""Contracts for per-specimen evaluation boards, grade temperature zones, and reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BOARD_STATUS_RECOMMENDED = "recommended"
BOARD_STATUS_BLOCKED = "blocked_no_reliable_eligible_plan"


@dataclass(frozen=True)
class GradeZone:
    """PEG grade family temperature (and concentration) operating window."""

    grade_key: str
    molecular_weight: float
    min_temp_c: float
    max_temp_c: float
    target_conc_pct: float = 0.0
    penetration_affinity: float = 1.0

    def contains_temp(self, temp_c: float | None) -> bool:
        if temp_c is None:
            return True
        return self.min_temp_c <= float(temp_c) <= self.max_temp_c

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade_key": self.grade_key,
            "molecular_weight": self.molecular_weight,
            "min_temp_c": self.min_temp_c,
            "max_temp_c": self.max_temp_c,
            "target_conc_pct": self.target_conc_pct,
            "penetration_affinity": self.penetration_affinity,
        }


@dataclass(frozen=True)
class GradeZoneVerdict:
    """Adjudication of one candidate against its PEG grade temperature window."""

    grade_key: str | None
    temp_c: float | None
    in_range: bool
    reason: str
    min_temp_c: float | None = None
    max_temp_c: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade_key": self.grade_key,
            "grade_temp_c": None if self.temp_c is None else round(self.temp_c, 6),
            "grade_temp_in_range": self.in_range,
            "grade_temp_range": (
                None if self.min_temp_c is None or self.max_temp_c is None
                else [self.min_temp_c, self.max_temp_c]
            ),
            "grade_zone_reason": self.reason,
        }


@dataclass(frozen=True)
class BoardCandidate:
    """One scored plan candidate enriched with zone and reading-trust adjudication."""

    canonical_key: tuple[str, str, str]
    specimen_id: str
    plan_code: str
    tank_slot: str
    shard_id: str
    rule_epoch: str
    raw_score: float
    predicted_retention: float
    gate_status: str
    gate_weight: float
    is_protected_keel: bool
    grade_verdict: GradeZoneVerdict
    trust_status: str
    trust_reliable: bool
    trust_source: str
    trust_reason: str = ""

    @property
    def ineligibility_reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.gate_weight <= 0.0 or self.gate_status in {"quarantined", "masked"}:
            reasons.append(f"gate_{self.gate_status or 'inactive'}")
        if not self.trust_reliable:
            reasons.append(f"reading_{self.trust_status}")
        if self.grade_verdict.grade_key is not None and not self.grade_verdict.in_range:
            reasons.append("grade_temp_out_of_range")
        return tuple(reasons)

    @property
    def eligible(self) -> bool:
        return not self.ineligibility_reasons


@dataclass(frozen=True)
class BoardEntry:
    """One row on a single-specimen board with global and within-board ranks."""

    global_rank: int
    board_rank: int
    specimen_id: str
    plan_code: str
    tank_slot: str
    shard_id: str
    rule_epoch: str
    raw_score: float
    predicted_retention: float
    gate_status: str
    gate_weight: float
    is_protected_keel: bool
    grade_key: str | None
    grade_temp_c: float | None
    grade_temp_range: tuple[float, float] | None
    grade_temp_in_range: bool
    grade_zone_reason: str
    trust_status: str
    trust_reliable: bool
    trust_source: str
    trust_reason: str
    eligible: bool
    ineligibility_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "global_rank": self.global_rank,
            "board_rank": self.board_rank,
            "specimen_id": self.specimen_id,
            "plan_code": self.plan_code,
            "tank_slot": self.tank_slot,
            "shard_id": self.shard_id,
            "rule_epoch": self.rule_epoch,
            "raw_score": round(self.raw_score, 12),
            "predicted_retention": round(self.predicted_retention, 12),
            "gate_status": self.gate_status,
            "gate_weight": round(self.gate_weight, 8),
            "is_protected_keel": self.is_protected_keel,
            "grade_key": self.grade_key,
            "grade_temp_c": None if self.grade_temp_c is None else round(self.grade_temp_c, 6),
            "grade_temp_range": list(self.grade_temp_range) if self.grade_temp_range else None,
            "grade_temp_in_range": self.grade_temp_in_range,
            "grade_zone_reason": self.grade_zone_reason,
            "trust_status": self.trust_status,
            "trust_reliable": self.trust_reliable,
            "trust_source": self.trust_source,
            "trust_reason": self.trust_reason,
            "eligible": self.eligible,
            "ineligibility_reasons": list(self.ineligibility_reasons),
        }


@dataclass(frozen=True)
class SpecimenBoard:
    """The deterministic ranking board for exactly one cabin timber specimen."""

    specimen_id: str
    entries: tuple[BoardEntry, ...]
    recommendation: BoardEntry | None
    recommendation_status: str
    eligible_count: int

    def recommendation_key(self) -> tuple[str, str, str] | None:
        if self.recommendation is None:
            return None
        return (self.recommendation.specimen_id, self.recommendation.plan_code, self.recommendation.tank_slot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "specimen_id": self.specimen_id,
            "recommendation_status": self.recommendation_status,
            "eligible_count": self.eligible_count,
            "recommendation": self.recommendation.to_dict() if self.recommendation is not None else None,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class SpecimenBoardSet:
    """All per-specimen boards for one evaluation projection plus its content digest."""

    rule_epoch: str
    boards: tuple[SpecimenBoard, ...]
    digest: str
    board_id: str = ""
    board_version: int = 0
    trigger: str = ""
    generated_at: str = ""
    weights: tuple[float, ...] = field(default_factory=tuple)

    @property
    def recommendations(self) -> tuple[BoardEntry, ...]:
        return tuple(board.recommendation for board in self.boards if board.recommendation is not None)

    @property
    def specimen_count(self) -> int:
        return len(self.boards)

    @property
    def recommended_count(self) -> int:
        return len(self.recommendations)

    def board_for(self, specimen_id: str) -> SpecimenBoard | None:
        for board in self.boards:
            if board.specimen_id == specimen_id:
                return board
        return None

    def to_dict(self) -> dict[str, Any]:
        board_dicts = [board.to_dict() for board in self.boards]
        # Share the exact recommendation dict objects already nested in boards so
        # callers get a flat recommendation list without duplicating the graph.
        recommendations = [board["recommendation"] for board in board_dicts if board["recommendation"] is not None]
        return {
            "board_id": self.board_id,
            "board_version": self.board_version,
            "trigger": self.trigger,
            "generated_at": self.generated_at,
            "rule_epoch": self.rule_epoch,
            "digest": self.digest,
            "specimen_count": len(self.boards),
            "recommended_count": len(recommendations),
            "boards": board_dicts,
            "recommendations": recommendations,
            "weights": [round(w, 12) for w in self.weights],
        }


@dataclass(frozen=True)
class RecommendationChange:
    """One specimen's recommendation movement between two board versions."""

    specimen_id: str
    changed: bool
    old_recommendation: dict[str, Any] | None
    new_recommendation: dict[str, Any] | None
    reason: str = ""

    @staticmethod
    def compact_recommendation(entry: dict[str, Any] | None) -> dict[str, Any] | None:
        """Project a full board entry down to the reconciliation-critical fields."""
        if not isinstance(entry, dict):
            return None
        return {
            "specimen_id": entry.get("specimen_id"),
            "plan_code": entry.get("plan_code"),
            "tank_slot": entry.get("tank_slot"),
            "shard_id": entry.get("shard_id"),
            "board_rank": entry.get("board_rank"),
            "global_rank": entry.get("global_rank"),
            "raw_score": entry.get("raw_score"),
            "gate_status": entry.get("gate_status"),
            "trust_status": entry.get("trust_status"),
            "trust_reliable": entry.get("trust_reliable"),
            "grade_key": entry.get("grade_key"),
            "grade_temp_c": entry.get("grade_temp_c"),
            "grade_temp_in_range": entry.get("grade_temp_in_range"),
            "eligible": entry.get("eligible"),
            "ineligibility_reasons": entry.get("ineligibility_reasons", []),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "specimen_id": self.specimen_id,
            "changed": self.changed,
            "old_recommendation": self.compact_recommendation(self.old_recommendation),
            "new_recommendation": self.compact_recommendation(self.new_recommendation),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BoardReconciliation:
    """Reconciliation between an archived old board and the current board."""

    old_board_id: str
    new_board_id: str
    rule_epoch: str
    specimen_count_old: int
    specimen_count_new: int
    changes: tuple[RecommendationChange, ...]
    changed_recommendation_count: int
    unchanged_recommendation_count: int
    added_specimens: tuple[str, ...]
    removed_specimens: tuple[str, ...]
    order_changed_specimens: tuple[str, ...]
    max_score_residual: float
    digest_match: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_board_id": self.old_board_id,
            "new_board_id": self.new_board_id,
            "rule_epoch": self.rule_epoch,
            "specimen_count_old": self.specimen_count_old,
            "specimen_count_new": self.specimen_count_new,
            "changed_recommendation_count": self.changed_recommendation_count,
            "unchanged_recommendation_count": self.unchanged_recommendation_count,
            "added_specimens": list(self.added_specimens),
            "removed_specimens": list(self.removed_specimens),
            "order_changed_specimens": list(self.order_changed_specimens),
            "max_score_residual": round(self.max_score_residual, 12),
            "digest_match": self.digest_match,
            "changes": [change.to_dict() for change in self.changes],
        }
