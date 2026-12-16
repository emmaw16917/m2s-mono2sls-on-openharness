"""Q3.6 Three-Layer Metrics & Trace Attribution Assembler."""
from __future__ import annotations

from typing import Any

from rsi_mono2esls.schemas import CategoryMetricResult


def build_q36_three_layer_report(
    point_label: str,
    target_rps: float,
    r_max_rps: float,
    category_metrics: list[CategoryMetricResult],
    component_metrics: dict[str, dict[str, Any]],
    trace_spans: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble Q3.6's three-layer view for one load point:
    1. Business-request acceptance view (p50/p95/p99, error_rate, throughput, SLO pass);
    2. Full-load component metrics + serverless rho = R_i / R_max, concurrency, cold_start_ratio;
    3. Trace-derived (category x component) latency share and error share matrix.
    """
    rho = round(target_rps / r_max_rps, 4) if r_max_rps > 0 else 0.0

    # Derive Layer 3 from trace spans: each span = {trace_id, category_id, component, duration_ms, error: bool}
    cat_comp_dur: dict[str, dict[str, float]] = {}
    cat_comp_err: dict[str, dict[str, int]] = {}

    for span in trace_spans:
        cid = str(span.get("category_id") or "unknown")
        comp = str(span.get("component") or "unknown")
        dur = float(span.get("duration_ms", 0.0))
        is_err = bool(span.get("error", False))
        cat_comp_dur.setdefault(cid, {})
        cat_comp_dur[cid][comp] = cat_comp_dur[cid].get(comp, 0.0) + dur
        if is_err:
            cat_comp_err.setdefault(cid, {})
            cat_comp_err[cid][comp] = cat_comp_err[cid].get(comp, 0) + 1

    derived_attribution: dict[str, dict[str, dict[str, float]]] = {}
    for cid, comp_map in cat_comp_dur.items():
        total_dur = sum(comp_map.values()) or 1.0
        err_map = cat_comp_err.get(cid, {})
        total_err = sum(err_map.values())
        derived_attribution[cid] = {}
        for comp, d_sum in sorted(comp_map.items(), key=lambda kv: -kv[1]):
            e_cnt = err_map.get(comp, 0)
            derived_attribution[cid][comp] = {
                "time_share_pct": round(100.0 * d_sum / total_dur, 2),
                "error_share_pct": round(100.0 * e_cnt / total_err, 2) if total_err > 0 else 0.0,
            }

    return {
        "load_point": point_label,
        "target_rps": target_rps,
        "rho_vs_monolith_rmax": rho,
        "layer1_business_requests": [m.model_dump() for m in category_metrics],
        "layer2_components_full_load": component_metrics,
        "layer3_trace_attribution": derived_attribution,
    }
