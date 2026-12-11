"""Deterministic per-specimen board construction and old/new board reconciliation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from wreck_peg_rank.decay_gate.contracts import TrustVerdict
from wreck_peg_rank.soak_ranker.contracts import RankedPlanItem
from wreck_peg_rank.soak_ranker.service import score_single_vector

from .contracts import (
    BOARD_STATUS_BLOCKED,
    BOARD_STATUS_RECOMMENDED,
    BoardCandidate,
    BoardEntry,
    BoardReconciliation,
    GradeZone,
    RecommendationChange,
    SpecimenBoard,
    SpecimenBoardSet,
)
from .grade_zones import adjudicate_grade_zone, load_grade_zones

TIE_QUANTUM = 1e-12


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def board_score_sort_key(
    raw_score: float,
    plan_code: str,
    specimen_id: str,
    tank_slot: str,
    tie_epsilon: float = TIE_QUANTUM,
) -> tuple[int, str, str, str]:
    """Mirror ``soak_ranker.rank_gated_vectors`` deterministic tie-break key."""
    inv_eps = 1.0 / max(tie_epsilon, 1e-15)
    return (-int(round(raw_score * inv_eps)), plan_code, specimen_id, tank_slot)


def board_content_digest(board_set: SpecimenBoardSet | Mapping[str, Any]) -> str:
    """Stable SHA-256 over the board content (ids/timestamps excluded)."""
    if isinstance(board_set, SpecimenBoardSet):
        payload: Any = {
            "rule_epoch": board_set.rule_epoch,
            "weights": [round(w, 12) for w in board_set.weights],
            "boards": [
                {
                    "specimen_id": b.specimen_id,
                    "recommendation": b.recommendation_key(),
                    "entries": [
                        [
                            e.specimen_id, e.plan_code, e.tank_slot,
                            round(e.raw_score, 12), e.eligible, e.trust_status,
                            e.grade_key, e.grade_temp_in_range,
                        ]
                        for e in b.entries
                    ],
                }
                for b in board_set.boards
            ],
        }
    else:
        payload = board_set
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def candidates_from_gated(
    gated_vectors: Sequence[Any],
    weights: Sequence[float],
    rule_epoch: str,
    trust_index: Mapping[tuple[str, str, str], TrustVerdict] | None = None,
    zones: Mapping[str, GradeZone] | None = None,
    tie_epsilon: float = TIE_QUANTUM,
) -> list[BoardCandidate]:
    """Score every active-intake gated vector and enrich it with zone + trust."""
    active_zones = zones or load_grade_zones()
    candidates: list[BoardCandidate] = []
    for gated in gated_vectors:
        vec = gated.vector
        if not vec.active_mask:
            continue
        key = vec.canonical_key
        raw_score, predicted = score_single_vector(vec.features, weights)
        verdict = adjudicate_grade_zone(
            vec.plan_code, vec.raw_bath_temp_c, vec.raw_peg_molecular_weight, active_zones,
        )
        trust = (trust_index or {}).get(key)
        if trust is None:
            trust = TrustVerdict(key, "reliable", True, "default", "no_trust_ledger_entry", vec.shard_id)
        candidates.append(BoardCandidate(
            canonical_key=key,
            specimen_id=vec.specimen_id,
            plan_code=vec.plan_code,
            tank_slot=vec.tank_slot,
            shard_id=vec.shard_id,
            rule_epoch=rule_epoch,
            raw_score=raw_score,
            predicted_retention=predicted,
            gate_status=gated.gate_status,
            gate_weight=float(gated.gate_weight),
            is_protected_keel=bool(gated.is_protected_keel),
            grade_verdict=verdict,
            trust_status=trust.status,
            trust_reliable=bool(trust.reliable),
            trust_source=trust.source,
            trust_reason=trust.reason,
        ))
    return candidates


def _entry_from_candidate(candidate: BoardCandidate, global_rank: int, board_rank: int) -> BoardEntry:
    verdict = candidate.grade_verdict
    return BoardEntry(
        global_rank=global_rank,
        board_rank=board_rank,
        specimen_id=candidate.specimen_id,
        plan_code=candidate.plan_code,
        tank_slot=candidate.tank_slot,
        shard_id=candidate.shard_id,
        rule_epoch=candidate.rule_epoch,
        raw_score=candidate.raw_score,
        predicted_retention=candidate.predicted_retention,
        gate_status=candidate.gate_status,
        gate_weight=candidate.gate_weight,
        is_protected_keel=candidate.is_protected_keel,
        grade_key=verdict.grade_key,
        grade_temp_c=verdict.temp_c,
        grade_temp_range=(
            None if verdict.min_temp_c is None or verdict.max_temp_c is None
            else (verdict.min_temp_c, verdict.max_temp_c)
        ),
        grade_temp_in_range=verdict.in_range,
        grade_zone_reason=verdict.reason,
        trust_status=candidate.trust_status,
        trust_reliable=candidate.trust_reliable,
        trust_source=candidate.trust_source,
        trust_reason=candidate.trust_reason,
        eligible=candidate.eligible,
        ineligibility_reasons=candidate.ineligibility_reasons,
    )


def build_specimen_boards(
    candidates: Sequence[BoardCandidate],
    *,
    rule_epoch: str = "peg-v2.1",
    tie_epsilon: float = TIE_QUANTUM,
    board_id: str = "",
    board_version: int = 0,
    trigger: str = "",
    generated_at: str | None = None,
    weights: Sequence[float] | None = None,
) -> SpecimenBoardSet:
    """Group candidates by specimen and publish one deterministic board per specimen.

    The recommended entry is the highest-scoring candidate that simultaneously
    passes the decay gate, the PEG grade temperature window, and the reading
    reliability policy.  When no candidate is eligible the board is published
    with ``recommendation=None`` and status ``blocked_no_reliable_eligible_plan``.
    """
    ordered = sorted(
        candidates,
        key=lambda c: board_score_sort_key(c.raw_score, c.plan_code, c.specimen_id, c.tank_slot, tie_epsilon),
    )
    global_ranks: dict[tuple[str, str, str], int] = {}
    for idx, candidate in enumerate(ordered, start=1):
        global_ranks[candidate.canonical_key] = idx

    grouped: dict[str, list[BoardCandidate]] = {}
    for candidate in ordered:
        grouped.setdefault(candidate.specimen_id, []).append(candidate)

    boards: list[SpecimenBoard] = []
    for specimen_id in sorted(grouped):
        specimen_candidates = grouped[specimen_id]
        entries: list[BoardEntry] = []
        recommendation: BoardEntry | None = None
        for board_rank, candidate in enumerate(specimen_candidates, start=1):
            entry = _entry_from_candidate(
                candidate, global_ranks[candidate.canonical_key], board_rank,
            )
            entries.append(entry)
            if recommendation is None and entry.eligible:
                recommendation = entry
        eligible_count = sum(1 for entry in entries if entry.eligible)
        status = BOARD_STATUS_RECOMMENDED if recommendation is not None else BOARD_STATUS_BLOCKED
        boards.append(SpecimenBoard(
            specimen_id=specimen_id,
            entries=tuple(entries),
            recommendation=recommendation,
            recommendation_status=status,
            eligible_count=eligible_count,
        ))

    board_set = SpecimenBoardSet(
        rule_epoch=rule_epoch,
        boards=tuple(boards),
        digest="",
        board_id=board_id,
        board_version=board_version,
        trigger=trigger,
        generated_at=generated_at or _utc_now(),
        weights=tuple(float(w) for w in (weights or ())),
    )
    object.__setattr__(board_set, "digest", board_content_digest(board_set))
    return board_set


def build_board_set_from_gated(
    gated_vectors: Sequence[Any],
    weights: Sequence[float],
    rule_epoch: str,
    trust_index: Mapping[tuple[str, str, str], TrustVerdict] | None = None,
    zones: Mapping[str, GradeZone] | None = None,
    *,
    board_id: str = "",
    board_version: int = 0,
    trigger: str = "",
    generated_at: str | None = None,
) -> SpecimenBoardSet:
    """End-to-end convenience: gated vectors + final weights -> per-specimen boards."""
    candidates = candidates_from_gated(
        gated_vectors, weights, rule_epoch, trust_index=trust_index, zones=zones,
    )
    return build_specimen_boards(
        candidates,
        rule_epoch=rule_epoch,
        board_id=board_id,
        board_version=board_version,
        trigger=trigger,
        generated_at=generated_at,
        weights=weights,
    )


def boards_from_ranked_items(
    ranked_items: Sequence[RankedPlanItem],
    *,
    zone_context: Mapping[tuple[str, str, str], tuple[float | None, float | None]] | None = None,
    trust_context: Mapping[tuple[str, str, str], TrustVerdict] | None = None,
    zones: Mapping[str, GradeZone] | None = None,
    rule_epoch: str | None = None,
    tie_epsilon: float = TIE_QUANTUM,
    board_id: str = "",
    board_version: int = 0,
    trigger: str = "",
    generated_at: str | None = None,
) -> SpecimenBoardSet:
    """Adapt an existing global ``RankedPlanItem`` list into per-specimen boards.

    ``zone_context`` optionally maps canonical keys to ``(bath_temp_c,
    peg_molecular_weight)`` raw measurements; ``trust_context`` maps keys to
    ``TrustVerdict``. Without them the grade check resolves the grade from the
    plan code and treats temperature as unverified, and all readings are trusted.
    """
    active_zones = zones or load_grade_zones()
    resolved_epoch = rule_epoch or (ranked_items[0].rule_epoch if ranked_items else "peg-v2.1")
    candidates: list[BoardCandidate] = []
    for item in ranked_items:
        key = (item.specimen_id, item.plan_code, item.tank_slot)
        raw_temp: float | None = None
        raw_mw: float | None = None
        if zone_context and key in zone_context:
            raw_temp, raw_mw = zone_context[key]
        verdict = adjudicate_grade_zone(item.plan_code, raw_temp, raw_mw, active_zones)
        trust = (trust_context or {}).get(key)
        if trust is None:
            trust = TrustVerdict(key, "reliable", True, "default", "no_trust_context", item.shard_id)
        candidates.append(BoardCandidate(
            canonical_key=key, specimen_id=item.specimen_id, plan_code=item.plan_code,
            tank_slot=item.tank_slot, shard_id=item.shard_id, rule_epoch=resolved_epoch,
            raw_score=item.raw_score, predicted_retention=item.predicted_retention,
            gate_status=item.gate_status, gate_weight=float(item.gate_weight),
            is_protected_keel=bool(item.is_protected_keel), grade_verdict=verdict,
            trust_status=trust.status, trust_reliable=bool(trust.reliable),
            trust_source=trust.source, trust_reason=trust.reason,
        ))
    return build_specimen_boards(
        candidates, rule_epoch=resolved_epoch, tie_epsilon=tie_epsilon,
        board_id=board_id, board_version=board_version, trigger=trigger, generated_at=generated_at,
    )


def _coerce_board_dict(board: SpecimenBoardSet | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(board, SpecimenBoardSet):
        return board.to_dict()
    return dict(board)


def _entry_key(entry: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    if not entry:
        return None
    return (
        str(entry.get("specimen_id", "")),
        str(entry.get("plan_code", "")),
        str(entry.get("tank_slot", "")),
    )


def reconcile_boards(
    old_board: SpecimenBoardSet | Mapping[str, Any],
    new_board: SpecimenBoardSet | Mapping[str, Any],
) -> BoardReconciliation:
    """Reconcile an archived board version against the current board."""
    old = _coerce_board_dict(old_board)
    new = _coerce_board_dict(new_board)
    old_boards = {b["specimen_id"]: b for b in old.get("boards", [])}
    new_boards = {b["specimen_id"]: b for b in new.get("boards", [])}

    old_id = str(old.get("board_id") or "old")
    new_id = str(new.get("board_id") or "new")
    rule_epoch = str(new.get("rule_epoch") or old.get("rule_epoch") or "")

    changes: list[RecommendationChange] = []
    order_changed: list[str] = []
    score_residuals: list[float] = []
    unchanged = 0

    for specimen_id in sorted(set(old_boards) | set(new_boards)):
        old_board_row = old_boards.get(specimen_id)
        new_board_row = new_boards.get(specimen_id)
        old_rec = (old_board_row or {}).get("recommendation")
        new_rec = (new_board_row or {}).get("recommendation")
        old_key = _entry_key(old_rec)
        new_key = _entry_key(new_rec)
        changed = old_key != new_key
        reason = ""
        if changed:
            if old_rec is None and new_rec is not None:
                reason = "recommendation_published"
            elif old_rec is not None and new_rec is None:
                reason = "no_reliable_eligible_candidate"
            else:
                new_entry_by_key = {_entry_key(e): e for e in new_board_row.get("entries", [])}
                old_entry_in_new = new_entry_by_key.get(old_key) if old_key is not None else None
                reasons: list[str] = []
                if isinstance(old_entry_in_new, dict) and old_entry_in_new.get("eligible") is False:
                    reasons.extend(old_entry_in_new.get("ineligibility_reasons", []))
                if new_rec and new_rec.get("ineligibility_reasons"):
                    reasons.extend(new_rec.get("ineligibility_reasons", []))
                if new_rec and new_rec.get("trust_status") not in (None, "reliable"):
                    reasons.append(f"trust_{new_rec.get('trust_status')}")
                if new_rec and new_rec.get("grade_temp_in_range") is False:
                    reasons.append("grade_temp_out_of_range")
                reason = ";".join(dict.fromkeys(reasons)) or "score_reorder"
        else:
            unchanged += 1

        old_entries = [_entry_key(e) for e in (old_board_row or {}).get("entries", [])]
        new_entries = [_entry_key(e) for e in (new_board_row or {}).get("entries", [])]
        if old_entries != new_entries and old_entries and new_entries:
            order_changed.append(specimen_id)

        old_scores = {_entry_key(e): e.get("raw_score") for e in (old_board_row or {}).get("entries", [])}
        for entry in (new_board_row or {}).get("entries", []):
            key = _entry_key(entry)
            if key in old_scores and isinstance(old_scores[key], (int, float)) and isinstance(entry.get("raw_score"), (int, float)):
                score_residuals.append(abs(float(old_scores[key]) - float(entry["raw_score"])))

        changes.append(RecommendationChange(
            specimen_id=specimen_id,
            changed=changed,
            old_recommendation=old_rec if isinstance(old_rec, dict) else None,
            new_recommendation=new_rec if isinstance(new_rec, dict) else None,
            reason=reason,
        ))

    added = tuple(sorted(set(new_boards) - set(old_boards)))
    removed = tuple(sorted(set(old_boards) - set(new_boards)))
    digest_match = bool(old.get("digest")) and old.get("digest") == new.get("digest")

    return BoardReconciliation(
        old_board_id=old_id,
        new_board_id=new_id,
        rule_epoch=rule_epoch,
        specimen_count_old=len(old_boards),
        specimen_count_new=len(new_boards),
        changes=tuple(changes),
        changed_recommendation_count=sum(1 for c in changes if c.changed),
        unchanged_recommendation_count=unchanged,
        added_specimens=added,
        removed_specimens=removed,
        order_changed_specimens=tuple(order_changed),
        max_score_residual=max(score_residuals, default=0.0),
        digest_match=digest_match,
    )
