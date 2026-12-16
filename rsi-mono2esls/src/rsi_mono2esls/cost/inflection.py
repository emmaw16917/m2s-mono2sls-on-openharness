"""Q3.1 / Q3.1b Cost Inflection Solver (R*, u*, rho*, N*) + O7 L3 & 2x2 Four-Quadrant Ablation."""
from __future__ import annotations

from typing import Any

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.schemas import CalibrationReport, DiagnosticEvalReport


def fit_linear_cost_curve(rates_rps: list[float], hourly_costs_usd: list[float]) -> tuple[float, float]:
    """Fit hourly cost C(R_rps) = F_hourly + v_per_request * (3600 * R_rps).

    Returns ``(F_hourly_usd, v_per_request_usd)``.
    """
    if len(rates_rps) != len(hourly_costs_usd) or len(rates_rps) < 2:
        raise ValueError("Need >= 2 matching (rate, hourly_cost) points to fit C(R)")
    reqs_per_hour = [3600.0 * r for r in rates_rps]
    n = len(reqs_per_hour)
    mx = sum(reqs_per_hour) / n
    my = sum(hourly_costs_usd) / n
    sxx = sum((x - mx) ** 2 for x in reqs_per_hour)
    if sxx <= 1e-12:
        raise ValueError("Degenerate rate points when fitting C(R)")
    sxy = sum((x - mx) * (y - my) for x, y in zip(reqs_per_hour, hourly_costs_usd))
    v_per_req = max(0.0, sxy / sxx)
    f_hourly = max(0.0, my - v_per_req * mx)
    return f_hourly, v_per_req


def solve_cost_inflection(
    f_m_hourly: float,
    v_m_per_req: float,
    f_n_hourly: float,
    v_n_per_req: float,
    calibration: CalibrationReport,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute R*, u*, rho* (Q3.1) and billing-cycle request counts N* across 3 traffic profiles (Q3.1b).

    Never extrapolates when no inflection exists:
    - F_n >= F_m and v_n >= v_m -> 'never_cheaper'
    - F_n <= F_m and v_n <= v_m -> 'always_cheaper'
    - R* > R_max                -> 'beyond_single_node_rmax' (only occurs in multi-node M-asg region)
    """
    cfg = defaults or load_defaults()
    profiles = cfg["billing_profiles"]

    dv_req = v_n_per_req - v_m_per_req
    df_hr = f_m_hourly - f_n_hourly

    result: dict[str, Any] = {
        "f_m_hourly_usd": round(f_m_hourly, 6),
        "v_m_per_req_usd": round(v_m_per_req, 9),
        "f_n_hourly_usd": round(f_n_hourly, 6),
        "v_n_per_req_usd": round(v_n_per_req, 9),
        "status": "",
        "r_star_rps": None,
        "u_star_pct": None,
        "rho_star": None,
        "billing_cycle_n_star": {},
    }

    if f_n_hourly >= f_m_hourly and v_n_per_req >= v_m_per_req:
        result["status"] = "never_cheaper"
    elif f_n_hourly <= f_m_hourly and v_n_per_req <= v_m_per_req and (f_n_hourly < f_m_hourly or v_n_per_req < v_m_per_req):
        result["status"] = "always_cheaper"
    elif abs(dv_req) <= 1e-15:
        result["status"] = "parallel_equal"
    else:
        # Hourly inflection: F_m + v_m * 3600 * R* = F_n + v_n * 3600 * R*
        r_star = df_hr / (3600.0 * dv_req)
        if r_star < 0:
            result["status"] = "never_cheaper" if f_n_hourly > f_m_hourly else "always_cheaper"
        else:
            rho_star = r_star / calibration.r_max_rps if calibration.r_max_rps > 0 else None
            if r_star > calibration.r_max_rps:
                result["status"] = "beyond_single_node_rmax"
                result["r_star_rps"] = round(r_star, 4)
                result["rho_star"] = round(rho_star, 4) if rho_star is not None else None
                # Do NOT extrapolate u* on single-node U(R) curve past R_max (Q3.1)
                result["u_star_pct"] = None
            else:
                u_star = calibration.slope_u_per_rps * r_star + calibration.intercept_u_pct
                result["status"] = "inflection_within_single_node"
                result["r_star_rps"] = round(r_star, 4)
                result["u_star_pct"] = round(max(0.0, min(100.0, u_star)), 2)
                result["rho_star"] = round(rho_star, 4) if rho_star is not None else None

    # Q3.1b: N* = (F_m * H - F_n * H_bill) / (v_n - v_m) for 3 declared traffic shapes
    n_star_by_profile: dict[str, dict[str, Any]] = {}
    for prof_name, p_cfg in profiles.items():
        h_bill = float(p_cfg["hours_per_month"])
        h_mono = float(p_cfg["monolith_active_hours"])
        num = f_m_hourly * h_mono - f_n_hourly * h_bill
        if num <= 0 and dv_req >= 0:
            n_star_by_profile[prof_name] = {"status": "never_cheaper_in_profile", "n_star_requests_per_month": None}
        elif num >= 0 and dv_req <= 0:
            n_star_by_profile[prof_name] = {"status": "always_cheaper_in_profile", "n_star_requests_per_month": None}
        elif abs(dv_req) <= 1e-15:
            n_star_by_profile[prof_name] = {"status": "equal_variable_cost", "n_star_requests_per_month": None}
        else:
            n_val = num / dv_req
            if n_val < 0:
                n_star_by_profile[prof_name] = {"status": "no_positive_inflection", "n_star_requests_per_month": None}
            else:
                n_star_by_profile[prof_name] = {
                    "status": "inflection_exists",
                    "n_star_requests_per_month": round(n_val, 0),
                }

    result["billing_cycle_n_star"] = n_star_by_profile
    return result


def select_fair_winner_and_ablation(
    tuned_reports: dict[str, DiagnosticEvalReport],
    init_reports: dict[str, DiagnosticEvalReport] | None = None,
    masg_unit_outcome_cost_usd: float | None = None,
    cost_tie_band: float = 0.05,
) -> dict[str, Any]:
    """Compare all completed variants FAIRLY on their post-D-local `tuned` versions (tuned vs tuned).

    Selection rule (§4.4 & implementation plan):
    1. Prefer variants with `c3_passed and all_slo_passed`;
    2. Lowest `target_unit_outcome_cost_usd` (if within `cost_tie_band` 5%, prefer lower `bottleneck_p99_ms`);
    3. Compute O7 L3 counterfactual Top-1 hit (`v0` vs best tested `v*`) and cost/p99 Regret;
    4. Emit 2x2 four-quadrant ablation summary (`v0-init / v0-tuned / vk-init / vk-tuned`).
    """
    if not tuned_reports:
        raise ValueError("No tuned variant reports available for winner selection")

    candidates = list(tuned_reports.values())
    feasible = [r for r in candidates if r.c3_passed and r.all_slo_passed]
    pool = feasible if feasible else [r for r in candidates if r.c3_passed] or candidates

    best = pool[0]
    for cand in pool[1:]:
        rel_diff = abs(cand.target_unit_outcome_cost_usd - best.target_unit_outcome_cost_usd) / max(
            best.target_unit_outcome_cost_usd, 1e-12
        )
        if rel_diff <= cost_tie_band:
            if cand.bottleneck_p99_ms < best.bottleneck_p99_ms:
                best = cand
        elif cand.target_unit_outcome_cost_usd < best.target_unit_outcome_cost_usd:
            best = cand

    v0_tuned = tuned_reports.get("v0")
    top1_hit = (best.variant_id == "v0")
    cost_regret_pct = 0.0
    p99_regret_ms = 0.0
    if v0_tuned is not None and not top1_hit:
        if v0_tuned.c3_passed:
            cost_regret_pct = round(
                100.0
                * (v0_tuned.target_unit_outcome_cost_usd - best.target_unit_outcome_cost_usd)
                / max(best.target_unit_outcome_cost_usd, 1e-12),
                2,
            )
            p99_regret_ms = round(v0_tuned.bottleneck_p99_ms - best.bottleneck_p99_ms, 2)

    ablation_rows: list[dict[str, Any]] = []
    if masg_unit_outcome_cost_usd is not None:
        ablation_rows.append(
            {
                "checkpoint": "M-asg (baseline)",
                "slo_passed": True,
                "unit_outcome_cost_usd": round(masg_unit_outcome_cost_usd, 9),
                "bottleneck_p99_ms": None,
            }
        )
    for vid in sorted(tuned_reports.keys()):
        if init_reports and vid in init_reports:
            ir = init_reports[vid]
            ablation_rows.append(
                {
                    "checkpoint": f"{vid}-init (post-C3 untuned)",
                    "slo_passed": ir.all_slo_passed,
                    "unit_outcome_cost_usd": round(ir.target_unit_outcome_cost_usd, 9),
                    "bottleneck_p99_ms": round(ir.bottleneck_p99_ms, 2),
                }
            )
        tr = tuned_reports[vid]
        ablation_rows.append(
            {
                "checkpoint": f"{vid}-tuned (post-D-local)",
                "slo_passed": tr.all_slo_passed,
                "unit_outcome_cost_usd": round(tr.target_unit_outcome_cost_usd, 9),
                "bottleneck_p99_ms": round(tr.bottleneck_p99_ms, 2),
            }
        )

    return {
        "winner_variant_id": best.variant_id,
        "comparison_basis": "post_d_local_tuned_vs_tuned",
        "o7_l3_counterfactual": {
            "num_variants_compared": len(tuned_reports),
            "b_primary_top1_hit": top1_hit,
            "cost_regret_pct": cost_regret_pct,
            "bottleneck_p99_regret_ms": p99_regret_ms,
        },
        "ablation_2x2_table": ablation_rows,
    }
