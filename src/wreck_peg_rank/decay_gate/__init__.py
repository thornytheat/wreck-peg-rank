"""Decay severity gating, sensor-drift quarantine, and keel hardwood long-tail protection."""

from .contracts import (
    DecayGatePolicy,
    DecayGateReport,
    DriftBaseline,
    GatedTimberVector,
    TrustVerdict,
)
from .drift import (
    DEFAULT_DRIFT_THRESHOLD_C,
    apply_retest_overlays,
    build_trust_index,
    default_drift_threshold,
    drift_magnitude,
    evaluate_drift_baseline,
    is_reliable_status,
    normalize_trust_status,
    offset_is_drifted,
    probe_key_for_record,
    resolve_record_trust,
)
from .service import (
    apply_decay_gate,
    default_decay_gate_policy,
    evaluate_vector_gate,
)

__all__ = [
    "DecayGatePolicy",
    "DecayGateReport",
    "DriftBaseline",
    "GatedTimberVector",
    "TrustVerdict",
    "DEFAULT_DRIFT_THRESHOLD_C",
    "apply_decay_gate",
    "apply_retest_overlays",
    "build_trust_index",
    "default_decay_gate_policy",
    "default_drift_threshold",
    "drift_magnitude",
    "evaluate_drift_baseline",
    "evaluate_vector_gate",
    "is_reliable_status",
    "normalize_trust_status",
    "offset_is_drifted",
    "probe_key_for_record",
    "resolve_record_trust",
]
