"""Deterministic narrative scenario: drifted high score vs reliable same-specimen plan.

The scenario mirrors the evaluation story:

* ``HULL-DRIFT-1`` has a probe-drifted PEG-1500 candidate whose inflated reading
  scores above the reliable usable alternative; a late retest later invalidates it.
* ``HULL-ZONE-2`` has a PEG-400 candidate run above the grade temperature window
  that must never be selected even though its raw score is higher.
* ``HULL-FLAG-3`` carries an explicit drift flag at ingestion, so the board protects
  the reliable alternative immediately without waiting for a retest.
"""

from __future__ import annotations

from wreck_peg_rank.timber_intake.contracts import TimberPlanRecord

SCENARIO_SHARD = "board-demo-shard"


def _record(
    specimen_id: str,
    plan_code: str,
    tank_slot: str,
    *,
    bath_temp_c: float,
    peg_molecular_weight: float = 1500.0,
    bath_conc_pct: float = 35.0,
    max_moisture_pct: float = 300.0,
    basic_density_g_cm3: float = 0.34,
    soak_duration_h: float = 180.0,
    chloride_ppm: float = 80.0,
    target_retention: float = 0.8,
    reading_status: str = "reliable",
    probe_id: str = "",
    drift_offset_c: float | None = None,
    drift_detected: bool = False,
) -> TimberPlanRecord:
    return TimberPlanRecord(
        specimen_id=specimen_id,
        plan_code=plan_code,
        tank_slot=tank_slot,
        desalt_hours=72.0,
        max_moisture_pct=max_moisture_pct,
        basic_density_g_cm3=basic_density_g_cm3,
        peg_molecular_weight=peg_molecular_weight,
        bath_temp_c=bath_temp_c,
        bath_conc_pct=bath_conc_pct,
        soak_duration_h=soak_duration_h,
        chloride_ppm=chloride_ppm,
        volume_dm3=18.0,
        thickness_mm=72.0,
        target_retention=target_retention,
        rule_epoch="peg-v2.1",
        shard_id=SCENARIO_SHARD,
        probe_id=probe_id,
        reading_status=reading_status,
        drift_offset_c=drift_offset_c,
        drift_detected=drift_detected,
    )


def build_narrative_records() -> list[TimberPlanRecord]:
    """Build the fixed four/five-candidate narrative evaluation batch."""
    return [
        # Specimen 1: subtle probe drift inflates the high-score candidate.
        _record(
            "HULL-DRIFT-1", "PEG-1500-DRIFT", "TANK-07-S01",
            bath_temp_c=57.5, bath_conc_pct=40.0, max_moisture_pct=360.0,
            soak_duration_h=260.0, chloride_ppm=60.0, probe_id="PROBE-T07",
        ),
        _record(
            "HULL-DRIFT-1", "PEG-1500-RELIABLE", "TANK-07-S02",
            bath_temp_c=44.0, bath_conc_pct=35.0, max_moisture_pct=300.0,
            soak_duration_h=180.0, chloride_ppm=90.0, probe_id="PROBE-T08",
        ),
        # Specimen 2: hotter-than-grade-window PEG-400 candidate must be blocked.
        _record(
            "HULL-ZONE-2", "PEG-400-OVERZONE", "TANK-02-S01",
            bath_temp_c=55.0, peg_molecular_weight=400.0, bath_conc_pct=25.0,
            max_moisture_pct=260.0,
        ),
        _record(
            "HULL-ZONE-2", "PEG-400-OK", "TANK-02-S02",
            bath_temp_c=35.0, peg_molecular_weight=400.0, bath_conc_pct=25.0,
            max_moisture_pct=260.0,
        ),
        # Specimen 3: drift already declared at intake -> immediate protection.
        _record(
            "HULL-FLAG-3", "PEG-1500-FLAGGED", "TANK-09-S01",
            bath_temp_c=56.0, bath_conc_pct=39.0, max_moisture_pct=350.0,
            soak_duration_h=240.0, reading_status="drifted", probe_id="PROBE-T09",
            drift_offset_c=6.5, drift_detected=True,
        ),
        _record(
            "HULL-FLAG-3", "PEG-1500-USABLE", "TANK-09-S02",
            bath_temp_c=43.0, bath_conc_pct=34.0, max_moisture_pct=290.0,
            soak_duration_h=170.0,
        ),
    ]


NARRATIVE_RETEST = [
    {
        "specimen_id": "HULL-DRIFT-1",
        "plan_code": "PEG-1500-DRIFT",
        "tank_slot": "TANK-07-S01",
        "probe_id": "PROBE-T07",
        "verdict": "drifted",
        "reading_status": "drifted",
        "detail": "late retest confirms +13C zero drift on temperature probe",
    }
]
NARRATIVE_RETEST_ID = "retest-narrative-0001"
