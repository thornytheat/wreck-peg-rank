"""Integration tests for per-specimen boards, late retests, drift baselines, concurrency, and HTTP."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from wreck_peg_rank.hull_archive import BatchConflictError
from wreck_peg_rank.http_api import create_http_server
from wreck_peg_rank.pipeline import WreckPegPipeline
from wreck_peg_rank.specimen_board.scenario import (
    NARRATIVE_RETEST,
    NARRATIVE_RETEST_ID,
    build_narrative_records,
)


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _board_recs(board_payload: dict) -> dict[str, dict | None]:
    return {b["specimen_id"]: b["recommendation"] for b in board_payload["boards"]}


class TestDriftRetestPipelineFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.pipe = WreckPegPipeline(db_path=":memory:")

    def tearDown(self) -> None:
        self.pipe.close()

    def test_narrative_flow_board_zone_retest_and_old_board_audit(self) -> None:
        records = build_narrative_records()
        first = self.pipe.process_batch(
            "flow-batch-1", records, rule_epoch="peg-v2.1",
            shard_id="flow-shard-1", batch_size=2,
        )
        first_recs = {sid: rec["plan_code"] for sid, rec in _board_recs(first["specimen_boards"]).items()}
        # The drifted high-score plan wins before the late retest; the zone
        # violator and the explicitly flagged plan are already protected.
        self.assertEqual(first_recs["HULL-DRIFT-1"], "PEG-1500-DRIFT")
        self.assertEqual(first_recs["HULL-ZONE-2"], "PEG-400-OK")
        self.assertEqual(first_recs["HULL-FLAG-3"], "PEG-1500-USABLE")
        self.assertEqual(first["grade_zones"]["grade_temp_out_of_range"], 1)

        retest = self.pipe.apply_retest(
            NARRATIVE_RETEST, retest_id=NARRATIVE_RETEST_ID, rule_epoch="peg-v2.1",
        )
        self.assertFalse(retest["replayed"])
        after_recs = {sid: rec["plan_code"] for sid, rec in _board_recs(retest["specimen_boards"]).items()}
        self.assertEqual(after_recs["HULL-DRIFT-1"], "PEG-1500-RELIABLE")
        self.assertEqual(retest["reconciliation"]["changed_recommendation_count"], 1)
        self.assertIn("reading_drifted", retest["reconciliation"]["changes"][0]["reason"])

        # Old board remains immutable and reconcilable.
        old_id = retest["reconciliation"]["old_board_id"]
        old_view = self.pipe.query_boards(board_id=old_id)
        old_recs = {sid: rec["plan_code"] for sid, rec in _board_recs(old_view["board"]).items()}
        self.assertEqual(old_recs["HULL-DRIFT-1"], "PEG-1500-DRIFT")

        history = self.pipe.query_boards(rule_epoch="peg-v2.1", specimen_id="HULL-DRIFT-1")
        versions = [(item["board_version"], (item["board"]["recommendation"] or {}).get("plan_code"))
                    for item in history["specimen_history"]]
        self.assertEqual(versions[0], (1, "PEG-1500-DRIFT"))
        self.assertEqual(versions[-1][1], "PEG-1500-RELIABLE")

        # Retest idempotency replays the stored result (with hydrated board).
        replay = self.pipe.apply_retest(NARRATIVE_RETEST, retest_id=NARRATIVE_RETEST_ID)
        self.assertTrue(replay["replayed"])
        self.assertEqual(
            _board_recs(replay["specimen_boards"])["HULL-DRIFT-1"]["plan_code"],
            "PEG-1500-RELIABLE",
        )

        # Same batch id + same digest replays and hydrates the full board.
        batch_replay = self.pipe.process_batch(
            "flow-batch-1", records, rule_epoch="peg-v2.1",
            shard_id="flow-shard-1", batch_size=2,
        )
        self.assertTrue(batch_replay["replayed"])
        self.assertIn("specimen_boards", batch_replay)
        self.assertEqual(
            _board_recs(batch_replay["specimen_boards"])["HULL-DRIFT-1"]["plan_code"],
            "PEG-1500-DRIFT",
        )

    def test_retest_digest_conflict_raises(self) -> None:
        records = build_narrative_records()
        self.pipe.process_batch("conflict-batch", records, shard_id="conflict-shard")
        self.pipe.apply_retest(NARRATIVE_RETEST, retest_id="RT-CONFLICT")
        different = [dict(NARRATIVE_RETEST[0], detail="different payload")]
        with self.assertRaises(BatchConflictError):
            self.pipe.apply_retest(different, retest_id="RT-CONFLICT")

    def test_corrected_retest_recompute_matches_clean_corrected_ingestion(self) -> None:
        drifted = {
            "specimen_id": "HULL-W", "plan_code": "PEG-1500-DRIFT", "tank_slot": "TANK-W-S1",
            "desalt_hours": 72.0, "max_moisture_pct": 360.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 57.5, "bath_conc_pct": 40.0,
            "soak_duration_h": 260.0, "chloride_ppm": 60.0, "target_retention": 0.8,
        }
        reliable = {
            "specimen_id": "HULL-W", "plan_code": "PEG-1500-OK", "tank_slot": "TANK-W-S2",
            "desalt_hours": 72.0, "max_moisture_pct": 300.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 44.0, "bath_conc_pct": 35.0,
            "soak_duration_h": 180.0, "chloride_ppm": 90.0, "target_retention": 0.8,
        }
        self.pipe.process_batch("w-batch", [drifted, reliable], rule_epoch="peg-v2.1",
                                shard_id="w-shard", batch_size=2)
        corrected = dict(drifted, bath_temp_c=44.0, bath_conc_pct=35.0,
                          reading_status="retest_corrected")
        self.pipe.apply_retest(
            [{"specimen_id": "HULL-W", "plan_code": "PEG-1500-DRIFT", "tank_slot": "TANK-W-S1",
              "verdict": "retest_corrected", "bath_temp_c": 44.0, "bath_conc_pct": 35.0}],
            retest_id="rt-correct-1",
        )

        clean = WreckPegPipeline(db_path=":memory:")
        try:
            clean.process_batch("clean-w-batch", [corrected, reliable], rule_epoch="peg-v2.1",
                                shard_id="w-shard", batch_size=2)
            live_ckpt = self.pipe.store.get_checkpoint("peg-v2.1")
            clean_ckpt = clean.store.get_checkpoint("peg-v2.1")
            assert live_ckpt is not None and clean_ckpt is not None
            self.assertEqual(live_ckpt.weights, clean_ckpt.weights)
            self.assertEqual(live_ckpt.reduction_digest, clean_ckpt.reduction_digest)
        finally:
            clean.close()

    def test_drift_baseline_registration_republishes_current_board(self) -> None:
        high = {
            "specimen_id": "HULL-BASE", "plan_code": "PEG-1500-HIGH", "tank_slot": "TANK-B-S1",
            "desalt_hours": 72.0, "max_moisture_pct": 360.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 57.0, "bath_conc_pct": 40.0,
            "soak_duration_h": 260.0, "chloride_ppm": 60.0, "target_retention": 0.8,
        }
        usable = {
            "specimen_id": "HULL-BASE", "plan_code": "PEG-1500-USABLE", "tank_slot": "TANK-B-S2",
            "desalt_hours": 72.0, "max_moisture_pct": 300.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 44.0, "bath_conc_pct": 35.0,
            "soak_duration_h": 180.0, "chloride_ppm": 90.0, "target_retention": 0.8,
        }
        first = self.pipe.process_batch("base-batch", [high, usable], shard_id="base-shard", batch_size=2)
        recs = _board_recs(first["specimen_boards"])
        self.assertEqual(recs["HULL-BASE"]["plan_code"], "PEG-1500-HIGH")

        report = self.pipe.register_drift_baseline(
            probe_key="slot:TANK-B-S1", tank_slot="TANK-B-S1",
            zero_offset=13.0, threshold=3.0, status="drifted",
            detail="bench calibration", rule_epoch="peg-v2.1",
        )
        recs2 = _board_recs(report["specimen_boards"])
        self.assertEqual(recs2["HULL-BASE"]["plan_code"], "PEG-1500-USABLE")
        self.assertEqual(report["reconciliation"]["changed_recommendation_count"], 1)
        baselines = self.pipe.store.list_drift_baselines()
        self.assertIn("slot:TANK-B-S1", baselines)
        self.assertEqual(baselines["slot:TANK-B-S1"].status, "drifted")

        # A later batch under a fresh shard still honors the durable baseline.
        later = self.pipe.process_batch("base-batch-2", [high, usable], shard_id="base-shard-2", batch_size=2)
        self.assertEqual(
            _board_recs(later["specimen_boards"])["HULL-BASE"]["plan_code"],
            "PEG-1500-USABLE",
        )


class TestFileBackedResumeAndConcurrency(unittest.TestCase):
    def test_file_db_restart_keeps_boards_and_retest_is_replayable(self) -> None:
        records = [r.to_dict() for r in build_narrative_records()]
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "resume.sqlite3")
            pipe1 = WreckPegPipeline(db_path=db_path)
            try:
                pipe1.process_batch("resume-batch", records, shard_id="resume-shard", batch_size=3)
                pipe1.apply_retest(NARRATIVE_RETEST, retest_id=NARRATIVE_RETEST_ID)
                summary = pipe1.archive_summary()
                self.assertEqual(summary["board_count"], 2)
                self.assertEqual(summary["retest_count"], 1)
            finally:
                pipe1.close()

            pipe2 = WreckPegPipeline(db_path=db_path)
            try:
                view = pipe2.query_boards(rule_epoch="peg-v2.1")
                self.assertIsNotNone(view["current"])
                self.assertEqual(view["current"]["trigger"], "late_retest")
                self.assertEqual(len(view["history"]), 2)
                recs = _board_recs(view["current"])
                self.assertEqual(recs["HULL-DRIFT-1"]["plan_code"], "PEG-1500-RELIABLE")
                # Re-applying the same retest after restart is an idempotent replay.
                replay = pipe2.apply_retest(NARRATIVE_RETEST, retest_id=NARRATIVE_RETEST_ID)
                self.assertTrue(replay["replayed"])
                self.assertEqual(
                    _board_recs(replay["specimen_boards"])["HULL-DRIFT-1"]["plan_code"],
                    "PEG-1500-RELIABLE",
                )
            finally:
                pipe2.close()

    def test_concurrent_epoch_switch_after_retest_never_resurrects_drift(self) -> None:
        pipe = WreckPegPipeline(db_path=":memory:")
        drift, usable = self._concurrency_records()
        pipe.process_batch("conc-init", [drift, usable], rule_epoch="peg-v2.1", shard_id="conc-init-shard")
        retest_payload = [{"specimen_id": "HULL-CONC", "plan_code": "PEG-1500-DRIFT",
                           "tank_slot": "TANK-C-S1", "verdict": "drifted"}]
        # Retest takes effect first; the concurrent wave below is the "换版" storm.
        pipe.apply_retest(retest_payload, retest_id="conc-retest-id")
        pipe.register_rule_epoch(
            "peg-v3.0", [0.30, -0.20, 0.25, 0.10, 0.28, 0.15, -0.20],
            learning_rate=0.05,
        )

        errors: list[BaseException] = []

        def submit_batch(index: int, epoch: str) -> None:
            try:
                batch_records = [
                    dict(drift, shard_id=f"conc-rec-d-{epoch}-{index}"),
                    dict(usable, shard_id=f"conc-rec-u-{epoch}-{index}"),
                ]
                pipe.process_batch(
                    f"conc-batch-{epoch}-{index}", batch_records, rule_epoch=epoch,
                    shard_id=f"conc-shard-{epoch}-{index}", batch_size=2,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=submit_batch, args=(i, "peg-v2.1")) for i in range(10)]
        threads += [threading.Thread(target=submit_batch, args=(i, "peg-v2.2")) for i in range(5)]
        threads += [threading.Thread(target=submit_batch, args=(i, "peg-v3.0")) for i in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive(), "concurrent worker hung")
        self.assertEqual(errors, [])

        # Across every rule generation, the current board must keep the reliable
        # same-specimen plan as the recommendation; the invalidated key is blocked.
        for epoch in ("peg-v2.1", "peg-v2.2", "peg-v3.0"):
            view = pipe.query_boards(rule_epoch=epoch)
            self.assertIsNotNone(view["current"], epoch)
            recs = _board_recs(view["current"])  # type: ignore[arg-type]
            self.assertEqual(recs["HULL-CONC"]["plan_code"], "PEG-1500-RELIABLE", epoch)
            blocked = next(
                e for b in view["current"]["boards"] if b["specimen_id"] == "HULL-CONC"
                for e in b["entries"] if e["plan_code"] == "PEG-1500-DRIFT"
            )
            self.assertFalse(blocked["eligible"])
            self.assertEqual(blocked["trust_status"], "drifted")
        pipe.close()

    def test_threaded_duplicate_retests_are_idempotent_and_lock_safe(self) -> None:
        pipe = WreckPegPipeline(db_path=":memory:")
        drift, usable = self._concurrency_records()
        pipe.process_batch("conc-init-2", [drift, usable], rule_epoch="peg-v2.1", shard_id="conc-init-shard-2")
        payload = [{"specimen_id": "HULL-CONC", "plan_code": "PEG-1500-DRIFT",
                    "tank_slot": "TANK-C-S1", "verdict": "drifted"}]
        errors: list[BaseException] = []

        def apply_same_retest() -> None:
            try:
                pipe.apply_retest(payload, retest_id="conc-dup-retest")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def submit_batch(index: int) -> None:
            try:
                pipe.process_batch(
                    f"conc-stress-batch-{index}",
                    [dict(drift, shard_id=f"sd-{index}-d"), dict(usable, shard_id=f"sd-{index}-u")],
                    rule_epoch="peg-v2.1", shard_id=f"conc-stress-shard-{index}", batch_size=2,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=apply_same_retest) for _ in range(4)]
        threads += [threading.Thread(target=submit_batch, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive(), "worker hung")
        self.assertEqual(errors, [])

        # A final fresh retest projection deterministically converges the current
        # board to the reliable recommendation after the chaotic interleaving.
        final = pipe.apply_retest(payload, retest_id="conc-final-retest")
        self.assertEqual(
            _board_recs(final["specimen_boards"])["HULL-CONC"]["plan_code"],
            "PEG-1500-RELIABLE",
        )
        pipe.close()

    @staticmethod
    def _concurrency_records() -> tuple[dict, dict]:
        drift = {
            "specimen_id": "HULL-CONC", "plan_code": "PEG-1500-DRIFT", "tank_slot": "TANK-C-S1",
            "desalt_hours": 72.0, "max_moisture_pct": 360.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 57.5, "bath_conc_pct": 40.0,
            "soak_duration_h": 260.0, "chloride_ppm": 60.0, "target_retention": 0.8,
        }
        usable = {
            "specimen_id": "HULL-CONC", "plan_code": "PEG-1500-RELIABLE", "tank_slot": "TANK-C-S2",
            "desalt_hours": 72.0, "max_moisture_pct": 300.0, "basic_density_g_cm3": 0.34,
            "peg_molecular_weight": 1500.0, "bath_temp_c": 44.0, "bath_conc_pct": 35.0,
            "soak_duration_h": 180.0, "chloride_ppm": 90.0, "target_retention": 0.8,
        }
        return drift, usable


class TestBoardHttpApi(unittest.TestCase):
    def test_board_retest_drift_and_reconcile_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "board_api.sqlite3")
            server = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                status, routes = _http_json(f"{base}/routes")
                self.assertEqual(status, 200)
                paths = {r["path"] for r in routes["routes"]}
                for expected in ("/wreck/boards", "/wreck/retests", "/wreck/drift/baseline",
                                 "/wreck/board-reconciliation", "/wreck/boards/reconcile"):
                    self.assertIn(expected, paths)

                records = [r.to_dict() for r in build_narrative_records()]
                status, ranked = _http_json(
                    f"{base}/wreck/peg/rank", method="POST",
                    body={"batch_id": "http-board-b1", "shard_id": "http-board-shard",
                          "rule_epoch": "peg-v2.1", "batch_size": 2, "records": records},
                )
                self.assertEqual(status, 200, ranked)
                self.assertEqual(len(ranked["ranked_plans"]), 6)
                self.assertIn("specimen_boards", ranked)
                self.assertIn("boards", ranked)  # HTTP-facing alias

                status, boards_view = _http_json(f"{base}/wreck/boards?rule_epoch=peg-v2.1")
                self.assertEqual(status, 200)
                self.assertIsNotNone(boards_view["current"])
                self.assertEqual(
                    _board_recs(boards_view["current"])["HULL-ZONE-2"]["plan_code"], "PEG-400-OK",
                )

                status, retest = _http_json(
                    f"{base}/wreck/retests", method="POST",
                    body={"retest_id": NARRATIVE_RETEST_ID, "rule_epoch": "peg-v2.1",
                          "items": NARRATIVE_RETEST},
                )
                self.assertEqual(status, 200, retest)
                self.assertEqual(
                    _board_recs(retest["specimen_boards"])["HULL-DRIFT-1"]["plan_code"],
                    "PEG-1500-RELIABLE",
                )
                old_id = retest["reconciliation"]["old_board_id"]
                status, recon = _http_json(
                    f"{base}/wreck/board-reconciliation?old_board_id={old_id}"
                )
                self.assertEqual(status, 200)
                self.assertEqual(recon["changed_recommendation_count"], 1)

                status, drift = _http_json(
                    f"{base}/wreck/drift/baseline", method="POST",
                    body={"probe_key": "slot:TANK-09-S02", "tank_slot": "TANK-09-S02",
                          "zero_offset": 4.0, "threshold": 3.0, "status": "drifted"},
                )
                self.assertEqual(status, 200, drift)
                self.assertEqual(drift["drift_baseline"]["status"], "drifted")

                status, missing = _http_json(f"{base}/wreck/boards?board_id=board-does-not-exist")
                self.assertEqual(status, 404)

                status, bad = _http_json(
                    f"{base}/wreck/retests", method="POST", body={"items": []},
                )
                self.assertEqual(status, 400, bad)
            finally:
                server.shutdown()
                server.server_close()
                server.pipeline.close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
