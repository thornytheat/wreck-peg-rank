"""Contracts for SQLite WAL conservation archive persistence and concurrency errors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class BatchConflictError(RuntimeError):
    """Raised when a batch_id is replayed with a different payload digest."""


class OptimisticLockError(RuntimeError):
    """Raised when a checkpoint update supplies a stale revision number."""


@dataclass(frozen=True)
class RuleEpochRecord:
    """Persisted consolidation rule generation definition."""

    rule_epoch: str
    initial_weights: tuple[float, ...]
    learning_rate: float
    l2_penalty: float
    max_grad_norm: float
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_epoch": self.rule_epoch,
            "initial_weights": list(self.initial_weights),
            "learning_rate": self.learning_rate,
            "l2_penalty": self.l2_penalty,
            "max_grad_norm": self.max_grad_norm,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class WeightCheckpoint:
    """Optimistically versioned weight snapshot for one rule epoch."""

    rule_epoch: str
    revision: int
    step_index: int
    weights: tuple[float, ...]
    reduction_digest: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_epoch": self.rule_epoch,
            "revision": self.revision,
            "step_index": self.step_index,
            "weights": [round(w, 12) for w in self.weights],
            "reduction_digest": self.reduction_digest,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class BatchReceipt:
    """Idempotency receipt for an ingested consolidation batch."""

    batch_id: str
    payload_digest: str
    rule_epoch: str
    shard_id: str
    checkpoint_revision: int
    response_payload: dict[str, Any]
    replayed: bool
    created_at: str


@dataclass(frozen=True)
class ShardLedgerEntry:
    """One conservation tank shard entry tracked for potential late retraction."""

    shard_id: str
    batch_id: str
    rule_epoch: str
    status: str
    pre_weights: tuple[float, ...]
    records_payload: list[dict[str, Any]]
    retract_reason: str
    updated_at: str


@dataclass(frozen=True)
class ArchiveSnapshot:
    """Read-only summary of archive state across rule epochs, checkpoints, and shards."""

    journal_mode: str
    rule_epochs: tuple[RuleEpochRecord, ...]
    checkpoints: tuple[WeightCheckpoint, ...]
    active_shards: tuple[str, ...]
    retracted_shards: tuple[str, ...]
    batch_count: int
    board_count: int = 0
    current_board_ids: tuple[str, ...] = ()
    retest_count: int = 0
    drift_baseline_count: int = 0


@dataclass(frozen=True)
class BoardSnapshotRecord:
    """Immutable versioned per-specimen board projection retained for reconciliation."""

    board_id: str
    rule_epoch: str
    board_version: int
    trigger: str
    batch_id: str
    parent_board_id: str
    digest: str
    board_payload: dict[str, Any]
    weights: tuple[float, ...]
    created_at: str


@dataclass(frozen=True)
class RetestRecord:
    """Idempotent late-arriving retest envelope and its applied observations."""

    retest_id: str
    payload_digest: str
    rule_epoch: str
    status: str
    items_payload: list[dict[str, Any]]
    board_id: str
    response_payload: dict[str, Any]
    created_at: str
    replayed: bool = False


@dataclass(frozen=True)
class DriftBaselineRecord:
    """Persisted per-probe / per-slot drift baseline."""

    probe_key: str
    tank_slot: str
    probe_id: str
    rule_epoch: str
    zero_offset: float
    drift_magnitude: float
    threshold: float
    status: str
    detail: str
    updated_at: str
