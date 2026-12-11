"""Probe zero-drift baselines and reading-reliability adjudication.

The drift layer is deliberately pure and order-independent: a reading set is
either backed by reliable measurements or flagged as drift-affected / pending
retest.  The per-specimen board selector uses these verdicts to keep a drifted
high-score plan from crowding out a usable same-specimen plan.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from wreck_peg_rank.timber_intake.contracts import TimberPlanRecord

from .contracts import (
    TRUST_DRIFTED_STATUSES,
    TRUST_PENDING_STATUSES,
    TRUST_RELIABLE_STATUSES,
    DriftBaseline,
    TrustVerdict,
)

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
DEFAULT_DRIFT_THRESHOLD_C = 3.0


def default_drift_threshold(config_path: Path | None = None) -> float:
    """Load the default probe zero-drift threshold (engineering units) from config."""
    path = config_path or (_CONFIG_DIR / "timber_limits.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            value = float(data.get("probe_drift_zero_threshold", DEFAULT_DRIFT_THRESHOLD_C))
            if math.isfinite(value) and value >= 0.0:
                return value
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return DEFAULT_DRIFT_THRESHOLD_C


_CHINESE_STATUS_CANONICAL = {
    "可靠": "reliable",
    "可信": "reliable",
    "已确认": "confirmed",
    "复测确认": "retest_confirmed",
    "复测修正": "retest_corrected",
    "已校准": "calibrated",
    "漂移": "drifted",
    "探头漂移": "drifted",
    "失准": "drifted",
    "不可靠": "drifted",
    "待复测": "pending_retest",
    "复测中": "pending_retest",
}


def normalize_trust_status(status: Any) -> str:
    """Canonicalize a free-form reliability status string."""
    if status is None:
        return "reliable"
    text = str(status).strip()
    if not text:
        return "reliable"
    if text in _CHINESE_STATUS_CANONICAL:
        return _CHINESE_STATUS_CANONICAL[text]
    lowered = text.lower()
    if lowered in TRUST_RELIABLE_STATUSES:
        return lowered
    if lowered in TRUST_DRIFTED_STATUSES:
        return "drifted"
    if lowered in TRUST_PENDING_STATUSES:
        return "pending_retest"
    # Substring heuristics for payloads such as "probe_drift_confirmed".
    if "drift" in lowered or "unreliable" in lowered or "invalid" in lowered or "stale" in lowered or "漂移" in text:
        return "drifted"
    if "pending" in lowered or "retest" in lowered or "复测" in text:
        return "pending_retest"
    if "reliable" in lowered or "confirmed" in lowered or "calibrat" in lowered or "可靠" in text:
        return "reliable"
    return lowered


def is_reliable_status(status: Any) -> bool:
    canonical = normalize_trust_status(status)
    return canonical == "reliable" or canonical in TRUST_RELIABLE_STATUSES


def drift_magnitude(observed: float | None, reference: float | None) -> float:
    """Absolute discrepancy between an observed probe value and a reference."""
    if observed is None or reference is None:
        return 0.0
    try:
        obs, ref = float(observed), float(reference)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(obs) or not math.isfinite(ref):
        return 0.0
    return abs(obs - ref)


def offset_is_drifted(offset: float | None, threshold: float | None = None) -> bool:
    """Return True when a finite zero offset exceeds the drift threshold."""
    if offset is None:
        return False
    try:
        value = float(offset)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(value):
        return False
    limit = default_drift_threshold() if threshold is None else float(threshold)
    if not math.isfinite(limit) or limit < 0.0:
        limit = DEFAULT_DRIFT_THRESHOLD_C
    return abs(value) > limit


def evaluate_drift_baseline(
    *,
    probe_key: str,
    tank_slot: str = "",
    probe_id: str = "",
    zero_offset: float | None = None,
    observed: float | None = None,
    reference: float | None = None,
    threshold: float | None = None,
    explicit_status: str | None = None,
    detail: str = "",
    updated_at: str = "",
) -> DriftBaseline:
    """Adjudicate one probe baseline from an offset or observed/reference pair."""
    limit = default_drift_threshold() if threshold is None else float(threshold)
    if not math.isfinite(limit) or limit < 0.0:
        limit = DEFAULT_DRIFT_THRESHOLD_C

    magnitude = drift_magnitude(observed, reference)
    if magnitude == 0.0 and zero_offset is not None:
        try:
            magnitude = abs(float(zero_offset))
        except (TypeError, ValueError):
            magnitude = 0.0
    offset_value = float(zero_offset) if zero_offset is not None else (
        (float(observed) - float(reference)) if observed is not None and reference is not None else 0.0
    )
    if not math.isfinite(offset_value):
        offset_value = 0.0

    status = normalize_trust_status(explicit_status) if explicit_status else ""
    if status in {"drifted", "pending_retest"}:
        resolved = "drifted"
    elif status == "reliable":
        resolved = "calibrated"
    else:
        resolved = "drifted" if magnitude > limit else "ok"

    key = str(probe_key or probe_id or tank_slot or "probe-default").strip()
    return DriftBaseline(
        probe_key=key,
        tank_slot=str(tank_slot or "").strip(),
        probe_id=str(probe_id or "").strip(),
        zero_offset=offset_value,
        drift_magnitude=magnitude,
        threshold=limit,
        status=resolved,
        detail=detail,
        updated_at=updated_at,
    )


def probe_key_for_record(record: TimberPlanRecord) -> str:
    """Stable probe identity: explicit probe id first, then tank slot."""
    probe_id = str(getattr(record, "probe_id", "") or "").strip()
    if probe_id:
        return f"probe:{probe_id}"
    slot = str(record.tank_slot or "").strip()
    return f"slot:{slot}" if slot else "probe-default"


def _record_declared_trust(record: TimberPlanRecord) -> tuple[str, str]:
    """Read an explicit reliability declaration carried by the record itself."""
    raw_status = getattr(record, "reading_status", "reliable") or "reliable"
    metadata = getattr(record, "metadata", None) or {}
    if isinstance(metadata, dict):
        raw_status = metadata.get("reading_status") or metadata.get("trust_status") or raw_status
        if not getattr(record, "drift_detected", False) and metadata.get("drift_detected"):
            return "drifted", "record_flag"
    status = normalize_trust_status(raw_status)
    if not is_reliable_status(status):
        return status, "record_flag"
    if bool(getattr(record, "drift_detected", False)):
        return "drifted", "record_flag"
    offset = getattr(record, "drift_offset_c", None)
    if offset is not None and offset_is_drifted(offset):
        return "drifted", "record_offset"
    return "reliable", "default"


def resolve_record_trust(
    record: TimberPlanRecord,
    baselines: Mapping[str, DriftBaseline] | None = None,
    retest_status: str | None = None,
) -> TrustVerdict:
    """Resolve the final reliability verdict for one candidate record.

    Precedence (highest first): an applied late-retest verdict, an explicit
    record declaration, a persisted probe drift baseline, then the default
    trusted reading.
    """
    key = record.canonical_key()
    probe_key = probe_key_for_record(record)

    if retest_status is not None and str(retest_status).strip():
        status = normalize_trust_status(retest_status)
        reliable = is_reliable_status(status)
        return TrustVerdict(key, status, reliable, "late_retest",
                            "late_retest_verdict", probe_key)

    status, source = _record_declared_trust(record)
    if status != "reliable":
        return TrustVerdict(key, status, False, source, "record_declares_unreliable_reading", probe_key)

    baseline = None
    if baselines:
        baseline = baselines.get(probe_key)
        if baseline is None:
            slot_key = f"slot:{record.tank_slot.strip()}" if record.tank_slot else ""
            if slot_key:
                baseline = baselines.get(slot_key)
        if baseline is None and record.probe_id:
            baseline = baselines.get(f"probe:{record.probe_id.strip()}")
    if baseline is not None and baseline.status == "drifted":
        return TrustVerdict(
            key, "drifted", False, "drift_baseline",
            f"probe_baseline_drift={baseline.drift_magnitude:.6g}>threshold={baseline.threshold:.6g}",
            baseline.probe_key,
        )

    return TrustVerdict(key, "reliable", True, source if source != "default" else "default",
                        "readings_within_reliability_policy", probe_key)


def build_trust_index(
    records: Sequence[TimberPlanRecord],
    baselines: Mapping[str, DriftBaseline] | None = None,
    retest_status_by_key: Mapping[tuple[str, str, str], str] | None = None,
) -> dict[tuple[str, str, str], TrustVerdict]:
    """Resolve trust verdicts for every canonical record key (order-independent)."""
    index: dict[tuple[str, str, str], TrustVerdict] = {}
    for record in records:
        if record.is_padding or not record.specimen_id or not record.plan_code or not record.tank_slot:
            continue
        key = record.canonical_key()
        if key in index:
            # Duplicate canonical keys are de-duplicated at intake; keep the
            # first adjudication stable rather than letting input order win.
            continue
        retest_status = retest_status_by_key.get(key) if retest_status_by_key else None
        index[key] = resolve_record_trust(record, baselines, retest_status)
    return index


def apply_retest_overlays(
    records: Sequence[TimberPlanRecord],
    overlays: Mapping[tuple[str, str, str], Mapping[str, Any]],
) -> list[TimberPlanRecord]:
    """Return records with late-retest measurement corrections applied.

    Records are frozen dataclasses; ``dataclasses.replace`` keeps the original
    batch payload untouched so old boards and receipts remain reconcilable.
    """
    from dataclasses import replace

    updated: list[TimberPlanRecord] = []
    for record in records:
        overlay = overlays.get(record.canonical_key())
        if not overlay:
            updated.append(record)
            continue
        changes: dict[str, Any] = {}
        for field_name in (
            "desalt_hours", "max_moisture_pct", "basic_density_g_cm3", "peg_molecular_weight",
            "bath_temp_c", "bath_conc_pct", "soak_duration_h", "chloride_ppm",
            "volume_dm3", "thickness_mm", "target_retention",
        ):
            if field_name in overlay and overlay[field_name] is not None:
                raw = overlay[field_name]
                if field_name in {"is_keel_hardwood"}:
                    changes[field_name] = bool(raw)
                else:
                    try:
                        changes[field_name] = float(raw)
                    except (TypeError, ValueError):
                        continue
        if "reading_status" in overlay and overlay["reading_status"]:
            changes["reading_status"] = normalize_trust_status(overlay["reading_status"])
        if "retest_id" in overlay and overlay["retest_id"]:
            changes["retest_id"] = str(overlay["retest_id"])
        if "probe_id" in overlay and overlay["probe_id"]:
            changes["probe_id"] = str(overlay["probe_id"])
        metadata = dict(record.metadata)
        metadata.setdefault("retest_applied", True)
        metadata["retest_id"] = str(overlay.get("retest_id") or record.retest_id or "")
        changes["metadata"] = metadata
        updated.append(replace(record, **changes))
    return updated
