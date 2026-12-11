"""Unit tests for per-specimen boards, PEG grade temperature zones, trust, and reconciliation."""

from __future__ import annotations

import unittest

from wreck_peg_rank.conserve_audit import verify_board_equivalence
from wreck_peg_rank.decay_gate.contracts import TrustVerdict
from wreck_peg_rank.decay_gate.drift import (
    apply_retest_overlays,
    build_trust_index,
    evaluate_drift_baseline,
    normalize_trust_status,
)
from wreck_peg_rank.specimen_board import (
    BoardCandidate,
    GradeZoneVerdict,
    adjudicate_grade_zone,
    boards_from_ranked_items,
    build_board_set_from_gated,
    build_specimen_boards,
    is_within_grade_zone,
    load_grade_zones,
    reconcile_boards,
    resolve_grade_key,
)
from wreck_peg_rank.soak_ranker import RankedPlanItem
from wreck_peg_rank.specimen_board.scenario import build_narrative_records
from wreck_peg_rank.soak_ranker import load_ranker_config
from wreck_peg_rank.timber_intake import TimberPlanRecord, clip_and_mask_batch
from wreck_peg_rank.polymer_norm import build_epoch_norm_profile, normalize_batch
from wreck_peg_rank.decay_gate import apply_decay_gate


def _candidate(
    specimen: str, plan: str, slot: str, score: float, *,
    temp: float | None = 42.0, mw: float | None = 1500.0,
    trust_status: str = "reliable", trust_reliable: bool = True,
    gate_weight: float = 1.0, gate_status: str = "passed",
) -> BoardCandidate:
    verdict = adjudicate_grade_zone(plan, temp, mw, load_grade_zones())
    trust = TrustVerdict((specimen, plan, slot), trust_status, trust_reliable, "unit", "test")
    return BoardCandidate(
        canonical_key=(specimen, plan, slot), specimen_id=specimen, plan_code=plan, tank_slot=slot,
        shard_id="shard-u", rule_epoch="peg-v2.1", raw_score=score, predicted_retention=0.8,
        gate_status=gate_status, gate_weight=gate_weight, is_protected_keel=False,
        grade_verdict=verdict, trust_status=trust.status, trust_reliable=trust.reliable,
        trust_source=trust.source, trust_reason=trust.reason,
    )


class TestGradeTemperatureZone(unittest.TestCase):
    def test_grade_zones_loaded_from_config(self) -> None:
        zones = load_grade_zones()
        self.assertEqual(set(zones), {"PEG-400", "PEG-1500", "PEG-4000"})
        self.assertEqual((zones["PEG-400"].min_temp_c, zones["PEG-400"].max_temp_c), (20.0, 50.0))
        self.assertEqual((zones["PEG-1500"].min_temp_c, zones["PEG-1500"].max_temp_c), (28.0, 58.0))
        self.assertEqual((zones["PEG-4000"].min_temp_c, zones["PEG-4000"].max_temp_c), (42.0, 65.0))

    def test_plan_code_numeric_token_handles_leading_zeroes_and_suffix(self) -> None:
        self.assertEqual(resolve_grade_key("PEG-400-A"), "PEG-400")
        self.assertEqual(resolve_grade_key("PEG-0400"), "PEG-400")
        self.assertEqual(resolve_grade_key("PEG-1500-MID"), "PEG-1500")
        self.assertEqual(resolve_grade_key("PEG-4000-CAP"), "PEG-4000")
        self.assertEqual(resolve_grade_key("PEG4000"), "PEG-4000")

    def test_molecular_weight_fallback_resolves_grade(self) -> None:
        self.assertEqual(resolve_grade_key("SOME-PLAN", peg_molecular_weight=400.0), "PEG-400")
        self.assertEqual(resolve_grade_key("SOME-PLAN", peg_molecular_weight=1520.0), "PEG-1500")
        self.assertEqual(resolve_grade_key("SOME-PLAN", peg_molecular_weight=3980.0), "PEG-4000")

    def test_temperature_window_is_inclusive_and_out_of_range_excluded(self) -> None:
        self.assertTrue(adjudicate_grade_zone("PEG-400-A", 20.0).in_range)
        self.assertTrue(adjudicate_grade_zone("PEG-400-A", 50.0).in_range)
        below = adjudicate_grade_zone("PEG-400-A", 19.999)
        above = adjudicate_grade_zone("PEG-400-A", 50.001)
        self.assertFalse(below.in_range)
        self.assertEqual(below.reason, "grade_temperature_out_of_range")
        self.assertFalse(above.in_range)
        # The exact narrative violation: PEG-400 bath at 55C.
        narrative = adjudicate_grade_zone("PEG-400-OVERZONE", 55.0, 400.0)
        self.assertIsInstance(narrative, GradeZoneVerdict)
        self.assertFalse(narrative.in_range)
        self.assertEqual(narrative.min_temp_c, 20.0)
        self.assertEqual(narrative.max_temp_c, 50.0)
        # PEG-1500 at its upper boundary 58C remains eligible.
        self.assertTrue(adjudicate_grade_zone("PEG-1500-DRIFT", 58.0, 1500.0).in_range)
        self.assertFalse(adjudicate_grade_zone("PEG-1500-DRIFT", 58.0001, 1500.0).in_range)

    def test_missing_temperature_does_not_fabricate_violation(self) -> None:
        verdict = adjudicate_grade_zone("PEG-400-A", None)
        self.assertTrue(verdict.in_range)
        self.assertEqual(verdict.reason, "grade_temperature_missing_unverified")
        sentinel = adjudicate_grade_zone("PEG-400-A", -999.0)
        self.assertTrue(sentinel.in_range)

    def test_boolean_predicate_and_ranked_item_adapter(self) -> None:
        self.assertFalse(is_within_grade_zone("PEG-400-A", 55.0, 400.0))
        self.assertTrue(is_within_grade_zone("PEG-1500-B", 44.0, 1500.0))
        items = [
            RankedPlanItem(1, "S1", "PEG-400-BAD", "T1", "s", "peg-v2.1", 5.0, 0.99, "passed", 1.0, False),
            RankedPlanItem(2, "S1", "PEG-400-OK", "T2", "s", "peg-v2.1", -1.0, 0.4, "passed", 1.0, False),
        ]
        ctx = {
            ("S1", "PEG-400-BAD", "T1"): (55.0, 400.0),
            ("S1", "PEG-400-OK", "T2"): (35.0, 400.0),
        }
        board_set = boards_from_ranked_items(items, zone_context=ctx)
        board = board_set.board_for("S1")
        assert board is not None
        self.assertEqual(board.recommendation.plan_code, "PEG-400-OK")
        self.assertFalse(board.entries[0].eligible)


class TestTrustAndDrift(unittest.TestCase):
    def test_status_canonicalization_accepts_chinese_and_aliases(self) -> None:
        self.assertEqual(normalize_trust_status("漂移"), "drifted")
        self.assertEqual(normalize_trust_status("可靠"), "reliable")
        self.assertEqual(normalize_trust_status("pending_retest"), "pending_retest")
        self.assertEqual(normalize_trust_status("probe_drift_confirmed"), "drifted")

    def test_baseline_adjudication_threshold(self) -> None:
        ok = evaluate_drift_baseline(probe_key="slot:TANK-07-S01", zero_offset=1.2, threshold=3.0)
        self.assertEqual(ok.status, "ok")
        bad = evaluate_drift_baseline(probe_key="slot:TANK-07-S01", observed=57.5, reference=44.0, threshold=3.0)
        self.assertEqual(bad.status, "drifted")
        self.assertAlmostEqual(bad.drift_magnitude, 13.5, places=9)

    def test_trust_index_prefers_retest_then_record_then_baseline(self) -> None:
        rec = TimberPlanRecord(
            "S1", "PEG-1500-A", "T1", 72.0, 300.0, 0.34, 1500.0, 44.0, 35.0, 180.0, 80.0,
            probe_id="P1", reading_status="reliable",
        )
        from wreck_peg_rank.decay_gate.contracts import DriftBaseline

        baseline = {"probe:P1": DriftBaseline(probe_key="probe:P1", status="drifted", drift_magnitude=6.0, threshold=3.0)}
        idx = build_trust_index([rec], baseline)
        self.assertFalse(idx[rec.canonical_key()].reliable)
        self.assertEqual(idx[rec.canonical_key()].source, "drift_baseline")

        idx_retest = build_trust_index(
            [rec], baseline, {rec.canonical_key(): "retest_confirmed"},
        )
        self.assertTrue(idx_retest[rec.canonical_key()].reliable)
        self.assertEqual(idx_retest[rec.canonical_key()].source, "late_retest")

        flagged = TimberPlanRecord(
            "S2", "PEG-1500-B", "T2", 72.0, 300.0, 0.34, 1500.0, 44.0, 35.0, 180.0, 80.0,
            reading_status="drifted", drift_offset_c=9.0,
        )
        idx_flag = build_trust_index([flagged])
        self.assertEqual(idx_flag[flagged.canonical_key()].status, "drifted")
        self.assertFalse(idx_flag[flagged.canonical_key()].reliable)

    def test_retest_overlays_replace_measurements_and_status(self) -> None:
        rec = TimberPlanRecord("S1", "PEG-1500-A", "T1", 72.0, 360.0, 0.34, 1500.0, 57.5, 40.0, 260.0, 60.0)
        key = rec.canonical_key()
        updated = apply_retest_overlays([rec], {key: {"bath_temp_c": 44.0, "reading_status": "retest_corrected", "retest_id": "RT-9"}})
        self.assertEqual(updated[0].bath_temp_c, 44.0)
        self.assertEqual(updated[0].reading_status, "retest_corrected")
        self.assertEqual(updated[0].retest_id, "RT-9")
        # Original frozen record stays untouched for old-board reconciliation.
        self.assertEqual(rec.bath_temp_c, 57.5)


class TestSpecimenBoards(unittest.TestCase):
    def test_each_specimen_gets_its_own_board_and_winner(self) -> None:
        candidates = [
            _candidate("S1", "PEG-1500-DRIFT", "T1-A", 2.0, temp=57.5),
            _candidate("S1", "PEG-1500-OK", "T1-B", 0.5, temp=44.0),
            _candidate("S2", "PEG-400", "T2-A", 1.0, temp=35.0, mw=400.0),
        ]
        board_set = build_specimen_boards(candidates, rule_epoch="peg-v2.1")
        self.assertEqual([b.specimen_id for b in board_set.boards], ["S1", "S2"])
        s1 = board_set.board_for("S1")
        self.assertIsNotNone(s1)
        assert s1 is not None
        self.assertEqual(s1.recommendation.plan_code, "PEG-1500-DRIFT")
        self.assertEqual(s1.recommendation.board_rank, 1)
        self.assertEqual(board_set.recommended_count, 2)

    def test_drift_high_score_cannot_crowd_out_reliable_same_specimen(self) -> None:
        candidates = [
            _candidate("S1", "PEG-1500-DRIFT", "T1-A", 3.0, trust_status="drifted", trust_reliable=False),
            _candidate("S1", "PEG-1500-OK", "T1-B", 0.2),
        ]
        board_set = build_specimen_boards(candidates)
        s1 = board_set.board_for("S1")
        assert s1 is not None
        drift_entry = s1.entries[0]
        self.assertEqual(drift_entry.plan_code, "PEG-1500-DRIFT")
        self.assertFalse(drift_entry.eligible)
        self.assertIn("reading_drifted", drift_entry.ineligibility_reasons)
        self.assertEqual(s1.recommendation.plan_code, "PEG-1500-OK")
        self.assertEqual(s1.recommendation_status, "recommended")

    def test_grade_zone_violation_is_ineligible_even_with_highest_score(self) -> None:
        candidates = [
            _candidate("S1", "PEG-400-BAD", "T1-A", 5.0, temp=60.0, mw=400.0),
            _candidate("S1", "PEG-400-OK", "T1-B", -1.0, temp=35.0, mw=400.0),
        ]
        board_set = build_specimen_boards(candidates)
        s1 = board_set.board_for("S1")
        assert s1 is not None
        self.assertEqual(s1.recommendation.plan_code, "PEG-400-OK")
        bad = s1.entries[0]
        self.assertFalse(bad.grade_temp_in_range)
        self.assertIn("grade_temp_out_of_range", bad.ineligibility_reasons)

    def test_board_blocked_when_no_reliable_eligible_plan(self) -> None:
        candidates = [
            _candidate("S1", "PEG-1500-X", "T1-A", 2.0, trust_status="pending_retest", trust_reliable=False),
        ]
        board_set = build_specimen_boards(candidates)
        s1 = board_set.board_for("S1")
        assert s1 is not None
        self.assertIsNone(s1.recommendation)
        self.assertEqual(s1.recommendation_status, "blocked_no_reliable_eligible_plan")

    def test_tie_break_uses_plan_code_then_specimen_then_slot(self) -> None:
        candidates_same = [
            _candidate("HULL", "PEG-1500", "T2", 0.0),
            _candidate("HULL", "PEG-1500", "T1", 0.0),
            _candidate("HULL", "PEG-0400", "T3", 0.0, mw=400.0, temp=35.0),
        ]
        board_same = build_specimen_boards(candidates_same)
        board = board_same.board_for("HULL")
        assert board is not None
        self.assertEqual(
            [(e.plan_code, e.tank_slot) for e in board.entries],
            [("PEG-0400", "T3"), ("PEG-1500", "T1"), ("PEG-1500", "T2")],
        )

    def test_digest_is_stable_and_content_sensitive(self) -> None:
        c1 = [_candidate("S1", "P1", "T1", 1.0)]
        c2 = [_candidate("S1", "P1", "T1", 1.0)]
        b1 = build_specimen_boards(c1)
        b2 = build_specimen_boards(c2)
        self.assertEqual(b1.digest, b2.digest)
        c3 = [_candidate("S1", "P1", "T1", 1.0, trust_status="drifted", trust_reliable=False)]
        b3 = build_specimen_boards(c3)
        self.assertNotEqual(b1.digest, b3.digest)

    def test_reconcile_detects_winner_switch_and_keeps_old_payload(self) -> None:
        old = build_specimen_boards([
            _candidate("S1", "DRIFT", "T1", 3.0),
            _candidate("S1", "USABLE", "T2", 0.2),
        ], board_id="old-board", board_version=1)
        new = build_specimen_boards([
            _candidate("S1", "DRIFT", "T1", 3.0, trust_status="drifted", trust_reliable=False),
            _candidate("S1", "USABLE", "T2", 0.2),
        ], board_id="new-board", board_version=2)
        report = reconcile_boards(old, new)
        self.assertEqual(report.changed_recommendation_count, 1)
        change = report.changes[0]
        self.assertTrue(change.changed)
        self.assertEqual(change.old_recommendation["plan_code"], "DRIFT")
        self.assertEqual(change.new_recommendation["plan_code"], "USABLE")
        self.assertIn("reading_drifted", change.reason)
        self.assertEqual(report.old_board_id, "old-board")
        self.assertEqual(report.new_board_id, "new-board")
        # Old board object still carries the drifted recommendation for audit.
        self.assertEqual(old.board_for("S1").recommendation.plan_code, "DRIFT")


class TestBoardEquivalence(unittest.TestCase):
    def test_narrative_records_board_equivalence_across_six_modes(self) -> None:
        records = build_narrative_records()
        report = verify_board_equivalence(records, rule_epoch="peg-v2.1", batch_size=2, seed=2026)
        self.assertTrue(report.equivalent, report.to_dict())
        self.assertTrue(report.recommendations_identical)
        self.assertTrue(report.board_orders_identical)
        self.assertTrue(report.resume_weights_match)
        self.assertLessEqual(report.max_weight_diff, 1e-12)
        self.assertEqual(len(set(report.digests_by_mode.values())), 1)

    def test_board_set_from_gated_matches_direct_pipeline_stages(self) -> None:
        records = build_narrative_records()
        profile = build_epoch_norm_profile("peg-v2.1")
        masked, _ = clip_and_mask_batch(records)
        vecs, _ = normalize_batch(masked, profile)
        gated, _ = apply_decay_gate(vecs)
        cfg = load_ranker_config("peg-v2.1")
        trust_index = build_trust_index(records)
        board = build_board_set_from_gated(
            gated, cfg.initial_weights, "peg-v2.1", trust_index=trust_index,
        )
        self.assertEqual(board.specimen_count, 3)
        by_spec = {b.specimen_id: b for b in board.boards}
        self.assertEqual(by_spec["HULL-ZONE-2"].recommendation.plan_code, "PEG-400-OK")
        self.assertEqual(by_spec["HULL-FLAG-3"].recommendation.plan_code, "PEG-1500-USABLE")
        flagged_entry = next(e for e in by_spec["HULL-FLAG-3"].entries if e.plan_code == "PEG-1500-FLAGGED")
        self.assertFalse(flagged_entry.eligible)
        self.assertEqual(flagged_entry.trust_status, "drifted")


if __name__ == "__main__":
    unittest.main()
