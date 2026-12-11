"""SQLite WAL archive store with idempotent receipts, optimistic locks, and shard rollback."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from wreck_peg_rank.soak_ranker.contracts import RankerConfig

from .contracts import (
    ArchiveSnapshot,
    BatchConflictError,
    BatchReceipt,
    BoardSnapshotRecord,
    DriftBaselineRecord,
    OptimisticLockError,
    RetestRecord,
    RuleEpochRecord,
    ShardLedgerEntry,
    WeightCheckpoint,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rule_epochs (
    rule_epoch TEXT PRIMARY KEY, initial_weights_json TEXT NOT NULL,
    learning_rate REAL NOT NULL, l2_penalty REAL NOT NULL, max_grad_norm REAL NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weight_checkpoints (
    rule_epoch TEXT PRIMARY KEY, revision INTEGER NOT NULL, step_index INTEGER NOT NULL,
    weights_json TEXT NOT NULL, reduction_digest TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY (rule_epoch) REFERENCES rule_epochs(rule_epoch)
);
CREATE TABLE IF NOT EXISTS batch_receipts (
    batch_id TEXT PRIMARY KEY, payload_digest TEXT NOT NULL, rule_epoch TEXT NOT NULL,
    shard_id TEXT NOT NULL, checkpoint_revision INTEGER NOT NULL, response_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shard_ledger (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT, shard_id TEXT UNIQUE NOT NULL, batch_id TEXT NOT NULL,
    rule_epoch TEXT NOT NULL, status TEXT NOT NULL, pre_weights_json TEXT NOT NULL,
    records_json TEXT NOT NULL, retract_reason TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS board_snapshots (
    board_id TEXT PRIMARY KEY, rule_epoch TEXT NOT NULL, board_version INTEGER NOT NULL,
    trigger TEXT NOT NULL DEFAULT '', batch_id TEXT NOT NULL DEFAULT '', parent_board_id TEXT NOT NULL DEFAULT '',
    digest TEXT NOT NULL, boards_json TEXT NOT NULL, weights_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS current_boards (
    rule_epoch TEXT PRIMARY KEY, board_id TEXT NOT NULL, board_version INTEGER NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retest_ledger (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT, retest_id TEXT UNIQUE NOT NULL, payload_digest TEXT NOT NULL,
    rule_epoch TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'applied',
    items_json TEXT NOT NULL, board_id TEXT NOT NULL DEFAULT '', response_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drift_baselines (
    probe_key TEXT PRIMARY KEY, tank_slot TEXT NOT NULL DEFAULT '', probe_id TEXT NOT NULL DEFAULT '',
    rule_epoch TEXT NOT NULL DEFAULT '', zero_offset REAL NOT NULL DEFAULT 0,
    drift_magnitude REAL NOT NULL DEFAULT 0, threshold REAL NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'ok', detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_board_snapshots_epoch ON board_snapshots(rule_epoch, board_version);
CREATE INDEX IF NOT EXISTS idx_retest_ledger_epoch ON retest_ledger(rule_epoch);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_payload_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 digest for batch idempotency checks."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class HullArchiveStore:
    """Thread-safe SQLite WAL conservation archive for PEG ranking state."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._journal_mode = self._configure_pragmas()
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    @property
    def journal_mode(self) -> str:
        return self._journal_mode

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _configure_pragmas(self) -> str:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            row = self._conn.execute("PRAGMA journal_mode = WAL;").fetchone()
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            return str(row[0]).lower() if row else "unknown"

    def register_rule_epoch(self, config: RankerConfig) -> RuleEpochRecord:
        """Persist a rule epoch and initialize its revision-0 weight checkpoint if absent."""
        now, weights_json = _utc_now(), json.dumps(list(config.initial_weights))
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO rule_epochs VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(rule_epoch) DO UPDATE SET initial_weights_json=excluded.initial_weights_json, "
                    "learning_rate=excluded.learning_rate, l2_penalty=excluded.l2_penalty, max_grad_norm=excluded.max_grad_norm",
                    (config.rule_epoch, weights_json, config.learning_rate, config.l2_penalty, config.max_grad_norm, now),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO weight_checkpoints VALUES (?, 0, 0, ?, 'initial', ?)",
                    (config.rule_epoch, weights_json, now),
                )
            row = self._conn.execute("SELECT * FROM rule_epochs WHERE rule_epoch = ?", (config.rule_epoch,)).fetchone()
        return self._row_to_rule(row)

    def get_rule_epoch(self, rule_epoch: str) -> RuleEpochRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM rule_epochs WHERE rule_epoch = ?", (rule_epoch,)).fetchone()
        return self._row_to_rule(row) if row else None

    def get_checkpoint(self, rule_epoch: str) -> WeightCheckpoint | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM weight_checkpoints WHERE rule_epoch = ?", (rule_epoch,)).fetchone()
        return self._row_to_checkpoint(row) if row else None

    def update_checkpoint_optimistic(
        self, rule_epoch: str, expected_revision: int, new_weights: Sequence[float], step_index: int, reduction_digest: str,
    ) -> WeightCheckpoint:
        """Advance a rule epoch checkpoint only if the caller holds the latest revision."""
        now = _utc_now()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE weight_checkpoints SET revision=?, step_index=?, weights_json=?, reduction_digest=?, updated_at=? "
                    "WHERE rule_epoch=? AND revision=?",
                    (expected_revision + 1, step_index, json.dumps([float(w) for w in new_weights]),
                     reduction_digest, now, rule_epoch, expected_revision),
                )
                if cur.rowcount != 1:
                    raise OptimisticLockError(f"Optimistic lock failed for {rule_epoch}: stale revision {expected_revision}")
            row = self._conn.execute("SELECT * FROM weight_checkpoints WHERE rule_epoch = ?", (rule_epoch,)).fetchone()
        return self._row_to_checkpoint(row)

    def lookup_batch_receipt(self, batch_id: str, payload_digest: str) -> BatchReceipt | None:
        """Check idempotency receipt; raise BatchConflictError on mismatched payload digest."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM batch_receipts WHERE batch_id = ?", (batch_id,)).fetchone()
        if not row:
            return None
        if row["payload_digest"] != payload_digest:
            raise BatchConflictError(f"Batch {batch_id} digest mismatch: {row['payload_digest'][:12]} vs {payload_digest[:12]}")
        return BatchReceipt(
            row["batch_id"], row["payload_digest"], row["rule_epoch"], row["shard_id"],
            int(row["checkpoint_revision"]), json.loads(row["response_json"]), True, row["created_at"],
        )

    def commit_batch_transaction(
        self, batch_id: str, payload_digest: str, rule_epoch: str, shard_id: str,
        expected_revision: int, pre_weights: Sequence[float], new_weights: Sequence[float],
        step_index: int, reduction_digest: str, records_payload: list[dict[str, Any]], response_payload: dict[str, Any],
    ) -> tuple[WeightCheckpoint, BatchReceipt]:
        """Atomically persist checkpoint update, idempotency receipt, and shard ledger entry."""
        now, new_rev = _utc_now(), expected_revision + 1
        with self._lock:
            with self._conn:
                existing = self._conn.execute("SELECT payload_digest FROM batch_receipts WHERE batch_id=?", (batch_id,)).fetchone()
                if existing is not None:
                    if existing["payload_digest"] != payload_digest:
                        raise BatchConflictError(f"Batch {batch_id} digest conflict during commit")
                    receipt = self.lookup_batch_receipt(batch_id, payload_digest)
                    ckpt = self.get_checkpoint(rule_epoch)
                    assert receipt is not None and ckpt is not None
                    return ckpt, receipt

                cur = self._conn.execute(
                    "UPDATE weight_checkpoints SET revision=?, step_index=?, weights_json=?, reduction_digest=?, updated_at=? "
                    "WHERE rule_epoch=? AND revision=?",
                    (new_rev, step_index, json.dumps([float(w) for w in new_weights]),
                     reduction_digest, now, rule_epoch, expected_revision),
                )
                if cur.rowcount != 1:
                    raise OptimisticLockError(f"Optimistic lock failed for {rule_epoch}: stale revision {expected_revision}")

                final_response = dict(response_payload, checkpoint_revision=new_rev)
                self._conn.execute(
                    "INSERT INTO batch_receipts VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (batch_id, payload_digest, rule_epoch, shard_id, new_rev, json.dumps(final_response, ensure_ascii=False), now),
                )
                self._conn.execute(
                    "INSERT INTO shard_ledger (shard_id, batch_id, rule_epoch, status, pre_weights_json, records_json, retract_reason, updated_at) "
                    "VALUES (?, ?, ?, 'active', ?, ?, '', ?) "
                    "ON CONFLICT(shard_id) DO UPDATE SET batch_id=excluded.batch_id, status='active', "
                    "pre_weights_json=excluded.pre_weights_json, records_json=excluded.records_json, retract_reason='', updated_at=excluded.updated_at",
                    (shard_id, batch_id, rule_epoch, json.dumps([float(w) for w in pre_weights]),
                     json.dumps(records_payload, ensure_ascii=False), now),
                )
            ckpt_row = self._conn.execute("SELECT * FROM weight_checkpoints WHERE rule_epoch = ?", (rule_epoch,)).fetchone()
        checkpoint = self._row_to_checkpoint(ckpt_row)
        receipt = BatchReceipt(batch_id, payload_digest, rule_epoch, shard_id, checkpoint.revision, final_response, False, now)
        return checkpoint, receipt

    def mark_shard_retracted(self, shard_id: str, reason: str = "contaminated_bath_retraction") -> tuple[str, list[ShardLedgerEntry]]:
        """Atomically mark a shard retracted and return all remaining active shards in order."""
        now = _utc_now()
        with self._lock:
            with self._conn:
                target = self._conn.execute("SELECT rule_epoch FROM shard_ledger WHERE shard_id=?", (shard_id,)).fetchone()
                if target is None:
                    raise KeyError(f"Unknown conservation tank shard: {shard_id}")
                rule_epoch = str(target["rule_epoch"])
                self._conn.execute(
                    "UPDATE shard_ledger SET status='retracted', retract_reason=?, updated_at=? WHERE shard_id=?",
                    (reason, now, shard_id),
                )
                rows = self._conn.execute(
                    "SELECT * FROM shard_ledger WHERE rule_epoch=? AND status='active' ORDER BY seq_id ASC",
                    (rule_epoch,),
                ).fetchall()
        return rule_epoch, [self._row_to_shard(r) for r in rows]

    def list_active_shard_entries(self, rule_epoch: str) -> list[ShardLedgerEntry]:
        """Return active shard ledger entries for one epoch in commit order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM shard_ledger WHERE rule_epoch=? AND status='active' ORDER BY seq_id ASC",
                (rule_epoch,),
            ).fetchall()
        return [self._row_to_shard(r) for r in rows]

    def next_board_version(self, rule_epoch: str) -> int:
        """Peek the next monotonic board version for an epoch."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(board_version), 0) + 1 AS next_version FROM board_snapshots WHERE rule_epoch=?",
                (rule_epoch,),
            ).fetchone()
        return int(row["next_version"])

    # ------------------------------------------------------------------ boards
    def _next_board_version_locked(self, conn: sqlite3.Connection, rule_epoch: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(board_version), 0) + 1 AS next_version FROM board_snapshots WHERE rule_epoch=?",
            (rule_epoch,),
        ).fetchone()
        return int(row["next_version"])

    def save_board_snapshot(
        self,
        *,
        rule_epoch: str,
        board_payload: dict[str, Any],
        digest: str,
        weights: Sequence[float],
        trigger: str = "batch_commit",
        batch_id: str = "",
        parent_board_id: str = "",
        board_id: str | None = None,
    ) -> BoardSnapshotRecord:
        """Persist an immutable board version and move the epoch's current pointer."""
        now = _utc_now()
        with self._lock:
            with self._conn:
                version = self._next_board_version_locked(self._conn, rule_epoch)
                resolved_id = board_id or f"board-{rule_epoch}-v{version}-{digest[:16]}"
                payload = dict(board_payload)
                payload["board_id"] = resolved_id
                payload["board_version"] = version
                payload.setdefault("rule_epoch", rule_epoch)
                self._conn.execute(
                    "INSERT INTO board_snapshots "
                    "(board_id, rule_epoch, board_version, trigger, batch_id, parent_board_id, digest, boards_json, weights_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(board_id) DO UPDATE SET board_version=excluded.board_version, "
                    "trigger=excluded.trigger, batch_id=excluded.batch_id, parent_board_id=excluded.parent_board_id, "
                    "digest=excluded.digest, boards_json=excluded.boards_json, weights_json=excluded.weights_json, created_at=excluded.created_at",
                    (
                        resolved_id, rule_epoch, version, trigger, batch_id, parent_board_id, digest,
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        json.dumps([float(w) for w in weights]), now,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO current_boards(rule_epoch, board_id, board_version, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(rule_epoch) DO UPDATE SET board_id=excluded.board_id, "
                    "board_version=excluded.board_version, updated_at=excluded.updated_at",
                    (rule_epoch, resolved_id, version, now),
                )
                row = self._conn.execute("SELECT * FROM board_snapshots WHERE board_id=?", (resolved_id,)).fetchone()
        return self._row_to_board(row)

    def commit_checkpoint_and_board(
        self,
        *,
        rule_epoch: str,
        expected_revision: int,
        new_weights: Sequence[float],
        step_index: int,
        reduction_digest: str,
        board_payload: dict[str, Any],
        board_digest: str,
        trigger: str,
        batch_id: str = "",
        parent_board_id: str = "",
        board_id: str | None = None,
    ) -> tuple[WeightCheckpoint, BoardSnapshotRecord]:
        """Atomically advance the checkpoint and publish a board version.

        Raises ``OptimisticLockError`` when the checkpoint revision is stale so
        callers can replay the whole projection instead of resurrecting state.
        """
        now = _utc_now()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE weight_checkpoints SET revision=?, step_index=?, weights_json=?, reduction_digest=?, updated_at=? "
                    "WHERE rule_epoch=? AND revision=?",
                    (expected_revision + 1, step_index, json.dumps([float(w) for w in new_weights]),
                     reduction_digest, now, rule_epoch, expected_revision),
                )
                if cur.rowcount != 1:
                    raise OptimisticLockError(
                        f"Optimistic lock failed for {rule_epoch}: stale revision {expected_revision}"
                    )
                version = self._next_board_version_locked(self._conn, rule_epoch)
                resolved_id = board_id or f"board-{rule_epoch}-v{version}-{board_digest[:16]}"
                payload = dict(board_payload)
                payload["board_id"] = resolved_id
                payload["board_version"] = version
                payload.setdefault("rule_epoch", rule_epoch)
                self._conn.execute(
                    "INSERT INTO board_snapshots "
                    "(board_id, rule_epoch, board_version, trigger, batch_id, parent_board_id, digest, boards_json, weights_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        resolved_id, rule_epoch, version, trigger, batch_id, parent_board_id, board_digest,
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        json.dumps([float(w) for w in new_weights]), now,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO current_boards(rule_epoch, board_id, board_version, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(rule_epoch) DO UPDATE SET board_id=excluded.board_id, "
                    "board_version=excluded.board_version, updated_at=excluded.updated_at",
                    (rule_epoch, resolved_id, version, now),
                )
                ckpt_row = self._conn.execute(
                    "SELECT * FROM weight_checkpoints WHERE rule_epoch=?", (rule_epoch,)
                ).fetchone()
                board_row = self._conn.execute(
                    "SELECT * FROM board_snapshots WHERE board_id=?", (resolved_id,)
                ).fetchone()
        return self._row_to_checkpoint(ckpt_row), self._row_to_board(board_row)

    def get_board_snapshot(self, board_id: str) -> BoardSnapshotRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM board_snapshots WHERE board_id=?", (board_id,)).fetchone()
        return self._row_to_board(row) if row else None

    def list_board_snapshots(
        self, rule_epoch: str | None = None, limit: int = 200, ascending: bool = True,
    ) -> tuple[BoardSnapshotRecord, ...]:
        order = "ASC" if ascending else "DESC"
        with self._lock:
            if rule_epoch is not None:
                rows = self._conn.execute(
                    f"SELECT * FROM board_snapshots WHERE rule_epoch=? ORDER BY board_version {order}, created_at {order} LIMIT ?",
                    (rule_epoch, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM board_snapshots ORDER BY board_version {order}, created_at {order} LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return tuple(self._row_to_board(r) for r in rows)

    def get_current_board(self, rule_epoch: str) -> BoardSnapshotRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT b.* FROM current_boards c JOIN board_snapshots b ON b.board_id=c.board_id "
                "WHERE c.rule_epoch=?",
                (rule_epoch,),
            ).fetchone()
        return self._row_to_board(row) if row else None

    # ----------------------------------------------------------------- retests
    def lookup_retest(self, retest_id: str, payload_digest: str) -> RetestRecord | None:
        """Check retest idempotency; raise BatchConflictError on digest mismatch."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM retest_ledger WHERE retest_id=?", (retest_id,)).fetchone()
        if not row:
            return None
        if row["payload_digest"] != payload_digest:
            raise BatchConflictError(
                f"Retest {retest_id} digest mismatch: {row['payload_digest'][:12]} vs {payload_digest[:12]}"
            )
        return self._row_to_retest(row, replayed=True)

    def save_retest(
        self,
        *,
        retest_id: str,
        payload_digest: str,
        rule_epoch: str,
        items_payload: list[dict[str, Any]],
        status: str = "applied",
        board_id: str = "",
        response_payload: dict[str, Any] | None = None,
    ) -> RetestRecord:
        now = _utc_now()
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT payload_digest FROM retest_ledger WHERE retest_id=?", (retest_id,)
                ).fetchone()
                if existing is not None:
                    if existing["payload_digest"] != payload_digest:
                        raise BatchConflictError(f"Retest {retest_id} digest conflict during commit")
                    row = self._conn.execute("SELECT * FROM retest_ledger WHERE retest_id=?", (retest_id,)).fetchone()
                    return self._row_to_retest(row, replayed=True)
                self._conn.execute(
                    "INSERT INTO retest_ledger "
                    "(retest_id, payload_digest, rule_epoch, status, items_json, board_id, response_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        retest_id, payload_digest, rule_epoch, status,
                        json.dumps(items_payload, ensure_ascii=False), board_id,
                        json.dumps(response_payload or {}, ensure_ascii=False), now,
                    ),
                )
                row = self._conn.execute("SELECT * FROM retest_ledger WHERE retest_id=?", (retest_id,)).fetchone()
        return self._row_to_retest(row, replayed=False)

    def update_retest_response(self, retest_id: str, response_payload: dict[str, Any], board_id: str = "") -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE retest_ledger SET response_json=?, board_id=? WHERE retest_id=?",
                    (json.dumps(response_payload, ensure_ascii=False), board_id, retest_id),
                )

    def list_retests(self, rule_epoch: str | None = None) -> tuple[RetestRecord, ...]:
        with self._lock:
            if rule_epoch is not None:
                rows = self._conn.execute(
                    "SELECT * FROM retest_ledger WHERE rule_epoch=? ORDER BY seq_id ASC", (rule_epoch,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM retest_ledger ORDER BY seq_id ASC").fetchall()
        return tuple(self._row_to_retest(r) for r in rows)

    # ------------------------------------------------------------- drift baselines
    def upsert_drift_baseline(
        self,
        *,
        probe_key: str,
        tank_slot: str = "",
        probe_id: str = "",
        rule_epoch: str = "",
        zero_offset: float = 0.0,
        drift_magnitude: float = 0.0,
        threshold: float = 3.0,
        status: str = "ok",
        detail: str = "",
        updated_at: str | None = None,
    ) -> DriftBaselineRecord:
        now = updated_at or _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO drift_baselines "
                    "(probe_key, tank_slot, probe_id, rule_epoch, zero_offset, drift_magnitude, threshold, status, detail, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(probe_key) DO UPDATE SET tank_slot=excluded.tank_slot, probe_id=excluded.probe_id, "
                    "rule_epoch=excluded.rule_epoch, zero_offset=excluded.zero_offset, drift_magnitude=excluded.drift_magnitude, "
                    "threshold=excluded.threshold, status=excluded.status, detail=excluded.detail, updated_at=excluded.updated_at",
                    (probe_key, tank_slot, probe_id, rule_epoch, float(zero_offset), float(drift_magnitude),
                     float(threshold), status, detail, now),
                )
                row = self._conn.execute("SELECT * FROM drift_baselines WHERE probe_key=?", (probe_key,)).fetchone()
        return self._row_to_drift(row)

    def list_drift_baselines(self) -> dict[str, DriftBaselineRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM drift_baselines ORDER BY updated_at ASC").fetchall()
        return {str(r["probe_key"]): self._row_to_drift(r) for r in rows}

    def snapshot(self) -> ArchiveSnapshot:
        """Build a read-only summary snapshot of rules, checkpoints, and shards."""
        with self._lock:
            rules = [self._row_to_rule(r) for r in self._conn.execute("SELECT * FROM rule_epochs ORDER BY rule_epoch ASC").fetchall()]
            ckpts = [self._row_to_checkpoint(r) for r in self._conn.execute("SELECT * FROM weight_checkpoints ORDER BY rule_epoch ASC").fetchall()]
            active = tuple(str(r["shard_id"]) for r in self._conn.execute("SELECT shard_id FROM shard_ledger WHERE status='active' ORDER BY seq_id ASC").fetchall())
            retracted = tuple(str(r["shard_id"]) for r in self._conn.execute("SELECT shard_id FROM shard_ledger WHERE status='retracted' ORDER BY seq_id ASC").fetchall())
            batch_count = int(self._conn.execute("SELECT COUNT(*) FROM batch_receipts").fetchone()[0])
            board_count = int(self._conn.execute("SELECT COUNT(*) FROM board_snapshots").fetchone()[0])
            current_board_ids = tuple(
                str(r["board_id"]) for r in self._conn.execute(
                    "SELECT board_id FROM current_boards ORDER BY rule_epoch ASC"
                ).fetchall()
            )
            retest_count = int(self._conn.execute("SELECT COUNT(*) FROM retest_ledger").fetchone()[0])
            drift_count = int(self._conn.execute("SELECT COUNT(*) FROM drift_baselines").fetchone()[0])
        return ArchiveSnapshot(
            self._journal_mode, tuple(rules), tuple(ckpts), active, retracted, batch_count,
            board_count=board_count, current_board_ids=current_board_ids,
            retest_count=retest_count, drift_baseline_count=drift_count,
        )

    @staticmethod
    def _row_to_rule(row: sqlite3.Row) -> RuleEpochRecord:
        return RuleEpochRecord(
            str(row["rule_epoch"]), tuple(float(v) for v in json.loads(row["initial_weights_json"])),
            float(row["learning_rate"]), float(row["l2_penalty"]), float(row["max_grad_norm"]), str(row["created_at"]),
        )

    @staticmethod
    def _row_to_checkpoint(row: sqlite3.Row) -> WeightCheckpoint:
        return WeightCheckpoint(
            str(row["rule_epoch"]), int(row["revision"]), int(row["step_index"]),
            tuple(float(v) for v in json.loads(row["weights_json"])), str(row["reduction_digest"]), str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_shard(row: sqlite3.Row) -> ShardLedgerEntry:
        return ShardLedgerEntry(
            str(row["shard_id"]), str(row["batch_id"]), str(row["rule_epoch"]), str(row["status"]),
            tuple(float(v) for v in json.loads(row["pre_weights_json"])), json.loads(row["records_json"]),
            str(row["retract_reason"]), str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_board(row: sqlite3.Row) -> BoardSnapshotRecord:
        return BoardSnapshotRecord(
            board_id=str(row["board_id"]),
            rule_epoch=str(row["rule_epoch"]),
            board_version=int(row["board_version"]),
            trigger=str(row["trigger"]),
            batch_id=str(row["batch_id"]),
            parent_board_id=str(row["parent_board_id"]),
            digest=str(row["digest"]),
            board_payload=json.loads(row["boards_json"]),
            weights=tuple(float(v) for v in json.loads(row["weights_json"])),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_retest(row: sqlite3.Row, replayed: bool = False) -> RetestRecord:
        return RetestRecord(
            retest_id=str(row["retest_id"]),
            payload_digest=str(row["payload_digest"]),
            rule_epoch=str(row["rule_epoch"]),
            status=str(row["status"]),
            items_payload=json.loads(row["items_json"]),
            board_id=str(row["board_id"]),
            response_payload=json.loads(row["response_json"] or "{}"),
            created_at=str(row["created_at"]),
            replayed=replayed,
        )

    @staticmethod
    def _row_to_drift(row: sqlite3.Row) -> DriftBaselineRecord:
        return DriftBaselineRecord(
            probe_key=str(row["probe_key"]),
            tank_slot=str(row["tank_slot"]),
            probe_id=str(row["probe_id"]),
            rule_epoch=str(row["rule_epoch"]),
            zero_offset=float(row["zero_offset"]),
            drift_magnitude=float(row["drift_magnitude"]),
            threshold=float(row["threshold"]),
            status=str(row["status"]),
            detail=str(row["detail"]),
            updated_at=str(row["updated_at"]),
        )
