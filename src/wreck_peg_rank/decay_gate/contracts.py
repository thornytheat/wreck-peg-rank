"""Contracts for timber decay gating, drift quarantine, and keel long-tail protection."""

from __future__ import annotations

from dataclasses import dataclass

from wreck_peg_rank.polymer_norm.contracts import NormalizedTimberVector


@dataclass(frozen=True)
class DecayGatePolicy:
    """Physical safety boundaries and long-tail heritage protection thresholds."""

    moisture_min_pct: float = 40.0
    moisture_max_pct: float = 750.0
    basic_density_min_g_cm3: float = 0.06
    basic_density_max_g_cm3: float = 1.15
    bath_temp_min_c: float = 15.0
    bath_temp_max_c: float = 75.0
    bath_conc_min_pct: float = 2.0
    bath_conc_max_pct: float = 70.0
    chloride_max_ppm: float = 1200.0
    keel_thickness_threshold_mm: float = 180.0
    outlier_z_threshold: float = 4.2
    damped_outlier_weight: float = 0.05
    keel_long_tail_floor_weight: float = 0.85
    max_missing_features: int = 3


@dataclass(frozen=True)
class GatedTimberVector:
    """Normalized timber vector paired with its gating decision and sample weight."""

    vector: NormalizedTimberVector
    gate_status: str
    gate_weight: float
    is_protected_keel: bool
    reason: str
    z_norm: float

    @property
    def active_for_reduction(self) -> bool:
        return self.vector.active_mask and self.gate_weight > 0.0

    @property
    def canonical_key(self) -> tuple[str, str, str]:
        return self.vector.canonical_key


@dataclass(frozen=True)
class DecayGateReport:
    """Summary counts from one decay-gate screening pass."""

    total_evaluated: int
    passed_count: int
    damped_outlier_count: int
    quarantined_count: int
    keel_protected_count: int
    masked_skipped_count: int


# Canonical reading-trust statuses. Only the "reliable" family may back a live
# specimen recommendation; drift/pending/invalid readings stay on the board for
# transparency and reconciliation but are never selected.
TRUST_RELIABLE_STATUSES: frozenset[str] = frozenset(
    {
        "reliable", "ok", "verified", "confirmed", "calibrated",
        "retest_confirmed", "retest_corrected", "复测确认", "可靠",
    }
)
TRUST_DRIFTED_STATUSES: frozenset[str] = frozenset(
    {
        "drifted", "drift", "probe_drift", "drift_suspect", "suspect",
        "unreliable", "invalid", "stale", "failed", "quarantined_drift",
        "漂移", "探头漂移", "失准", "不可靠",
    }
)
TRUST_PENDING_STATUSES: frozenset[str] = frozenset(
    {
        "pending_retest", "pending", "awaiting_retest", "unverified",
        "retest_pending", "待复测", "复测中",
    }
)


@dataclass(frozen=True)
class DriftBaseline:
    """Per-probe / per-tank-slot zero-drift baseline maintained across retests."""

    probe_key: str
    tank_slot: str = ""
    probe_id: str = ""
    zero_offset: float = 0.0
    drift_magnitude: float = 0.0
    threshold: float = 3.0
    status: str = "ok"
    detail: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class TrustVerdict:
    """Reliability adjudication for one canonical candidate reading set."""

    canonical_key: tuple[str, str, str]
    status: str
    reliable: bool
    source: str
    reason: str = ""
    probe_key: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "canonical_key": list(self.canonical_key),
            "status": self.status,
            "reliable": self.reliable,
            "source": self.source,
            "reason": self.reason,
            "probe_key": self.probe_key,
        }
