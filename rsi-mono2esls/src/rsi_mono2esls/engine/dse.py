"""V13.2 Factorized Design-Space Exploration (DSE): Stage B component cards -> Stage D gated joint recomposition.

Upgrades over V13:
1. Joint exact small enumeration over all 5 axes (entry, compute, network, data_layer, async)
   instead of greedy per-axis `ranked[0]` selection — enforces `requires`, `requires_any`, and
   `conflicts_with` jointly so synergistic pairs (e.g. Fargate + sidecar) are never split apart.
2. Objective-Evaluation Alignment: scores every option & vector on
   `ΔF_n + Δv_n * (3600 * R_diag)` (matching MonthlyCost(W_target)) instead of floor-only `ΔF_n`.
3. Shared-component delta deduplication via `shared_delta_group` so two cards both dropping the
   same resource (e.g. RDS Proxy) never double-count the savings.
4. Full `v0-tuned.json` telemetry extraction (`bottleneck_category`, `cold_start_rate`,
   `p99_warm_ms`, `measured_v_n_per_req_usd`, `cost_shares_by_component`).
5. Complete `_apply_vector_to_plan` propagation (entry, network, compute, async, data_layer,
   drop_rds_proxy, task_memory_mib) before re-running Stage B deterministic hard gates.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from itertools import product
from typing import Any

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.engine.b4_validator import validate_b4_global_consistency
from rsi_mono2esls.engine.hard_gate import verify_seed_citations
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    DArchCandidateSpec,
    DecompositionPlan,
    DesignAxis,
    DesignSpaceOption,
    DesignSpaceTable,
    DiagnosticEvalReport,
    MigrationPlan,
    MonolithProfile,
    WorkloadProfile,
)

ALL_AXES: tuple[DesignAxis, ...] = ("entry", "compute", "network", "data_layer", "async")
ASV2_ACU_HOURLY_USD = 0.12
ASV2_IO_OPT_ACU_HOURLY_USD = 0.156
FIXED_DB_M6G_LARGE_HOURLY_USD = 0.171
MAX_ENUMERATED_VECTORS = 4096


@dataclass
class DseTelemetry:
    """Measured signals extracted from v0-tuned / diagnostic point for refreshing option deltas."""

    measured_f_n_hourly_usd: float | None = None
    measured_v_n_per_req_usd: float | None = None
    measured_aurora_acu_mean: float | None = None
    measured_ecs_mem_peak_pct: float | None = None
    measured_ecs_cpu_peak_pct: float | None = None
    bottleneck_category: str = ""
    bottleneck_cold_start_rate: float | None = None
    bottleneck_p99_warm_ms: float | None = None
    cost_shares_by_component: dict[str, float] = field(default_factory=dict)
    has_online_long_route: bool = False
    requires_fixed_egress_ip: bool = False
    lambda_uses_sqs_vpce: bool = False
    data_layer_is_asv2: bool = False


@dataclass
class DseRecomposeResult:
    composed_candidates: list[DArchCandidateSpec] = field(default_factory=list)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "composed_variants": [c.variant_id for c in self.composed_candidates],
            "telemetry": self.telemetry,
            "audit_log": self.audit_log,
        }


def extract_dse_telemetry(
    v0_report: DiagnosticEvalReport,
    monolith: MonolithProfile,
    plan: MigrationPlan,
    cal: CalibrationReport | None = None,
    *,
    requires_fixed_egress_ip: bool = False,
) -> DseTelemetry:
    ca = v0_report.component_attribution if isinstance(v0_report.component_attribution, dict) else {}

    # 1. Aurora Serverless v2 measured ACU mean at diagnostic point (e.g. L4)
    acu_mean: float | None = None
    cw = ca.get("cw_series") if isinstance(ca.get("cw_series"), dict) else {}
    rds_cw = cw.get("rds") if isinstance(cw.get("rds"), dict) else {}
    acu_list = rds_cw.get("acu_avg") if isinstance(rds_cw.get("acu_avg"), list) else []
    if not acu_list and isinstance(ca.get("aurora_acu_mean"), (int, float)):
        acu_mean = float(ca["aurora_acu_mean"])
    elif acu_list:
        vals = [float(x) for x in acu_list if isinstance(x, (int, float))]
        if vals:
            acu_mean = sum(vals) / len(vals)

    # 2. ECS peak memory / CPU utilization
    mem_peak: float | None = None
    cpu_peak: float | None = None
    ecs_cw = cw.get("ecs") if isinstance(cw.get("ecs"), dict) else {}
    for svc_meta in ecs_cw.values():
        if not isinstance(svc_meta, dict):
            continue
        for v in svc_meta.get("mem_pct") or []:
            if isinstance(v, (int, float)):
                mem_peak = float(v) if mem_peak is None else max(mem_peak, float(v))
        for v in svc_meta.get("cpu_pct") or []:
            if isinstance(v, (int, float)):
                cpu_peak = float(v) if cpu_peak is None else max(cpu_peak, float(v))
    if mem_peak is None and isinstance(ca.get("ecs_mem_peak_pct"), (int, float)):
        mem_peak = float(ca["ecs_mem_peak_pct"])
    if cpu_peak is None and isinstance(ca.get("ecs_cpu_peak_pct"), (int, float)):
        cpu_peak = float(ca["ecs_cpu_peak_pct"])

    # 3. Bottleneck category cold/warm metrics from v0-tuned.json
    bn_cat = str(v0_report.bottleneck_category or "")
    bn_cold_rate: float | None = None
    bn_warm_p99: float | None = None
    diag_pt = v0_report.diagnostic_point or "L4"
    rows = (v0_report.points or {}).get(diag_pt) or []
    for row in rows:
        if row.category_id == bn_cat:
            bn_cold_rate = row.cold_start_rate
            bn_warm_p99 = row.p99_warm_ms
            break

    # 4. Measured variable cost slope v_n — V13.3: prefer exact per_point_cost[diag_pt].included_total_hourly_usd
    # instead of multiplying per-outcome unit cost by total RPS (which inflates by 1 / outcome_share).
    measured_v_n: float | None = None
    ppc = ca.get("per_point_cost") if isinstance(ca.get("per_point_cost"), dict) else {}
    pt_cost = ppc.get(diag_pt) or ppc.get("L4")
    measured_l4_total_hr: float | None = (
        float(pt_cost["included_total_hourly_usd"])
        if isinstance(pt_cost, dict) and isinstance(pt_cost.get("included_total_hourly_usd"), (int, float))
        else None
    )
    if isinstance(ca.get("measured_v_n_per_req_usd"), (int, float)):
        measured_v_n = float(ca["measured_v_n_per_req_usd"])
    elif cal is not None and v0_report.fixed_hourly_cost_usd is not None:
        r_l4 = float((cal.load_points_rps or {}).get("L4") or 0.0)
        if r_l4 > 0.0:
            total_hr = (
                measured_l4_total_hr
                if measured_l4_total_hr is not None
                else float(v0_report.target_unit_outcome_cost_usd) * 3600.0 * r_l4
            )
            measured_v_n = max(0.0, (total_hr - float(v0_report.fixed_hourly_cost_usd)) / (3600.0 * r_l4))

    cost_shares: dict[str, float] = {}
    raw_shares = ca.get("cost_shares") or ca.get("cost_shares_by_component")
    if isinstance(raw_shares, dict):
        cost_shares = {str(k): round(float(v), 4) for k, v in raw_shares.items() if isinstance(v, (int, float))}
    elif isinstance(pt_cost, dict) and isinstance(pt_cost.get("component_hourly_usd"), dict) and measured_l4_total_hr and measured_l4_total_hr > 0:
        for k, v in pt_cost["component_hourly_usd"].items():
            if isinstance(v, (int, float)):
                cost_shares[str(k)] = round(float(v) / measured_l4_total_hr, 4)

    has_online_long = any(
        ep.protocol == "http" and not ep.out_of_band_ops and ep.estimated_max_duration_s > 30.0
        for ep in monolith.endpoints
    )
    data_layer_is_asv2 = bool(
        acu_mean is not None or ca.get("data_layer_mode") == "aurora_serverless_v2"
    )
    has_lambda_consumer = any(opt.compute == "lambda_event" for opt in plan.selected_units.values())

    return DseTelemetry(
        measured_f_n_hourly_usd=v0_report.fixed_hourly_cost_usd,
        measured_v_n_per_req_usd=round(measured_v_n, 9) if measured_v_n is not None else None,
        measured_aurora_acu_mean=round(acu_mean, 3) if acu_mean is not None else None,
        measured_ecs_mem_peak_pct=round(mem_peak, 2) if mem_peak is not None else None,
        measured_ecs_cpu_peak_pct=round(cpu_peak, 2) if cpu_peak is not None else None,
        bottleneck_category=bn_cat,
        bottleneck_cold_start_rate=round(bn_cold_rate, 4) if bn_cold_rate is not None else None,
        bottleneck_p99_warm_ms=round(bn_warm_p99, 2) if bn_warm_p99 is not None else None,
        cost_shares_by_component=cost_shares,
        has_online_long_route=has_online_long,
        requires_fixed_egress_ip=requires_fixed_egress_ip,
        lambda_uses_sqs_vpce=has_lambda_consumer,
        data_layer_is_asv2=data_layer_is_asv2,
    )


def _regime_diag_rps(regime: str, cal: CalibrationReport | None) -> float:
    """Return representative average RPS for aligning option scoring to MonthlyCost(W_target)."""
    if cal is None:
        return 0.0
    r_l4 = float((cal.load_points_rps or {}).get("L4") or 0.0)
    if r_l4 <= 0.0:
        return 0.0
    profiles = (load_defaults().get("billing_profiles") or {})
    if regime == "idle_bursty":
        p_cfg = profiles.get("burst_daily") or {"hours_per_month": 730.0, "monolith_active_hours": 90.0}
        duty = float(p_cfg.get("monolith_active_hours", 90.0)) / max(float(p_cfg.get("hours_per_month", 730.0)), 1.0)
        return r_l4 * duty
    return r_l4


def _score_option_for_regime(
    opt: DesignSpaceOption,
    regime: str,
    tel: DseTelemetry,
    *,
    diag_rps: float = 0.0,
) -> float:
    """Return effective hourly total-cost delta (ΔF_n + Δv_n * 3600 * R_diag; NEGATIVE = cheaper)."""
    if opt.applicable_regime not in ("all", regime):
        base_score = float(opt.expected_f_n_delta_hourly_usd) + 0.50
    else:
        base_score = float(opt.expected_f_n_delta_hourly_usd)

    # V13.2: Include variable-cost slope delta scaled to the target regime's RPS!
    if diag_rps > 0.0:
        base_score += float(opt.expected_v_n_delta_per_req_usd) * (3600.0 * diag_rps)

    ov = opt.overrides or {}

    # Telemetry-driven override #1: Measured Aurora Sv2 ACU vs fixed RDS db.m6g.large at steady L4+
    if opt.axis == "data_layer" and regime == "steady_high" and tel.measured_aurora_acu_mean is not None:
        acu_rate = ASV2_IO_OPT_ACU_HOURLY_USD if ov.get("aurora_io_mode") == "io_optimized" else ASV2_ACU_HOURLY_USD
        asv2_steady_hr = tel.measured_aurora_acu_mean * acu_rate
        if ov.get("db_mode") == "aurora_serverless_v2":
            return asv2_steady_hr - FIXED_DB_M6G_LARGE_HOURLY_USD
        if ov.get("db_mode") == "rds_postgresql":
            fixed_hr = float(ov.get("hourly_usd", FIXED_DB_M6G_LARGE_HOURLY_USD))
            return fixed_hr - asv2_steady_hr if tel.data_layer_is_asv2 else 0.0

    # Telemetry-driven override #2: Low measured ECS memory activates right-sizing (SEED-TUNE-21)
    if opt.axis == "compute" and ov.get("task_memory_mib"):
        if tel.measured_ecs_mem_peak_pct is not None and tel.measured_ecs_mem_peak_pct >= 55.0:
            return 9.99

    # Telemetry-driven override #3: Fixed egress IP compliance blocks no-NAT
    if opt.axis == "network" and ov.get("nat_gateway_enabled") is False and tel.requires_fixed_egress_ip:
        return 9.99

    # Telemetry-driven override #4: Online >30s HTTP route blocks APIGW HTTP API (29s hard cap)
    if opt.axis == "entry" and ov.get("entry_kind") == "apigw_http_front" and tel.has_online_long_route:
        return 9.99

    return base_score


def _option_is_hard_blocked(opt: DesignSpaceOption, tel: DseTelemetry, valid_seeds: set[str]) -> bool:
    if (not opt.seed_ids) or any(s not in valid_seeds for s in opt.seed_ids):
        return True
    ov = opt.overrides or {}
    if opt.axis == "compute" and ov.get("task_memory_mib") and tel.measured_ecs_mem_peak_pct is not None:
        if tel.measured_ecs_mem_peak_pct >= 55.0:
            return True
    if opt.axis == "network" and ov.get("nat_gateway_enabled") is False and tel.requires_fixed_egress_ip:
        return True
    if opt.axis == "entry" and ov.get("entry_kind") == "apigw_http_front" and tel.has_online_long_route:
        return True
    return False


def _apply_vector_to_plan(base_plan: MigrationPlan, chosen: dict[DesignAxis, DesignSpaceOption]) -> MigrationPlan:
    """Apply selected axis overrides to a deep copy of `base_plan` so Stage B gates can validate it."""
    plan = deepcopy(base_plan)

    entry_opt = chosen.get("entry")
    if entry_opt:
        ov = entry_opt.overrides or {}
        if "entry_kind" in ov:
            plan.entry.entry_kind = ov["entry_kind"]
        if "auth_carrier" in ov:
            plan.entry.auth_carrier = ov["auth_carrier"]
        if entry_opt.seed_ids:
            plan.entry.seed_ids = list(dict.fromkeys(list(plan.entry.seed_ids) + list(entry_opt.seed_ids)))

    net_opt = chosen.get("network")
    if net_opt:
        ov = net_opt.overrides or {}
        if "nat_gateway_enabled" in ov:
            plan.entry.nat_gateway_enabled = bool(ov["nat_gateway_enabled"])
        if "vpc_private_subnets" in ov:
            plan.entry.vpc_private_subnets = bool(ov["vpc_private_subnets"])

    comp_opt = chosen.get("compute")
    if comp_opt:
        ov = comp_opt.overrides or {}
        target_compute = str(ov.get("compute") or "").strip()
        target_group = str(ov.get("service_group") or "").strip()
        target_unit = str(ov.get("target_unit") or "").strip()
        if target_compute in ("ecs_fargate", "ecs_express"):
            # V13.3 Fix #1: Actually switch externally-routed web units (e.g. lambda_web -> ecs_fargate)
            # and align routing with entry_kind so ALB + Core-API Fargate passes Stage B hard gates!
            desired_routing = (
                "alb_target"
                if plan.entry.entry_kind == "alb_front"
                else ("apigw_integration" if plan.entry.entry_kind in ("apigw_http_front", "apigw_rest_front") else None)
            )
            for uid, u_opt in plan.selected_units.items():
                if not u_opt.extract:
                    continue
                if u_opt.routing != "no_external_route" or u_opt.compute in ("ecs_fargate", "ecs_express", "lambda_web"):
                    u_opt.compute = target_compute
                    if target_group:
                        u_opt.service_group = target_group
                    if desired_routing and u_opt.routing != "no_external_route":
                        u_opt.routing = desired_routing
        elif target_compute == "lambda_event" and target_unit and target_unit in plan.selected_units:
            plan.selected_units[target_unit].compute = "lambda_event"
        elif target_group:
            for u_opt in plan.selected_units.values():
                if u_opt.extract and u_opt.compute in ("ecs_fargate", "ecs_express"):
                    u_opt.service_group = target_group
        if ov.get("drop_rds_proxy"):
            for u_opt in plan.selected_units.values():
                u_opt.rds_proxy = False
        if ov.get("task_memory_mib"):
            mem_note = f" [DSE task_memory_mib={ov['task_memory_mib']}]"
            for u_opt in plan.selected_units.values():
                if u_opt.extract and u_opt.compute in ("ecs_fargate", "ecs_express") and mem_note not in u_opt.rationale:
                    u_opt.rationale += mem_note

    # V13.3: Align web_function_direct (Function URL) validation copy by coalescing externally-routed
    # lambda_web units onto a single direct entry while keeping no_external_route async workers intact.
    if plan.entry.entry_kind == "web_function_direct":
        web_uids = [
            uid
            for uid, u_opt in plan.selected_units.items()
            if u_opt.extract and u_opt.compute == "lambda_web" and u_opt.routing != "no_external_route"
        ]
        if web_uids:
            for extra_uid in web_uids[1:]:
                plan.selected_units[extra_uid].routing = "no_external_route"

    data_opt = chosen.get("data_layer")
    if data_opt:
        ov = data_opt.overrides or {}
        db_mode = str(ov.get("db_mode") or "").lower()
        if db_mode in ("dynamodb", "aurora_dsql", "dsql"):
            plan.cost_preview.data_layer_scales_to_zero = True
            for u_opt in plan.selected_units.values():
                u_opt.rds_proxy = False
        elif db_mode == "rds_postgresql":
            plan.cost_preview.data_layer_scales_to_zero = False

    async_opt = chosen.get("async")
    if async_opt:
        ov = async_opt.overrides or {}
        if ov.get("async_mode") == "in_task_sidecar_consumer":
            for u_opt in plan.selected_units.values():
                if u_opt.extract and u_opt.compute == "lambda_event":
                    u_opt.compute = "ecs_fargate"
                    u_opt.service_group = str(ov.get("service_group", "core-api"))

    return plan


def _check_dependency_constraints(
    chosen: dict[DesignAxis, DesignSpaceOption],
) -> tuple[bool, list[str]]:
    """Verify `conflicts_with`, `requires`, and `requires_any` across the chosen 5-axis vector."""
    chosen_ids = {opt.option_id for opt in chosen.values()}
    issues: list[str] = []
    for axis, opt in chosen.items():
        for c_id in opt.conflicts_with:
            if c_id in chosen_ids:
                issues.append(f"conflict: {axis}:{opt.option_id} conflicts_with {c_id}")
        for r_id in opt.requires:
            if r_id not in chosen_ids:
                issues.append(f"missing_req: {axis}:{opt.option_id} requires {r_id}")
        if opt.requires_any and not any(r_id in chosen_ids for r_id in opt.requires_any):
            issues.append(f"missing_req_any: {axis}:{opt.option_id} requires_any {opt.requires_any}")
    return (len(issues) == 0, issues)


def _vector_deltas_deduped(
    chosen: dict[DesignAxis, DesignSpaceOption],
    regime: str,
    tel: DseTelemetry,
    diag_rps: float,
) -> tuple[float, float, float, float]:
    """Compute (clamped_score, deduped_clamped_delta_fn_hr, total_delta_vn_req, raw_score)."""
    seen_shared: set[str] = set()
    raw_score = 0.0
    total_df = 0.0
    total_dv = 0.0
    for opt in chosen.values():
        sc = _score_option_for_regime(opt, regime, tel, diag_rps=diag_rps)
        df = float(opt.expected_f_n_delta_hourly_usd)
        dv = float(opt.expected_v_n_delta_per_req_usd)
        if opt.shared_delta_group and opt.shared_delta_hourly_usd is not None:
            if opt.shared_delta_group in seen_shared:
                sc -= float(opt.shared_delta_hourly_usd)
                df -= float(opt.shared_delta_hourly_usd)
            else:
                seen_shared.add(opt.shared_delta_group)
        raw_score += sc
        total_df += df
        total_dv += dv
    # V13.3 / V13.3.1: Never allow negative fixed floor (F_n + ΔF_n >= 0) OR negative variable
    # cost slope (v_n + Δv_n >= 0), so predicted total cost can NEVER drop below the new fixed floor!
    # Preserves `raw_score` as secondary tie-breaker so genuinely cheaper combos still rank ahead.
    clamped_score = raw_score
    if tel.measured_f_n_hourly_usd is not None and tel.measured_f_n_hourly_usd >= 0.0:
        min_df = -float(tel.measured_f_n_hourly_usd)
        if total_df < min_df:
            excess_f = min_df - total_df
            total_df = min_df
            clamped_score += excess_f
    if tel.measured_v_n_per_req_usd is not None and tel.measured_v_n_per_req_usd >= 0.0:
        min_dv = -float(tel.measured_v_n_per_req_usd)
        if total_dv < min_dv:
            excess_v = min_dv - total_dv
            total_dv = min_dv
            if diag_rps > 0.0:
                clamped_score += excess_v * (3600.0 * diag_rps)
    return clamped_score, total_df, total_dv, raw_score


def _enumerate_best_valid_vector(
    by_axis: dict[DesignAxis, list[DesignSpaceOption]],
    baseline_by_axis: dict[DesignAxis, DesignSpaceOption],
    regime: str,
    tel: DseTelemetry,
    valid_seeds: set[str],
    diag_rps: float,
) -> list[tuple[float, float, float, dict[DesignAxis, DesignSpaceOption]]]:
    """Enumerate valid combinations across ALL 5 axes and return top candidates sorted by score."""
    present_axes = [a for a in ALL_AXES if by_axis.get(a)]
    axis_lists: list[list[DesignSpaceOption]] = []
    for axis in present_axes:
        opts = [o for o in by_axis[axis] if not _option_is_hard_blocked(o, tel, valid_seeds)]
        if not opts and axis in baseline_by_axis:
            opts = [baseline_by_axis[axis]]
        # Sort each axis best-first so truncation (if ever huge) keeps best options
        opts.sort(key=lambda o: (_score_option_for_regime(o, regime, tel, diag_rps=diag_rps), o.option_id))
        axis_lists.append(opts)

    total_combos = 1
    for lst in axis_lists:
        total_combos *= max(len(lst), 1)
    # Guard against combinatorial blowup on abnormally large design_space tables
    if total_combos > MAX_ENUMERATED_VECTORS:
        capped = []
        for lst in axis_lists:
            keep = lst[:4]
            b = next((o for o in lst if o.is_baseline_v0), None)
            if b is not None and b not in keep:
                keep[-1] = b
            capped.append(keep)
        axis_lists = capped

    valid_vectors: list[tuple[float, float, float, float, dict[DesignAxis, DesignSpaceOption]]] = []
    for combo in product(*axis_lists):
        vec = {axis: opt for axis, opt in zip(present_axes, combo)}
        ok_dep, _ = _check_dependency_constraints(vec)
        if not ok_dep:
            continue
        sc, df, dv, raw_sc = _vector_deltas_deduped(vec, regime, tel, diag_rps)
        valid_vectors.append((sc, raw_sc, df, dv, vec))

    valid_vectors.sort(key=lambda item: (item[0], item[1], item[2], tuple(item[4][a].option_id for a in present_axes)))
    return [(sc, df, dv, vec) for sc, _raw, df, dv, vec in valid_vectors[:16]]


def recompose_optimal_vectors(
    design_space: DesignSpaceTable,
    v0_report: DiagnosticEvalReport,
    base_plan: MigrationPlan,
    monolith: MonolithProfile,
    workload: WorkloadProfile,
    baseline: BaselineSpec,
    cal: CalibrationReport,
    decomposition: DecompositionPlan,
    seed_registry: SeedRegistry,
    *,
    regimes: tuple[str, ...] = ("idle_bursty", "steady_high"),
    target_scenario: str | None = None,
    requires_fixed_egress_ip: bool = False,
) -> DseRecomposeResult:
    """Jointly enumerate optimal 5-axis vectors per regime and verify via Stage B hard gates."""
    tel = extract_dse_telemetry(
        v0_report, monolith, base_plan, cal, requires_fixed_egress_ip=requires_fixed_egress_ip
    )
    valid_seeds = seed_registry.valid_ids()

    by_axis: dict[DesignAxis, list[DesignSpaceOption]] = {a: [] for a in ALL_AXES}
    for opt in design_space.options:
        by_axis[opt.axis].append(opt)

    baseline_by_axis: dict[DesignAxis, DesignSpaceOption] = {}
    for axis, opts in by_axis.items():
        base_opt = next((o for o in opts if o.is_baseline_v0), None) or (opts[0] if opts else None)
        if base_opt is not None:
            baseline_by_axis[axis] = base_opt

    # Order regimes so the target scenario comes first (priority=1)
    ordered_regimes = list(regimes)
    if target_scenario == "steady" and "steady_high" in ordered_regimes:
        ordered_regimes.remove("steady_high")
        ordered_regimes.insert(0, "steady_high")
    elif target_scenario == "bursty" and "idle_bursty" in ordered_regimes:
        ordered_regimes.remove("idle_bursty")
        ordered_regimes.insert(0, "idle_bursty")

    candidates: list[DArchCandidateSpec] = []
    audit_log: list[dict[str, Any]] = []
    seen_signatures: set[tuple[str, ...]] = set()

    for idx, regime in enumerate(ordered_regimes):
        diag_rps = _regime_diag_rps(regime, cal)
        ranked_vectors = _enumerate_best_valid_vector(
            by_axis, baseline_by_axis, regime, tel, valid_seeds, diag_rps
        )
        accepted: tuple[float, float, float, dict[DesignAxis, DesignSpaceOption]] | None = None
        rejected_trials: list[dict[str, Any]] = []

        for sc, df, dv, chosen in ranked_vectors:
            composed_plan = _apply_vector_to_plan(base_plan, chosen)
            b4_res = validate_b4_global_consistency(
                monolith, workload, baseline, cal, decomposition, composed_plan, seed_registry
            )
            cite_res = verify_seed_citations(seed_registry, plan=composed_plan)
            if b4_res.passed and cite_res.passed:
                accepted = (sc, df, dv, chosen)
                break
            rejected_trials.append(
                {
                    "vector": {a: chosen[a].option_id for a in ALL_AXES if a in chosen},
                    "hard_conflicts": (list(b4_res.hard_conflicts) + list(cite_res.violations))[:3],
                }
            )

        if accepted is None:
            audit_log.append(
                {
                    "regime": regime,
                    "diag_rps": round(diag_rps, 3),
                    "status": "rejected_by_b_gates",
                    "rejected_trials": rejected_trials[:5],
                }
            )
            continue

        sc, est_df, est_dv, chosen = accepted
        sig = tuple(f"{a}:{chosen[a].option_id}" for a in ALL_AXES if a in chosen)
        if sig in seen_signatures:
            audit_log.append(
                {
                    "regime": regime,
                    "diag_rps": round(diag_rps, 3),
                    "status": "dedup_identical_vector",
                    "vector": dict(item.split(":", 1) for item in sig),
                }
            )
            continue
        seen_signatures.add(sig)

        est_df_r = round(est_df, 5)
        est_dv_r = round(est_dv, 9)
        est_total_hr_r = round(est_df + est_dv * (3600.0 * diag_rps), 5)
        combined_seeds = list(
            dict.fromkeys(s for opt in chosen.values() for s in opt.seed_ids if s in valid_seeds)
        )
        vid = "DA-DSE-BURST" if regime == "idle_bursty" else "DA-DSE-STEADY"
        vector_map = {a: chosen[a].option_id for a in ALL_AXES if a in chosen}
        overrides_merged = {a: dict(chosen[a].overrides) for a in ALL_AXES if a in chosen}
        desc = (
            f"V13.2 Factorized DSE ({regime} @ {diag_rps:.1f} rps) 联合最优组合："
            + " | ".join(f"{a}={chosen[a].option_id}" for a in ALL_AXES if a in chosen)
            + f"（预计 ΔF_n≈${est_df_r:.4f}/h, Δv_n≈${est_dv_r:.2e}/req, ΔTotal≈${est_total_hr_r:.4f}/h；依据 {', '.join(combined_seeds)}）。"
        )
        has_db_change = "data_layer" in chosen and not chosen["data_layer"].is_baseline_v0
        candidates.append(
            DArchCandidateSpec(
                variant_id=vid,
                axis="h5_data_layer" if has_db_change else "compute_interaction_entry",
                description=desc,
                target_units=sorted(base_plan.selected_units.keys()),
                replacement_summary={
                    "dse_regime": regime,
                    "diag_rps": round(diag_rps, 3),
                    "selected_options_by_axis": vector_map,
                    "overrides_by_axis": overrides_merged,
                    "expected_delta_f_n_hourly_usd": est_df_r,
                    "expected_delta_v_n_per_req_usd": est_dv_r,
                    "expected_delta_total_hourly_usd": est_total_hr_r,
                    "rejected_trials_before_accept": len(rejected_trials),
                    "b_gates_passed": True,
                },
                source_reason="d_arch_compose",
                seed_ids=combined_seeds,
                priority=idx + 1,
                expected_f_n_delta_hourly_usd=est_df_r,
            )
        )
        audit_log.append(
            {
                "regime": regime,
                "diag_rps": round(diag_rps, 3),
                "variant_id": vid,
                "status": "accepted_gate_passed",
                "vector": vector_map,
                "estimated_f_n_delta_hourly_usd": est_df_r,
                "estimated_v_n_delta_per_req_usd": est_dv_r,
                "estimated_total_delta_hourly_usd": est_total_hr_r,
                "rejected_trials_before_accept": len(rejected_trials),
            }
        )

    return DseRecomposeResult(
        composed_candidates=candidates,
        audit_log=audit_log,
        telemetry={
            "measured_f_n_hourly_usd": tel.measured_f_n_hourly_usd,
            "measured_v_n_per_req_usd": tel.measured_v_n_per_req_usd,
            "measured_aurora_acu_mean": tel.measured_aurora_acu_mean,
            "measured_ecs_mem_peak_pct": tel.measured_ecs_mem_peak_pct,
            "measured_ecs_cpu_peak_pct": tel.measured_ecs_cpu_peak_pct,
            "bottleneck_category": tel.bottleneck_category,
            "bottleneck_cold_start_rate": tel.bottleneck_cold_start_rate,
            "bottleneck_p99_warm_ms": tel.bottleneck_p99_warm_ms,
            "cost_shares_by_component": tel.cost_shares_by_component,
            "has_online_long_route": tel.has_online_long_route,
            "requires_fixed_egress_ip": tel.requires_fixed_egress_ip,
            "data_layer_is_asv2": tel.data_layer_is_asv2,
        },
    )
