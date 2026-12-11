"""PEG grade family resolution and temperature-window adjudication.

Grade windows live in ``config/peg_grades.json`` under ``grades`` and are keyed
by the PEG molecular-weight family (PEG-400 / PEG-1500 / PEG-4000).  Plan codes
such as ``PEG-400-A``, ``PEG-0400`` or ``PEG-4000-CAP`` are resolved to a grade
either by the numeric token in the code or by the recorded molecular weight.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

from .contracts import GradeZone, GradeZoneVerdict

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
_PEG_CODE_RE = re.compile(r"PEG[_\- ]*0*(\d{2,5})", re.IGNORECASE)
_ANY_DIGITS_RE = re.compile(r"(?<!\d)(\d{3,4})(?!\d)")


def load_grade_zones(config_path: Path | str | None = None) -> dict[str, GradeZone]:
    """Load grade temperature windows from peg_grades.json."""
    path = Path(config_path) if config_path else (_CONFIG_DIR / "peg_grades.json")
    data: dict[str, Any] = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    raw_grades = data.get("grades", {}) if isinstance(data, dict) else {}
    zones: dict[str, GradeZone] = {}
    for grade_key, body in raw_grades.items():
        if not isinstance(body, dict):
            continue
        zones[str(grade_key)] = GradeZone(
            grade_key=str(grade_key),
            molecular_weight=float(body.get("molecular_weight", 0.0) or 0.0),
            min_temp_c=float(body.get("min_temp_c", 15.0)),
            max_temp_c=float(body.get("max_temp_c", 75.0)),
            target_conc_pct=float(body.get("target_conc_pct", 0.0) or 0.0),
            penetration_affinity=float(body.get("penetration_affinity", 1.0) or 1.0),
        )
    if not zones:
        # Defensive fallback mirroring the shipped configuration.
        for key, mw, lo, hi in (
            ("PEG-400", 400.0, 20.0, 50.0),
            ("PEG-1500", 1500.0, 28.0, 58.0),
            ("PEG-4000", 4000.0, 42.0, 65.0),
        ):
            zones[key] = GradeZone(key, mw, lo, hi)
    return zones


def grade_numeric_token(plan_code: str) -> int | None:
    """Extract the PEG molecular-weight numeric token from a plan code."""
    if not plan_code:
        return None
    match = _PEG_CODE_RE.search(str(plan_code))
    if match:
        return int(match.group(1))
    match = _ANY_DIGITS_RE.search(str(plan_code))
    if match:
        return int(match.group(1))
    return None


def _zone_for_numeric(numeric: int, zones: Mapping[str, GradeZone]) -> GradeZone | None:
    direct = zones.get(f"PEG-{numeric}")
    if direct is not None:
        return direct
    best: GradeZone | None = None
    best_diff = float("inf")
    for zone in zones.values():
        if zone.molecular_weight <= 0:
            continue
        diff = abs(zone.molecular_weight - float(numeric))
        tolerance = max(1.0, zone.molecular_weight * 0.02)
        if diff <= tolerance and diff < best_diff:
            best, best_diff = zone, diff
    return best


def resolve_grade_key(
    plan_code: str | None,
    peg_molecular_weight: float | None = None,
    zones: Mapping[str, GradeZone] | None = None,
) -> str | None:
    """Resolve a plan code / molecular weight to a configured PEG grade key."""
    active_zones = zones or load_grade_zones()
    code = str(plan_code or "").strip()

    numeric = grade_numeric_token(code)
    if numeric is not None:
        zone = _zone_for_numeric(numeric, active_zones)
        if zone is not None:
            return zone.grade_key

    if peg_molecular_weight is not None and isinstance(peg_molecular_weight, (int, float)):
        try:
            mw = float(peg_molecular_weight)
        except (TypeError, ValueError):
            mw = float("nan")
        if math.isfinite(mw) and mw > 0:
            best: GradeZone | None = None
            best_diff = float("inf")
            for zone in active_zones.values():
                if zone.molecular_weight <= 0:
                    continue
                diff = abs(zone.molecular_weight - mw)
                tolerance = max(1.0, zone.molecular_weight * 0.02)
                if diff <= tolerance and diff < best_diff:
                    best, best_diff = zone, diff
            if best is not None:
                return best.grade_key

    normalized = code.upper().replace("_", "-").replace(" ", "")
    for grade_key in active_zones:
        if grade_key.upper().replace("_", "-") in normalized:
            return grade_key
    return None


def _finite_temp(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    # Missing sentinels used by the intake contract.
    if abs(parsed) <= 1e-9 or parsed in (-999.0, -9999.0, -1.0):
        return None
    return parsed


def is_within_grade_zone(
    plan_code: str | None,
    bath_temp_c: float | None,
    peg_molecular_weight: float | None = None,
    zones: Mapping[str, GradeZone] | None = None,
) -> bool:
    """Boolean convenience predicate for the grade temperature window."""
    return adjudicate_grade_zone(plan_code, bath_temp_c, peg_molecular_weight, zones).in_range


def adjudicate_grade_zone(
    plan_code: str | None,
    bath_temp_c: float | None,
    peg_molecular_weight: float | None = None,
    zones: Mapping[str, GradeZone] | None = None,
) -> GradeZoneVerdict:
    """Return whether the candidate bath temperature lies inside its grade window."""
    active_zones = zones or load_grade_zones()
    grade_key = resolve_grade_key(plan_code, peg_molecular_weight, active_zones)
    temp = _finite_temp(bath_temp_c)
    if grade_key is None:
        return GradeZoneVerdict(None, temp, True, "grade_zone_unconfigured")
    zone = active_zones[grade_key]
    if temp is None:
        return GradeZoneVerdict(
            grade_key, None, True, "grade_temperature_missing_unverified",
            zone.min_temp_c, zone.max_temp_c,
        )
    if zone.min_temp_c <= temp <= zone.max_temp_c:
        return GradeZoneVerdict(
            grade_key, temp, True, "within_grade_temperature_zone",
            zone.min_temp_c, zone.max_temp_c,
        )
    return GradeZoneVerdict(
        grade_key, temp, False, "grade_temperature_out_of_range",
        zone.min_temp_c, zone.max_temp_c,
    )
