"""End-to-end orchestration pipeline for shipwreck timber PEG consolidation ranking.

Beyond the original intake -> norm -> gate -> combine -> rank -> archive path,
this layer publishes one deterministic board per cabin timber specimen, adjudicates
PEG grade temperature windows and reading-reliability state, applies late retests
as durable recomputations, and keeps immutable board versions for reconciliation.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from wreck_peg_rank.conserve_audit.service import compare_rankings, verify_five_state_equivalence
from wreck_peg_rank.decay_gate.contracts import DecayGatePolicy
from wreck_peg_rank.decay_gate.drift import (
    apply_retest_overlays,
    build_trust_index,
    evaluate_drift_baseline,
)
from wreck_peg_rank.decay_gate.service import apply_decay_gate, default_decay_gate_policy
from wreck_peg_rank.hull_archive.contracts import (
    ArchiveSnapshot,
    OptimisticLockError,
    RuleEpochRecord,
    WeightCheckpoint,
)
from wreck_peg_rank.hull_archive.service import HullArchiveStore, compute_payload_digest
from wreck_peg_rank.polymer_norm.service import build_epoch_norm_profile, normalize_batch
from wreck_peg_rank.specimen_board.service import (
    build_board_set_from_gated,
    reconcile_boards,
)
from wreck_peg_rank.soak_ranker.contracts import RankerConfig
from wreck_peg_rank.soak_ranker.service import SoakRankerAccumulator, load_ranker_config, rank_gated_vectors
from wreck_peg_rank.timber_intake.contracts import DesaltWindow, TimberPlanRecord
from wreck_peg_rank.timber_intake.service import (
    clip_and_mask_batch,
    default_desalt_window,
    parse_timber_records,
    slice_micro_batches,
)

_RETEST_MEASUREMENT_FIELDS = (
    "desalt_hours", "max_moisture_pct", "basic_density_g_cm3", "peg_molecular_weight",
    "bath_temp_c", "bath_conc_pct", "soak_duration_h", "chloride_ppm",
    "volume_dm3", "thickness_mm", "target_retention",
)

# Response keys that carry the full board projection. The canonical key is
# ``specimen_boards``; the aliases cover the naming variants used by callers.
_BOARD_RESPONSE_KEYS = ("specimen_boards", "boards", "per_specimen_boards", "specimen_rankings")


def board_response_aliases(board_dict: dict[str, Any]) -> dict[str, Any]:
    """Return all accepted response keys pointing at one board payload object."""
    return {key: board_dict for key in _BOARD_RESPONSE_KEYS}


def _item_canonical_key(item: dict[str, Any]) -> tuple[str, str, str] | None:
    raw_key = item.get("canonical_key") or item.get("key")
    if isinstance(raw_key, (list, tuple)) and len(raw_key) >= 3:
        return tuple(str(part).strip() for part in raw_key[:3])  # type: ignore[return-value]
    specimen = str(item.get("specimen_id", "") or "").strip()
    plan = str(item.get("plan_code", "") or "").strip()
    slot = str(item.get("tank_slot", "") or "").strip()
    if specimen and plan and slot:
        return (specimen, plan, slot)
    return None


def _item_pair(item: dict[str, Any]) -> tuple[str, str] | None:
    specimen = str(item.get("specimen_id", "") or "").strip()
    plan = str(item.get("plan_code", "") or "").strip()
    if specimen and plan:
        return (specimen, plan)
    return None


def hydrate_board_payload(store: HullArchiveStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Attach the immutable full board snapshot referenced by a slim receipt."""
    hydrated = dict(payload)
    ref = hydrated.get("board_ref")
    board_meta = hydrated.get("board") if isinstance(hydrated.get("board"), dict) else {}
    board_id = str((ref or {}).get("board_id") or board_meta.get("board_id") or "")
    if board_id and not hydrated.get("specimen_boards"):
        snapshot = store.get_board_snapshot(board_id)
        if snapshot is not None:
            hydrated.update(board_response_aliases(snapshot.board_payload))
            hydrated["recommendations"] = snapshot.board_payload.get("recommendations", [])
    return hydrated


class WreckPegPipeline:
    """Coordinates intake, normalization, decay gating, micro-batch ranking, and WAL archive."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        window: DesaltWindow | None = None,
        gate_policy: DecayGatePolicy | None = None,
    ) -> None:
        self.store = HullArchiveStore(db_path=db_path)
        self.window = window or default_desalt_window()
        self.gate_policy = gate_policy or default_decay_gate_policy()
        # Serializes high-level read-modify-write transitions inside one process so
        # a concurrent epoch switch / batch cannot interleave a retest projection.
        self._op_lock = threading.RLock()
        for epoch in ("peg-v2.1", "peg-v2.2"):
            try:
                self.store.register_rule_epoch(load_ranker_config(epoch))
            except KeyError:
                continue

    def close(self) -> None:
        self.store.close()

    def register_rule_epoch(
        self, rule_epoch: str, initial_weights: Sequence[float],
        learning_rate: float = 0.08, l2_penalty: float = 0.015, max_grad_norm: float = 1.5,
    ) -> RuleEpochRecord:
        cfg = RankerConfig(rule_epoch, tuple(float(w) for w in initial_weights), float(learning_rate), float(l2_penalty), float(max_grad_norm))
        return self.store.register_rule_epoch(cfg)

    def _resolve_epoch_config(self, rule_epoch: str) -> RankerConfig:
        stored = self.store.get_rule_epoch(rule_epoch)
        if stored is not None:
            return RankerConfig(stored.rule_epoch, stored.initial_weights, stored.learning_rate, stored.l2_penalty, stored.max_grad_norm)
        cfg = load_ranker_config(rule_epoch)
        self.store.register_rule_epoch(cfg)
        return cfg

    def _resolve_norm_profile(self, rule_epoch: str):
        try:
            return build_epoch_norm_profile(rule_epoch)
        except KeyError:
            # Unknown registered generations reuse the v2.1 scaling geometry but
            # must carry the requested epoch label so the strict epoch lock and
            # per-epoch board projections stay consistent.
            fallback = build_epoch_norm_profile("peg-v2.1")
            return replace(fallback, rule_epoch=rule_epoch)

    # ------------------------------------------------------- trust / retest context
    def _retest_context_maps(
        self, rule_epoch: str, expansion_records: Sequence[TimberPlanRecord],
    ) -> tuple[dict[str, Any], dict[tuple[str, str, str], str], dict[tuple[str, str, str], dict[str, Any]]]:
        """Load durable drift baselines and all applied retests into lookup maps.

        Reading reliability is a physical fact about a probe/specimen and is
        shared across rule generations, so retest verdicts are loaded from every
        epoch even though gradient accumulation and checkpoints stay epoch-locked.
        Pair-only retest items (specimen + plan without slot) are expanded to
        every matching canonical record so out-of-order/partial payloads still
        resolve deterministically.
        """
        baselines = self.store.list_drift_baselines()
        status_by_key: dict[tuple[str, str, str], str] = {}
        overlay_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        pair_status: dict[tuple[str, str], str] = {}
        pair_overlay: dict[tuple[str, str], dict[str, Any]] = {}

        for retest in self.store.list_retests(None):
            for item in retest.items_payload:
                if not isinstance(item, dict):
                    continue
                verdict = item.get("verdict") or item.get("reading_status") or item.get("trust_status")
                overlay = {key: value for key, value in item.items() if key in _RETEST_MEASUREMENT_FIELDS or key in {
                    "reading_status", "verdict", "trust_status", "retest_id", "probe_id",
                }}
                overlay["retest_id"] = retest.retest_id
                if verdict:
                    overlay["reading_status"] = str(verdict)
                key = _item_canonical_key(item)
                if key is not None:
                    overlay_by_key[key] = overlay
                    if verdict:
                        status_by_key[key] = str(verdict)
                else:
                    pair = _item_pair(item)
                    if pair is not None:
                        pair_overlay[pair] = overlay
                        if verdict:
                            pair_status[pair] = str(verdict)

        for record in expansion_records:
            key = record.canonical_key()
            if key in overlay_by_key:
                continue
            pair = (record.specimen_id.strip(), record.plan_code.strip())
            if pair in pair_overlay:
                overlay_by_key[key] = pair_overlay[pair]
                if pair in pair_status:
                    status_by_key[key] = pair_status[pair]
        return baselines, status_by_key, overlay_by_key

    @staticmethod
    def _trust_stats(trust_index: Mapping[tuple[str, str, str], Any]) -> dict[str, int]:
        reliable = sum(1 for verdict in trust_index.values() if verdict.reliable)
        drifted = sum(1 for verdict in trust_index.values() if verdict.status == "drifted")
        pending = sum(1 for verdict in trust_index.values() if verdict.status == "pending_retest")
        return {
            "candidate_keys": len(trust_index),
            "reliable": reliable,
            "drifted": drifted,
            "pending_retest": pending,
            "unreliable": len(trust_index) - reliable,
        }

    @staticmethod
    def _zone_stats(board_dict: dict[str, Any]) -> dict[str, int]:
        entries = [entry for board in board_dict.get("boards", []) for entry in board.get("entries", [])]
        graded = [entry for entry in entries if entry.get("grade_key")]
        return {
            "total_entries": len(entries),
            "graded_entries": len(graded),
            "unknown_grade_entries": len(entries) - len(graded),
            "grade_temp_out_of_range": sum(1 for entry in graded if entry.get("grade_temp_in_range") is False),
            "recommended_count": int(board_dict.get("recommended_count", 0)),
        }

    def _publish_board(
        self,
        *,
        rule_epoch: str,
        gated_all: Sequence[Any],
        weights: Sequence[float],
        records_for_trust: Sequence[TimberPlanRecord],
        trigger: str,
        board_id: str,
        parent_board_id: str = "",
        batch_id: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any], Any, Any]:
        """Build the current per-specimen board, persist an immutable snapshot, and reconcile."""
        baselines, status_map, _ = self._retest_context_maps(rule_epoch, records_for_trust)
        trust_index = build_trust_index(records_for_trust, baselines, status_map)
        version = self.store.next_board_version(rule_epoch)
        board_set = build_board_set_from_gated(
            gated_all, weights, rule_epoch, trust_index=trust_index,
            board_id=board_id, board_version=version, trigger=trigger,
        )
        board_dict = board_set.to_dict()
        previous = self.store.get_current_board(rule_epoch)
        if not parent_board_id and previous is not None:
            parent_board_id = previous.board_id
        reconciliation = reconcile_boards(
            previous.board_payload if previous is not None else {"board_id": "", "boards": []},
            board_dict,
        )
        board_rec = self.store.save_board_snapshot(
            rule_epoch=rule_epoch,
            board_payload=board_dict,
            digest=board_set.digest,
            weights=weights,
            trigger=trigger,
            batch_id=batch_id,
            parent_board_id=parent_board_id,
            board_id=board_id,
        )
        board_dict["board_version"] = board_rec.board_version
        board_meta = {
            "board_id": board_rec.board_id,
            "board_version": board_rec.board_version,
            "digest": board_rec.digest,
            "trigger": trigger,
            "parent_board_id": parent_board_id,
            "created_at": board_rec.created_at,
        }
        return board_dict, board_meta, reconciliation, trust_index

    def _replay_active_ledger(
        self, rule_epoch: str,
    ) -> tuple[list[Any], list[TimberPlanRecord], SoakRankerAccumulator, int, str]:
        """Replay all active shard ledger entries with retest overlays and per-entry steps.

        This mirrors the late-shard rollback semantics: replaying the remaining
        committed entries in commit order reproduces the checkpoint a clean
        ingestion of the same (possibly retest-corrected) records would reach.
        """
        cfg = self._resolve_epoch_config(rule_epoch)
        norm_profile = self._resolve_norm_profile(rule_epoch)
        entries = self.store.list_active_shard_entries(rule_epoch)
        parsed_entries: list[tuple[Any, list[TimberPlanRecord]]] = []
        all_records: list[TimberPlanRecord] = []
        for entry in entries:
            recs = parse_timber_records(
                entry.records_payload, default_rule_epoch=rule_epoch, default_shard_id=entry.shard_id,
            )
            parsed_entries.append((entry, recs))
            all_records.extend(recs)

        _, _, overlay_map = self._retest_context_maps(rule_epoch, all_records)
        accumulator = SoakRankerAccumulator(cfg, initial_weights=cfg.initial_weights, strict_epoch_lock=True)
        all_gated: list[Any] = []
        effective_records: list[TimberPlanRecord] = []
        replayed_steps = 0
        last_digest = "initial"
        for entry, recs in parsed_entries:
            effective = apply_retest_overlays(recs, overlay_map) if overlay_map else recs
            masked, _ = clip_and_mask_batch(effective, window=self.window, keep_masked=True)
            vecs, _ = normalize_batch(masked, norm_profile)
            gated, _ = apply_decay_gate(vecs, self.gate_policy)
            accumulator.accumulate_micro_batch(gated, incoming_epoch=rule_epoch, new_config=cfg)
            step_res = accumulator.finalize_step()
            if step_res.active_count > 0:
                replayed_steps += 1
                last_digest = step_res.reduction_digest
            all_gated.extend(gated)
            effective_records.extend(effective)
        return all_gated, effective_records, accumulator, replayed_steps, last_digest

    def process_batch(
        self, batch_id: str, raw_records: Sequence[TimberPlanRecord | dict[str, Any]],
        rule_epoch: str = "peg-v2.1", shard_id: str | None = None,
        batch_size: int = 8, verify_equivalence: bool = False,
    ) -> dict[str, Any]:
        """Run one consolidation batch through all stages and persist idempotently."""
        if not batch_id or not batch_id.strip():
            raise ValueError("batch_id must be non-empty")
        with self._op_lock:
            resolved_shard = shard_id or f"shard-{batch_id}"
            records = parse_timber_records(raw_records, default_rule_epoch=rule_epoch, default_shard_id=resolved_shard)
            serialized = [rec.to_dict() for rec in records]
            digest = compute_payload_digest({"rule_epoch": rule_epoch, "shard_id": resolved_shard, "records": serialized})

            existing = self.store.lookup_batch_receipt(batch_id, digest)
            if existing is not None:
                replayed = hydrate_board_payload(self.store, existing.response_payload)
                replayed["replayed"] = True
                return replayed

            cfg = self._resolve_epoch_config(rule_epoch)
            ckpt = self.store.get_checkpoint(rule_epoch)
            assert ckpt is not None
            norm_profile = self._resolve_norm_profile(rule_epoch)

            masked, intake_summary = clip_and_mask_batch(records, window=self.window, keep_masked=True)
            partitions = slice_micro_batches(masked, batch_size=max(1, batch_size), active_only=True)
            accumulator = SoakRankerAccumulator(cfg, initial_weights=ckpt.weights, strict_epoch_lock=False)
            all_gated = []
            norm_stats = {"sentinel_replacements": 0, "extreme_compressions": 0, "zero_variance_guarded": 0}
            gate_stats = {"passed_count": 0, "damped_outlier_count": 0, "quarantined_count": 0, "keel_protected_count": 0}

            for part in partitions:
                vecs, norm_rep = normalize_batch(part.records, norm_profile)
                gated, gate_rep = apply_decay_gate(vecs, self.gate_policy)
                accumulator.accumulate_micro_batch(gated, incoming_epoch=rule_epoch, new_config=cfg)
                all_gated.extend(gated)
                norm_stats["sentinel_replacements"] += norm_rep.sentinel_replacements
                norm_stats["extreme_compressions"] += norm_rep.extreme_compressions
                norm_stats["zero_variance_guarded"] += norm_rep.zero_variance_guarded
                gate_stats["passed_count"] += gate_rep.passed_count
                gate_stats["damped_outlier_count"] += gate_rep.damped_outlier_count
                gate_stats["quarantined_count"] += gate_rep.quarantined_count
                gate_stats["keel_protected_count"] += gate_rep.keel_protected_count

            pre_ranked = rank_gated_vectors(all_gated, ckpt.weights, rule_epoch)
            step_res = accumulator.finalize_step()
            post_ranked = rank_gated_vectors(all_gated, step_res.updated_weights, rule_epoch)
            consistency = compare_rankings(pre_ranked, post_ranked)

            board_id = f"board-{rule_epoch}-batch-{batch_id}"
            board_dict, board_meta, reconciliation, trust_index = self._publish_board(
                rule_epoch=rule_epoch,
                gated_all=all_gated,
                weights=step_res.updated_weights,
                records_for_trust=records,
                trigger="batch_commit",
                board_id=board_id,
                batch_id=batch_id,
            )

            response: dict[str, Any] = {
                "batch_id": batch_id, "shard_id": resolved_shard, "rule_epoch": rule_epoch, "replayed": False,
                "intake": asdict(intake_summary), "normalization": norm_stats, "decay_gate": gate_stats,
                "step": {
                    "active_count": step_res.active_count, "total_weight": round(step_res.total_weight, 8),
                    "mean_loss": round(step_res.mean_loss, 12), "raw_grad_norm": round(step_res.raw_grad_norm, 12),
                    "clipped_grad_norm": round(step_res.clipped_grad_norm, 12), "was_clipped": step_res.was_clipped,
                    "reduction_digest": step_res.reduction_digest, "score_mean": round(step_res.score_mean, 12),
                    "score_variance": round(step_res.score_variance, 12),
                },
                "weights": [round(w, 12) for w in step_res.updated_weights],
                "consistency": consistency.to_dict(),
                "ranked_plans": [item.to_dict() for item in post_ranked],
                "board": board_meta,
                **board_response_aliases(board_dict),
                "recommendations": board_dict["recommendations"],
                "board_reconciliation": reconciliation.to_dict(),
                "reliability": self._trust_stats(trust_index),
                "grade_zones": self._zone_stats(board_dict),
            }
            if verify_equivalence:
                response["five_state_audit"] = verify_five_state_equivalence(records, rule_epoch, max(1, batch_size)).to_dict()

            # The receipt voucher stays slim: the full board lives in the immutable
            # board_snapshots table and is rehydrated when the batch is replayed.
            stored_response = dict(response)
            for board_key in _BOARD_RESPONSE_KEYS:
                stored_response.pop(board_key, None)
            stored_response.pop("recommendations", None)
            stored_response["board_ref"] = dict(response["board"])

            new_ckpt, receipt = self.store.commit_batch_transaction(
                batch_id, digest, rule_epoch, resolved_shard, ckpt.revision, ckpt.weights,
                step_res.updated_weights, ckpt.step_index + (1 if step_res.active_count > 0 else 0),
                step_res.reduction_digest, serialized, stored_response,
            )
            if receipt.replayed:
                replayed = hydrate_board_payload(self.store, receipt.response_payload)
                replayed["replayed"] = True
                return replayed
            return dict(response, checkpoint_revision=new_ckpt.revision)

    def apply_retest(
        self,
        observations: Sequence[TimberPlanRecord | dict[str, Any]],
        retest_id: str | None = None,
        rule_epoch: str | None = None,
    ) -> dict[str, Any]:
        """Apply a late-arriving retest: idempotent ledger, corrected replay, new board."""
        items: list[dict[str, Any]] = []
        for obs in observations:
            if isinstance(obs, TimberPlanRecord):
                items.append(obs.to_dict())
            elif isinstance(obs, dict):
                items.append(dict(obs))
            else:
                raise TypeError("retest observations must be dicts or TimberPlanRecord instances")
        if not items:
            raise ValueError("retest observations must be a non-empty list")

        hint_epoch = rule_epoch or next(
            (str(item.get("rule_epoch")) for item in items if item.get("rule_epoch")), "peg-v2.1",
        )
        digest = compute_payload_digest({"retest_id": retest_id or "", "rule_epoch": hint_epoch, "items": items})
        resolved_id = retest_id or f"retest-{digest[:16]}"

        with self._op_lock:
            existing = self.store.lookup_retest(resolved_id, digest)
            if existing is not None:
                replayed = hydrate_board_payload(self.store, existing.response_payload)
                replayed["replayed"] = True
                return replayed

            epoch = self._infer_epoch_for_items(items, hint_epoch)
            self.store.save_retest(
                retest_id=resolved_id, payload_digest=digest, rule_epoch=epoch, items_payload=items,
            )

            last_error: OptimisticLockError | None = None
            for _attempt in range(6):
                ckpt = self.store.get_checkpoint(epoch)
                if ckpt is None:
                    cfg = load_ranker_config(epoch)
                    self.store.register_rule_epoch(cfg)
                    ckpt = self.store.get_checkpoint(epoch)
                    assert ckpt is not None
                try:
                    all_gated, effective_records, accumulator, steps, last_digest = self._replay_active_ledger(epoch)
                    baselines, status_map, _ = self._retest_context_maps(epoch, effective_records)
                    trust_index = build_trust_index(effective_records, baselines, status_map)
                    previous = self.store.get_current_board(epoch)
                    version = self.store.next_board_version(epoch)
                    board_id = f"board-{epoch}-retest-{resolved_id}"
                    board_set = build_board_set_from_gated(
                        all_gated, accumulator.weights, epoch, trust_index=trust_index,
                        board_id=board_id, board_version=version, trigger="late_retest",
                    )
                    board_dict = board_set.to_dict()
                    reconciliation = reconcile_boards(
                        previous.board_payload if previous is not None else {"board_id": "", "boards": []},
                        board_dict,
                    )
                    new_ckpt, board_rec = self.store.commit_checkpoint_and_board(
                        rule_epoch=epoch,
                        expected_revision=ckpt.revision,
                        new_weights=accumulator.weights,
                        step_index=steps,
                        reduction_digest=last_digest,
                        board_payload=board_dict,
                        board_digest=board_set.digest,
                        trigger="late_retest",
                        parent_board_id=previous.board_id if previous is not None else "",
                        board_id=board_id,
                    )
                    board_dict["board_version"] = board_rec.board_version
                    result: dict[str, Any] = {
                        "retest_id": resolved_id,
                        "replayed": False,
                        "rule_epoch": epoch,
                        "applied_item_count": len(items),
                        "applied_keys": [
                            [str(item.get("specimen_id", "")), str(item.get("plan_code", "")), str(item.get("tank_slot", ""))]
                            for item in items if _item_canonical_key(item) is not None
                        ],
                        "checkpoint": new_ckpt.to_dict(),
                        "weights": [round(w, 12) for w in accumulator.weights],
                        "replayed_steps": steps,
                        "board": {
                            "board_id": board_rec.board_id,
                            "board_version": board_rec.board_version,
                            "digest": board_rec.digest,
                            "trigger": "late_retest",
                            "parent_board_id": previous.board_id if previous is not None else "",
                            "created_at": board_rec.created_at,
                        },
                        **board_response_aliases(board_dict),
                        "recommendations": board_dict["recommendations"],
                        "reconciliation": reconciliation.to_dict(),
                        "previous_board_id": previous.board_id if previous is not None else None,
                        "reliability": self._trust_stats(trust_index),
                        "grade_zones": self._zone_stats(board_dict),
                        "board_history": [
                            {
                                "board_id": snap.board_id, "board_version": snap.board_version,
                                "trigger": snap.trigger, "created_at": snap.created_at,
                                "digest": snap.digest,
                            }
                            for snap in self.store.list_board_snapshots(epoch, limit=100, ascending=False)
                        ],
                    }
                    stored_result = dict(result)
                    for board_key in _BOARD_RESPONSE_KEYS:
                        stored_result.pop(board_key, None)
                    stored_result.pop("recommendations", None)
                    stored_result["board_ref"] = dict(result["board"])
                    self.store.update_retest_response(resolved_id, stored_result, board_id=board_rec.board_id)
                    return result
                except OptimisticLockError as exc:
                    last_error = exc
                    continue
            assert last_error is not None
            raise last_error

    def register_drift_baseline(
        self,
        *,
        probe_key: str | None = None,
        probe_id: str = "",
        tank_slot: str = "",
        zero_offset: float | None = None,
        observed: float | None = None,
        reference: float | None = None,
        threshold: float | None = None,
        status: str | None = None,
        detail: str = "",
        rule_epoch: str = "peg-v2.1",
    ) -> dict[str, Any]:
        """Register/update a probe drift baseline and republish the current board.

        The baseline is a durable reliability fact keyed by probe/slot and is
        consulted by every later board projection (including concurrent epoch
        switches), so a drift-invalidated recommendation cannot be resurrected.
        """
        with self._op_lock:
            verdict = evaluate_drift_baseline(
                probe_key=probe_key or "", probe_id=probe_id, tank_slot=tank_slot,
                zero_offset=zero_offset, observed=observed, reference=reference,
                threshold=threshold, explicit_status=status, detail=detail,
            )
            baseline_rec = self.store.upsert_drift_baseline(
                probe_key=verdict.probe_key, tank_slot=verdict.tank_slot, probe_id=verdict.probe_id,
                rule_epoch=rule_epoch, zero_offset=verdict.zero_offset,
                drift_magnitude=verdict.drift_magnitude, threshold=verdict.threshold,
                status=verdict.status, detail=verdict.detail,
            )
            ckpt = self.store.get_checkpoint(rule_epoch)
            if ckpt is None:
                raise KeyError(f"Unknown rule epoch checkpoint: {rule_epoch}")
            all_gated, effective_records, _acc, _steps, _digest = self._replay_active_ledger(rule_epoch)
            baselines, status_map, _ = self._retest_context_maps(rule_epoch, effective_records)
            trust_index = build_trust_index(effective_records, baselines, status_map)
            version = self.store.next_board_version(rule_epoch)
            provisional = build_board_set_from_gated(
                all_gated, ckpt.weights, rule_epoch, trust_index=trust_index,
                board_version=version, trigger="probe_drift_baseline",
            )
            slug = "".join(ch if ch.isalnum() else "-" for ch in verdict.probe_key).strip("-")[:48]
            board_id = f"board-{rule_epoch}-drift-{slug}-{provisional.digest[:12]}"
            board_dict = provisional.to_dict()
            board_dict["board_id"] = board_id
            previous = self.store.get_current_board(rule_epoch)
            reconciliation = reconcile_boards(
                previous.board_payload if previous is not None else {"board_id": "", "boards": []},
                board_dict,
            )
            board_rec = self.store.save_board_snapshot(
                rule_epoch=rule_epoch, board_payload=board_dict, digest=provisional.digest,
                weights=ckpt.weights, trigger="probe_drift_baseline",
                parent_board_id=previous.board_id if previous is not None else "", board_id=board_id,
            )
            board_dict["board_version"] = board_rec.board_version
            return {
                "rule_epoch": rule_epoch,
                "drift_baseline": {
                    "probe_key": baseline_rec.probe_key, "tank_slot": baseline_rec.tank_slot,
                    "probe_id": baseline_rec.probe_id, "zero_offset": baseline_rec.zero_offset,
                    "drift_magnitude": baseline_rec.drift_magnitude, "threshold": baseline_rec.threshold,
                    "status": baseline_rec.status, "detail": baseline_rec.detail,
                    "updated_at": baseline_rec.updated_at,
                },
                "board": {
                    "board_id": board_rec.board_id, "board_version": board_rec.board_version,
                    "digest": board_rec.digest, "trigger": board_rec.trigger,
                    "parent_board_id": previous.board_id if previous is not None else "",
                    "created_at": board_rec.created_at,
                },
                **board_response_aliases(board_dict),
                "recommendations": board_dict["recommendations"],
                "reconciliation": reconciliation.to_dict(),
                "reliability": self._trust_stats(trust_index),
                "grade_zones": self._zone_stats(board_dict),
            }

    def query_boards(
        self,
        rule_epoch: str = "peg-v2.1",
        board_id: str | None = None,
        specimen_id: str | None = None,
        include_history: bool = True,
    ) -> dict[str, Any]:
        """Read the current board, an immutable archived board, or per-specimen history."""
        if board_id:
            record = self.store.get_board_snapshot(board_id)
            if record is None:
                raise KeyError(f"Unknown board snapshot: {board_id}")
            return {
                "board": record.board_payload,
                "snapshot": {
                    "board_id": record.board_id, "rule_epoch": record.rule_epoch,
                    "board_version": record.board_version, "trigger": record.trigger,
                    "batch_id": record.batch_id, "parent_board_id": record.parent_board_id,
                    "digest": record.digest, "created_at": record.created_at,
                },
            }

        current = self.store.get_current_board(rule_epoch)
        history_records = self.store.list_board_snapshots(rule_epoch, limit=200, ascending=False) if include_history else ()
        payload: dict[str, Any] = {
            "rule_epoch": rule_epoch,
            "current": current.board_payload if current is not None else None,
            "history": [
                {
                    "board_id": snap.board_id, "board_version": snap.board_version,
                    "trigger": snap.trigger, "batch_id": snap.batch_id,
                    "parent_board_id": snap.parent_board_id, "digest": snap.digest,
                    "created_at": snap.created_at,
                    "specimen_count": snap.board_payload.get("specimen_count"),
                    "recommended_count": snap.board_payload.get("recommended_count"),
                }
                for snap in history_records
            ],
        }
        if specimen_id:
            payload["specimen_id"] = specimen_id
            payload["specimen_history"] = [
                {
                    "board_id": snap.board_id,
                    "board_version": snap.board_version,
                    "trigger": snap.trigger,
                    "created_at": snap.created_at,
                    "board": next(
                        (board for board in snap.board_payload.get("boards", [])
                         if board.get("specimen_id") == specimen_id),
                        None,
                    ),
                }
                for snap in self.store.list_board_snapshots(rule_epoch, limit=200, ascending=True)
            ]
        return payload

    def reconcile_board_versions(self, old_board_id: str, new_board_id: str | None = None) -> dict[str, Any]:
        old_record = self.store.get_board_snapshot(old_board_id)
        if old_record is None:
            raise KeyError(f"Unknown old board snapshot: {old_board_id}")
        if new_board_id:
            new_record = self.store.get_board_snapshot(new_board_id)
            if new_record is None:
                raise KeyError(f"Unknown new board snapshot: {new_board_id}")
        else:
            new_record = self.store.get_current_board(old_record.rule_epoch)
            if new_record is None:
                raise KeyError(f"No current board for epoch {old_record.rule_epoch}")
        return reconcile_boards(old_record.board_payload, new_record.board_payload).to_dict()

    def _infer_epoch_for_items(self, items: Sequence[dict[str, Any]], hint_epoch: str) -> str:
        snapshot: ArchiveSnapshot = self.store.snapshot()
        candidate_epochs = [record.rule_epoch for record in snapshot.rule_epochs]
        if hint_epoch not in candidate_epochs:
            candidate_epochs.insert(0, hint_epoch)
        wanted_keys = {key for item in items if (key := _item_canonical_key(item)) is not None}
        wanted_pairs = {pair for item in items if (pair := _item_pair(item)) is not None}
        for epoch in candidate_epochs:
            for entry in self.store.list_active_shard_entries(epoch):
                for row in entry.records_payload:
                    if not isinstance(row, dict):
                        continue
                    key = (str(row.get("specimen_id", "") or "").strip(),
                           str(row.get("plan_code", "") or "").strip(),
                           str(row.get("tank_slot", "") or "").strip())
                    pair = (key[0], key[1])
                    if key in wanted_keys or pair in wanted_pairs:
                        return epoch
        return hint_epoch

    def retract_shard(self, shard_id: str, reason: str = "contaminated_bath_retraction") -> dict[str, Any]:
        """Atomically retract a tank shard and replay remaining active shards from epoch baseline."""
        with self._op_lock:
            rule_epoch, remaining = self.store.mark_shard_retracted(shard_id, reason=reason)
            current_ckpt = self.store.get_checkpoint(rule_epoch)
            assert current_ckpt is not None

            all_gated, effective_records, accumulator, replayed_steps, last_digest = self._replay_active_ledger(rule_epoch)
            rolled_ckpt: WeightCheckpoint = self.store.update_checkpoint_optimistic(
                rule_epoch, current_ckpt.revision, accumulator.weights, replayed_steps, last_digest,
            )

            baselines, status_map, _ = self._retest_context_maps(rule_epoch, effective_records)
            trust_index = build_trust_index(effective_records, baselines, status_map)
            previous = self.store.get_current_board(rule_epoch)
            board_id = f"board-{rule_epoch}-retract-{shard_id}"
            board_set = build_board_set_from_gated(
                all_gated, accumulator.weights, rule_epoch, trust_index=trust_index,
                board_id=board_id, trigger="shard_retraction",
            )
            board_dict = board_set.to_dict()
            reconciliation = reconcile_boards(
                previous.board_payload if previous is not None else {"board_id": "", "boards": []},
                board_dict,
            )
            board_rec = self.store.save_board_snapshot(
                rule_epoch=rule_epoch, board_payload=board_dict, digest=board_set.digest,
                weights=accumulator.weights, trigger="shard_retraction",
                parent_board_id=previous.board_id if previous is not None else "", board_id=board_id,
            )
            board_dict["board_version"] = board_rec.board_version
            return {
                "retracted_shard_id": shard_id, "reason": reason, "rule_epoch": rule_epoch,
                "remaining_active_shards": [e.shard_id for e in remaining],
                "replayed_steps": replayed_steps, "checkpoint": rolled_ckpt.to_dict(),
                "board": {
                    "board_id": board_rec.board_id, "board_version": board_rec.board_version,
                    "digest": board_rec.digest, "trigger": "shard_retraction",
                    "parent_board_id": previous.board_id if previous is not None else "",
                    "created_at": board_rec.created_at,
                },
                **board_response_aliases(board_dict),
                "recommendations": board_dict["recommendations"],
                "reconciliation": reconciliation.to_dict(),
                "reliability": self._trust_stats(trust_index),
                "grade_zones": self._zone_stats(board_dict),
            }

    def archive_summary(self) -> dict[str, Any]:
        snap: ArchiveSnapshot = self.store.snapshot()
        current_boards = {}
        for ckpt in snap.checkpoints:
            board = self.store.get_current_board(ckpt.rule_epoch)
            if board is not None:
                current_boards[ckpt.rule_epoch] = {
                    "board_id": board.board_id, "board_version": board.board_version,
                    "trigger": board.trigger, "created_at": board.created_at,
                    "digest": board.digest,
                }
        return {
            "journal_mode": snap.journal_mode, "batch_count": snap.batch_count,
            "active_shards": list(snap.active_shards), "retracted_shards": list(snap.retracted_shards),
            "rule_epochs": [r.to_dict() for r in snap.rule_epochs], "checkpoints": [c.to_dict() for c in snap.checkpoints],
            "board_count": snap.board_count, "current_board_ids": list(snap.current_board_ids),
            "current_boards": current_boards,
            "retest_count": snap.retest_count, "drift_baseline_count": snap.drift_baseline_count,
        }

    # ------------------------------------------------- compatibility aliases
    def submit_retest(self, observations: Sequence[TimberPlanRecord | dict[str, Any]],
                       retest_id: str | None = None, rule_epoch: str | None = None) -> dict[str, Any]:
        """Alias for :meth:`apply_retest`."""
        return self.apply_retest(observations, retest_id=retest_id, rule_epoch=rule_epoch)

    def retest_late_observations(self, observations: Sequence[TimberPlanRecord | dict[str, Any]],
                                 retest_id: str | None = None, rule_epoch: str | None = None) -> dict[str, Any]:
        """Alias for :meth:`apply_retest`."""
        return self.apply_retest(observations, retest_id=retest_id, rule_epoch=rule_epoch)

    def get_boards(self, rule_epoch: str = "peg-v2.1", board_id: str | None = None,
                   specimen_id: str | None = None, include_history: bool = True) -> dict[str, Any]:
        """Alias for :meth:`query_boards`."""
        return self.query_boards(rule_epoch=rule_epoch, board_id=board_id,
                                 specimen_id=specimen_id, include_history=include_history)

    def list_boards(self, rule_epoch: str = "peg-v2.1") -> dict[str, Any]:
        """Alias for the board history view."""
        return self.query_boards(rule_epoch=rule_epoch, include_history=True)

    def apply_drift_baseline(self, **kwargs: Any) -> dict[str, Any]:
        """Alias for :meth:`register_drift_baseline`."""
        return self.register_drift_baseline(**kwargs)

    def reconcile_boards(self, old_board_id: str, new_board_id: str | None = None) -> dict[str, Any]:
        """Alias for :meth:`reconcile_board_versions`."""
        return self.reconcile_board_versions(old_board_id, new_board_id)
