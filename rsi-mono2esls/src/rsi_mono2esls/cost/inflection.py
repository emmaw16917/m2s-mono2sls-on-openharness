"""Q3.1 / Q3.1b Cost Inflection Solver (R*, u*, rho*, N*) + O7 L3 & 2x2 Four-Quadrant Ablation."""
from __future__ import annotations

import re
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

    # Q3.1b + V4-OPT-5: N* = (F_m * H_mono - F_n * H_bill) / (v_n - v_m) + monthly breakdown & h_breakeven threshold
    h_breakeven_month = round(730.0 * f_n_hourly / f_m_hourly, 2) if f_m_hourly > 1e-12 else None
    h_breakeven_day = round(h_breakeven_month / (730.0 / 24.0), 2) if h_breakeven_month is not None else None
    result["h_breakeven_hours_per_month"] = h_breakeven_month
    result["h_breakeven_hours_per_day"] = h_breakeven_day

    n_star_by_profile: dict[str, dict[str, Any]] = {}
    for prof_name, p_cfg in profiles.items():
        h_bill = float(p_cfg["hours_per_month"])
        h_mono = float(p_cfg["monolith_active_hours"])
        f_m_month = f_m_hourly * h_mono
        f_n_month = f_n_hourly * h_bill
        num = f_m_month - f_n_month
        meta_fields = {
            "monolith_active_hours": round(h_mono, 2),
            "serverless_billed_hours": round(h_bill, 2),
            "f_m_monthly_usd": round(f_m_month, 4),
            "f_n_monthly_usd": round(f_n_month, 4),
            "f_n_share_of_f_m": round(f_n_month / f_m_month, 4) if f_m_month > 1e-12 else None,
        }
        if num <= 0 and dv_req >= 0:
            n_star_by_profile[prof_name] = {"status": "never_cheaper_in_profile", "n_star_requests_per_month": None, **meta_fields}
        elif num >= 0 and dv_req <= 0:
            n_star_by_profile[prof_name] = {"status": "always_cheaper_in_profile", "n_star_requests_per_month": None, **meta_fields}
        elif abs(dv_req) <= 1e-15:
            n_star_by_profile[prof_name] = {"status": "equal_variable_cost", "n_star_requests_per_month": None, **meta_fields}
        else:
            n_val = num / dv_req
            if n_val < 0:
                n_star_by_profile[prof_name] = {"status": "no_positive_inflection", "n_star_requests_per_month": None, **meta_fields}
            else:
                n_star_by_profile[prof_name] = {
                    "status": "inflection_exists",
                    "n_star_requests_per_month": round(n_val, 0),
                    **meta_fields,
                }

    result["billing_cycle_n_star"] = n_star_by_profile
    return result


_CANONICAL_LOAD_POINT_RE = re.compile(r"\b(BURST(?:_FALLBACK)?|L[0-6](?:_\d+x)?)\b", re.I)


def resolve_diagnostic_point_key(
    points: dict[str, Any],
    diagnostic_point: str | None = None,
) -> str | None:
    """V5-OPT-5: Resolve free-text or canonical diagnostic_point against keys in `points`."""
    if not points:
        return None
    if diagnostic_point:
        if diagnostic_point in points:
            return diagnostic_point
        raw = str(diagnostic_point).strip()
        if raw in points:
            return raw
        key_by_upper = {k.upper(): k for k in points}
        m = _CANONICAL_LOAD_POINT_RE.search(raw)
        if m and m.group(1).upper() in key_by_upper:
            return key_by_upper[m.group(1).upper()]
        # Prefix match against longest point keys first (e.g. "L6_15x (...)" -> "L6_15x")
        raw_upper = raw.upper()
        for k in sorted(points.keys(), key=len, reverse=True):
            if raw_upper.startswith(k.upper()):
                return k
    if "L4" in points:
        return "L4"
    for k in sorted(points.keys()):
        if points.get(k):
            return k
    return sorted(points.keys())[0]


def _weighted_slo_pass_ratio(
    rep: DiagnosticEvalReport,
    category_weights: dict[str, float] | None = None,
    diagnostic_point: str | None = None,
) -> tuple[float, int, int, float]:
    """Compute (weighted_pass_ratio, passed_count, total_evaluated, worst_slo_ratio) at the diagnostic point."""
    pt_key = resolve_diagnostic_point_key(rep.points, diagnostic_point or rep.diagnostic_point)
    rows = rep.points.get(pt_key, []) if pt_key else []
    eval_rows = [r for r in rows if not r.insufficient_samples]
    if not eval_rows:
        return (1.0 if rep.all_slo_passed else 0.0), (1 if rep.all_slo_passed else 0), 1, (
            0.0 if rep.all_slo_passed else 1.0
        )

    passed_cnt = sum(1 for r in eval_rows if r.slo_passed)
    worst_ratio = max((r.slo_ratio if r.slo_ratio is not None else (0.5 if r.slo_passed else 2.0)) for r in eval_rows)

    if category_weights:
        tot_w = sum(float(category_weights.get(r.category_id, 0.0)) for r in eval_rows)
        if tot_w > 1e-12:
            pass_w = sum(float(category_weights.get(r.category_id, 0.0)) for r in eval_rows if r.slo_passed)
            return pass_w / tot_w, passed_cnt, len(eval_rows), worst_ratio

    return passed_cnt / len(eval_rows), passed_cnt, len(eval_rows), worst_ratio


def is_marginal_slo_ratio(worst_ratio: float, low: float = 0.90, high: float = 1.10) -> bool:
    """V5-OPT-4: Flag winner-selection worst_slo_ratio inside [0.90, 1.10] as marginal compliance."""
    return low <= float(worst_ratio) <= high


def select_fair_winner_and_ablation(
    tuned_reports: dict[str, DiagnosticEvalReport],
    init_reports: dict[str, DiagnosticEvalReport] | None = None,
    masg_unit_outcome_cost_usd: float | None = None,
    cost_tie_band: float = 0.05,
    *,
    masg_slo_passed: bool | None = None,
    masg_outcome_denominator: str | None = None,
    category_weights: dict[str, float] | None = None,
    slo_tier_band: float = 0.15,
    pareto_preference: str = "cost_first",
    diagnostic_point: str | None = None,
    d_local_rounds_by_variant: dict[str, int] | None = None,
    retained_rounds_by_variant: dict[str, int] | None = None,
    target_scenario: str | None = None,
    calibration: CalibrationReport | None = None,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare all completed variants FAIRLY on their post-D-local `tuned` versions (tuned vs tuned).

    Selection rule (§4.4 + D-OPT-5 + E-BUG-3):
    0. Hard assertion: all compared rows must share the exact same `outcome_denominator` symbol;
    1. Prefer variants with `c3_passed and all_slo_passed`;
    2. When no variant passes all SLOs, compute traffic-weighted SLO pass ratio (`D-OPT-5`):
       - Detect true Pareto tradeoffs (one variant >= `slo_tier_band` higher weighted SLO pass ratio
         while another is > `cost_tie_band` cheaper) and disclose them explicitly;
       - Within the same SLO tier (or under `cost_first` default), pick lowest `target_unit_outcome_cost_usd`
         (within `cost_tie_band` 5%, prefer lower `bottleneck_p99_ms`);
    3. Compute O7 L3 counterfactual Top-1 hit (`v0` vs best tested `v*`) and cost/p99 Regret;
    4. Emit 2x2 four-quadrant ablation summary (`v0-init / v0-tuned / vk-init / vk-tuned`).
    """
    if not tuned_reports:
        raise ValueError("No tuned variant reports available for winner selection")

    candidates = list(tuned_reports.values())

    # E-BUG-3: Common business-result denominator hard assertion
    denoms = {r.outcome_denominator for r in candidates}
    if init_reports:
        denoms |= {r.outcome_denominator for r in init_reports.values()}
    if masg_outcome_denominator is not None:
        denoms.add(masg_outcome_denominator)
    if len(denoms) > 1:
        raise ValueError(
            f"[E-BUG-3] Ablation rows have mismatched outcome denominators: {sorted(denoms)}. "
            "All variant and M-asg rows must use the same business-result denominator."
        )
    common_denom = next(iter(denoms)) if denoms else "completed_and_settled_order"

    feasible = [r for r in candidates if r.c3_passed and r.all_slo_passed]
    pool = feasible if feasible else [r for r in candidates if r.c3_passed] or candidates

    # V4-OPT-2 (E5-IMP-7): Compute slo_stats for ALL candidates (not just `pool`) so non-all-pass
    # variants in the 2x2 ablation table never misreport `passed_categories="0/0"` / `weighted_slo_pass_ratio=0.0`!
    slo_stats: dict[str, tuple[float, int, int, float]] = {
        r.variant_id: _weighted_slo_pass_ratio(r, category_weights, diagnostic_point) for r in candidates
    }
    init_slo_stats: dict[str, tuple[float, int, int, float]] = {
        vid: _weighted_slo_pass_ratio(ir, category_weights, diagnostic_point)
        for vid, ir in (init_reports or {}).items()
    }

    # Detect Pareto tradeoff among non-all-pass candidates (D-OPT-5 + V12.1 E5-F8 worst_slo_ratio gap)
    pareto_tradeoff = False
    pareto_frontier: list[str] = []
    infeasible_tradeoff_warning: str | None = None
    recommended_review_variant: str | None = None
    if not feasible and len(pool) >= 2:
        best_cost_v = min(pool, key=lambda r: (r.target_unit_outcome_cost_usd, r.bottleneck_p99_ms))
        best_slo_v = max(pool, key=lambda r: (slo_stats[r.variant_id][0], -r.target_unit_outcome_cost_usd))
        best_ratio_v = min(pool, key=lambda r: (slo_stats[r.variant_id][3], r.target_unit_outcome_cost_usd))
        if best_cost_v.variant_id != best_slo_v.variant_id:
            slo_gap = slo_stats[best_slo_v.variant_id][0] - slo_stats[best_cost_v.variant_id][0]
            cost_gap = (
                best_slo_v.target_unit_outcome_cost_usd - best_cost_v.target_unit_outcome_cost_usd
            ) / max(best_cost_v.target_unit_outcome_cost_usd, 1e-12)
            if slo_gap >= slo_tier_band and cost_gap > cost_tie_band:
                pareto_tradeoff = True
                pareto_frontier = [best_cost_v.variant_id, best_slo_v.variant_id]

        # V12.1 (E5-F8): Even when weighted pass ratios are both near 0%, a >=2x worst_slo_ratio gap
        # (e.g., 3.36 vs 59.10) is a material infeasibility tradeoff that must be disclosed instead
        # of silently claiming pareto_tradeoff=False.
        if best_cost_v.variant_id != best_ratio_v.variant_id:
            r_cost = float(slo_stats[best_cost_v.variant_id][3])
            r_best = float(slo_stats[best_ratio_v.variant_id][3])
            cost_gap_r = (
                best_ratio_v.target_unit_outcome_cost_usd - best_cost_v.target_unit_outcome_cost_usd
            ) / max(best_cost_v.target_unit_outcome_cost_usd, 1e-12)
            if r_cost >= 2.0 * max(r_best, 1e-6) and (r_cost - r_best) >= 2.0:
                pareto_tradeoff = True
                if not pareto_frontier:
                    pareto_frontier = [best_cost_v.variant_id, best_ratio_v.variant_id]
                elif best_ratio_v.variant_id not in pareto_frontier:
                    pareto_frontier.append(best_ratio_v.variant_id)
                recommended_review_variant = best_ratio_v.variant_id
                infeasible_tradeoff_warning = (
                    f"[V12.1/E5-F8] 无全绿变体且存在显著尾部权衡：{best_ratio_v.variant_id} "
                    f"(worst_slo_ratio={r_best:.4f}, p99={best_ratio_v.bottleneck_p99_ms:.1f}ms, "
                    f"F_n={best_ratio_v.fixed_hourly_cost_usd}) 显著优于 {best_cost_v.variant_id} "
                    f"(worst_slo_ratio={r_cost:.4f}, p99={best_cost_v.bottleneck_p99_ms:.1f}ms, "
                    f"F_n={best_cost_v.fixed_hourly_cost_usd})，单位成本仅差 {cost_gap_r * 100:.1f}%；"
                    "建议人工复核或使用 pareto_preference='slo_ratio_first'。"
                )

    selection_pool = list(pool)
    if not feasible and len(pool) >= 2:
        if pareto_preference == "slo_first":
            top_w = max(slo_stats[r.variant_id][0] for r in pool)
            selection_pool = [r for r in pool if (top_w - slo_stats[r.variant_id][0]) < slo_tier_band]
        elif pareto_preference == "slo_ratio_first":
            min_r = min(slo_stats[r.variant_id][3] for r in pool)
            selection_pool = [r for r in pool if slo_stats[r.variant_id][3] <= max(min_r * 1.25, min_r + 0.5)]

    # V13.2: Objective-Evaluation Alignment — compute MonthlyCost(W_target) across billing profiles
    # when target_scenario and calibration L4 RPS are supplied so 'bursty' runs do not pick a
    # high-floor container winner solely on steady L4 unit cost.
    cfg = defaults or load_defaults()
    b_profiles = cfg.get("billing_profiles") or {}
    r_l4_rps: float | None = None
    if calibration is not None:
        r_l4_rps = float((calibration.load_points_rps or {}).get("L4") or 0.0) or None
    target_profile_name = (
        "burst_daily" if target_scenario == "bursty" else ("constant_24x7" if target_scenario == "steady" else None)
    )
    monthly_cost_by_variant: dict[str, dict[str, float]] = {}
    if r_l4_rps and r_l4_rps > 0.0:
        for r in candidates:
            f_hr = float(r.fixed_hourly_cost_usd) if r.fixed_hourly_cost_usd is not None else None
            if f_hr is None:
                continue
            # V13.3: Prefer exact measured per_point_cost.L4.included_total_hourly_usd when present
            # instead of multiplying per-outcome unit cost by total RPS (avoids outcome-share skew).
            ca = r.component_attribution if isinstance(r.component_attribution, dict) else {}
            ppc = ca.get("per_point_cost") if isinstance(ca.get("per_point_cost"), dict) else {}
            diag_key = r.diagnostic_point or "L4"
            pt_cost = ppc.get(diag_key) or ppc.get("L4")
            if isinstance(pt_cost, dict) and isinstance(pt_cost.get("included_total_hourly_usd"), (int, float)):
                total_l4_hr = float(pt_cost["included_total_hourly_usd"])
            else:
                total_l4_hr = float(r.target_unit_outcome_cost_usd) * 3600.0 * r_l4_rps
            v_req = max(0.0, (total_l4_hr - f_hr) / (3600.0 * r_l4_rps))
            prof_map: dict[str, float] = {}
            for pname, pcfg in b_profiles.items():
                h_bill = float(pcfg.get("hours_per_month", 730.0))
                h_act = float(pcfg.get("monolith_active_hours", h_bill))
                n_month = 3600.0 * r_l4_rps * h_act
                prof_map[pname] = round(f_hr * h_bill + v_req * n_month, 4)
            monthly_cost_by_variant[r.variant_id] = prof_map

    def _primary_cost(rep: DiagnosticEvalReport) -> float:
        if target_profile_name and rep.variant_id in monthly_cost_by_variant:
            val = monthly_cost_by_variant[rep.variant_id].get(target_profile_name)
            if val is not None:
                return float(val)
        return float(rep.target_unit_outcome_cost_usd)

    best = selection_pool[0]
    for cand in selection_pool[1:]:
        b_cost = _primary_cost(best)
        c_cost = _primary_cost(cand)
        rel_diff = abs(c_cost - b_cost) / max(b_cost, 1e-12)
        if rel_diff <= cost_tie_band:
            if cand.bottleneck_p99_ms < best.bottleneck_p99_ms:
                best = cand
        elif c_cost < b_cost:
            best = cand

    v0_tuned = tuned_reports.get("v0")
    top1_hit = best.variant_id == "v0"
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

    # V4-OPT-2 (E5-IMP-4): Explicit dual-domain regret (feasible-set vs unconstrained cost & cross-variant comparable worst_slo_ratio)
    c3_ok_cands = [r for r in candidates if r.c3_passed] or candidates
    best_cost_unconstrained = min(c3_ok_cands, key=lambda r: (r.target_unit_outcome_cost_usd, r.bottleneck_p99_ms))
    best_ratio_unconstrained = min(c3_ok_cands, key=lambda r: slo_stats[r.variant_id][3])
    ref_v = v0_tuned if (v0_tuned is not None and v0_tuned.c3_passed) else best
    unconstrained_cost_regret_pct = round(
        100.0
        * (ref_v.target_unit_outcome_cost_usd - best_cost_unconstrained.target_unit_outcome_cost_usd)
        / max(best_cost_unconstrained.target_unit_outcome_cost_usd, 1e-12),
        2,
    )
    worst_slo_ratio_regret = round(
        slo_stats[ref_v.variant_id][3] - slo_stats[best_ratio_unconstrained.variant_id][3],
        4,
    )

    rounds_map = d_local_rounds_by_variant or {}
    retained_map = retained_rounds_by_variant or {}
    ablation_rows: list[dict[str, Any]] = []
    if masg_unit_outcome_cost_usd is not None:
        ablation_rows.append(
            {
                "checkpoint": "M-asg (baseline)",
                "slo_passed": masg_slo_passed,  # E-BUG-3: never hardcoded True when unmeasured
                "unit_outcome_cost_usd": round(masg_unit_outcome_cost_usd, 9),
                "outcome_denominator": common_denom,
                "bottleneck_p99_ms": None,
            }
        )
    hygiene_by_variant: dict[str, str | None] = {}
    for vid in sorted(tuned_reports.keys()):
        if init_reports and vid in init_reports:
            ir = init_reports[vid]
            iw_ratio, ip_cnt, it_cnt, i_worst = init_slo_stats.get(vid, (0.0, 0, 0, 0.0))
            ablation_rows.append(
                {
                    "checkpoint": f"{vid}-init (post-C3 untuned)",
                    "slo_passed": ir.all_slo_passed,
                    "weighted_slo_pass_ratio": round(iw_ratio, 4),
                    "passed_categories": f"{ip_cnt}/{it_cnt}",
                    "worst_slo_ratio": round(i_worst, 4),
                    "unit_outcome_cost_usd": round(ir.target_unit_outcome_cost_usd, 9),
                    "outcome_denominator": ir.outcome_denominator,
                    "bottleneck_p99_ms": round(ir.bottleneck_p99_ms, 2),
                    "window_hygiene": ir.window_hygiene,
                }
            )
        tr = tuned_reports[vid]
        w_ratio, p_cnt, t_cnt, w_worst = slo_stats[vid]
        hygiene_by_variant[vid] = tr.window_hygiene
        ret_round = retained_map.get(vid)
        if ret_round is None and isinstance(tr.component_attribution, dict):
            rr = tr.component_attribution.get("retained_round")
            if isinstance(rr, int):
                ret_round = rr
        ablation_rows.append(
            {
                "checkpoint": f"{vid}-tuned (post-D-local)",
                "slo_passed": tr.all_slo_passed,
                "weighted_slo_pass_ratio": round(w_ratio, 4),
                "passed_categories": f"{p_cnt}/{t_cnt}",
                "worst_slo_ratio": round(w_worst, 4),
                "marginal_compliance": is_marginal_slo_ratio(w_worst),
                "d_local_rounds_used": rounds_map.get(vid),
                "retained_round": ret_round,
                "window_hygiene": tr.window_hygiene,
                "unit_outcome_cost_usd": round(tr.target_unit_outcome_cost_usd, 9),
                "outcome_denominator": tr.outcome_denominator,
                "bottleneck_p99_ms": round(tr.bottleneck_p99_ms, 2),
            }
        )

    # V5-OPT-4: Marginal compliance flag for winner
    winner_worst_ratio = round(slo_stats[best.variant_id][3], 4)
    winner_marginal = is_marginal_slo_ratio(winner_worst_ratio)
    marginal_warning = (
        f"胜出变体 {best.variant_id} 的 worst_slo_ratio={winner_worst_ratio} 落在 [0.90, 1.10] 边际区间，"
        "建议在进入 E_FULL 前补跑第 2 个独立窗口确认合规稳定性，禁止在报告中直接表述为稳定全绿。"
        if winner_marginal
        else None
    )

    # V5-OPT-6: Cross-variant window hygiene consistency check
    distinct_hygiene = {h for h in hygiene_by_variant.values() if h is not None}
    has_mixed_none = bool(distinct_hygiene) and any(h is None for h in hygiene_by_variant.values())
    window_hygiene_consistent = (len(distinct_hygiene) <= 1) and (not has_mixed_none)
    window_hygiene_warning = (
        f"跨变体 window_hygiene 不一致（{hygiene_by_variant}），冷启动轴比较可能存在预热卫生偏差，请在 L3 报告中显式披露。"
        if not window_hygiene_consistent
        else None
    )

    # V7-OPT-3: Multi-regime disclosure (prevent single-point fixture skew from hiding lowest-F_n feasible variant)
    multi_regime_summary: dict[str, dict[str, Any]] = {}
    f_n_vals: dict[str, float] = {}
    for vid, tr in sorted(tuned_reports.items()):
        fn_hr = tr.fixed_hourly_cost_usd
        if fn_hr is None and isinstance(tr.component_attribution, dict):
            raw_fn = tr.component_attribution.get("fixed_hourly_cost_usd")
            if isinstance(raw_fn, (int, float)):
                fn_hr = float(raw_fn)
        if fn_hr is not None:
            f_n_vals[vid] = round(float(fn_hr), 6)
        multi_regime_summary[vid] = {
            "fixed_hourly_cost_usd": round(float(fn_hr), 6) if fn_hr is not None else None,
            "target_unit_outcome_cost_usd": round(tr.target_unit_outcome_cost_usd, 9),
            "monthly_fixed_floor_usd": round(float(fn_hr) * 730.0, 2) if fn_hr is not None else None,
            "c3_passed": tr.c3_passed,
            "all_slo_passed": tr.all_slo_passed,
            "weighted_slo_pass_ratio": round(slo_stats[vid][0], 4),
        }
    lowest_fn_variant = min(f_n_vals, key=lambda k: f_n_vals[k]) if f_n_vals else None
    fn_spread_warning: str | None = None
    if len(f_n_vals) >= 2 and lowest_fn_variant is not None:
        lo_fn = f_n_vals[lowest_fn_variant]
        hi_fn = max(f_n_vals.values())
        if lowest_fn_variant != best.variant_id and (hi_fn - lo_fn) >= 0.05:
            fn_spread_warning = (
                f"[V7-OPT-3] 固定费地板显著差异：{lowest_fn_variant} (F_n=${lo_fn:.4f}/h) 低于胜出者 "
                f"{best.variant_id} (F_n=${f_n_vals.get(best.variant_id, hi_fn):.4f}/h)；"
                "单点评估易受热点夹具偏斜影响，建议保留最低 F_n 可行变体至 E_FULL 对照突发/低占空比工况。"
            )

    # V12.1 (E5-F2): Report D-local round budget parity so skipped v0 arms are never conflated with tuned arms
    recorded_rounds = {vid: rounds_map[vid] for vid in sorted(tuned_reports.keys()) if vid in rounds_map}
    budget_parity_equal = len(set(recorded_rounds.values())) <= 1 if len(recorded_rounds) >= 2 else True
    untested_arms = sorted(vid for vid, rnd in recorded_rounds.items() if rnd == 0)

    return {
        "winner_variant_id": best.variant_id,
        "comparison_basis": "post_d_local_tuned_vs_tuned",
        "selection_objective": (
            f"monthly_cost:{target_profile_name}"
            if target_profile_name and monthly_cost_by_variant
            else "l4_unit_outcome_cost"
        ),
        "target_scenario": target_scenario,
        "target_profile": target_profile_name,
        "monthly_cost_by_variant": monthly_cost_by_variant,
        "outcome_denominator": common_denom,
        "pareto_tradeoff": pareto_tradeoff,
        "pareto_frontier_variants": pareto_frontier,
        "pareto_preference_applied": pareto_preference,
        "infeasible_tradeoff_warning": infeasible_tradeoff_warning,
        "recommended_review_variant": recommended_review_variant,
        "winner_worst_slo_ratio": winner_worst_ratio,
        "winner_marginal_compliance": winner_marginal,
        "marginal_compliance_warning": marginal_warning,
        "window_hygiene_consistent": window_hygiene_consistent,
        "window_hygiene_warning": window_hygiene_warning,
        "lowest_f_n_variant": lowest_fn_variant,
        "multi_regime_summary": multi_regime_summary,
        "f_n_spread_warning": fn_spread_warning,
        "o7_l3_counterfactual": {
            "num_variants_compared": len(tuned_reports),
            "feasible_variants": sorted(r.variant_id for r in feasible),
            "b_primary_top1_hit": top1_hit,
            "cost_regret_pct": cost_regret_pct,
            "bottleneck_p99_regret_ms": p99_regret_ms,
            "unconstrained_best_cost_variant": best_cost_unconstrained.variant_id,
            "unconstrained_cost_regret_pct": unconstrained_cost_regret_pct,
            "unconstrained_best_slo_ratio_variant": best_ratio_unconstrained.variant_id,
            "worst_slo_ratio_regret": worst_slo_ratio_regret,
            "d_local_rounds_by_variant": recorded_rounds,
            "budget_parity_equal": budget_parity_equal,
            "untested_arms": untested_arms,
        },
        "ablation_2x2_table": ablation_rows,
    }
