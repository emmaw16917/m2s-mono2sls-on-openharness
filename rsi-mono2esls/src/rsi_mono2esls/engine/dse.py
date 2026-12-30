"""V13 Factorized Design-Space Exploration (DSE): Stage B component cards -> Stage D gated recomposition.

Replaces flat monolithic `d_arch_candidates` + 2-way `A+B` composition with a 5-axis
(entry, compute, network, data_layer, async) option table (`storage/design_space.json`).
Stage D refreshes each option's expected delta from *measured* `v0-init` telemetry
(Aurora ACU, ECS CPU/MEM, cost shares, failing categories), synthesizes regime-specific
full vectors (`DA-DSE-BURST` for idle/bursty floors, `DA-DSE-STEADY` for sustained L4+),
and runs the **exact** Stage B deterministic gates (`validate_b4_global_consistency` +
`verify_seed_citations`) on every composed plan — deterministically repairing any offending
axis back to its `v0` option before deployment.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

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
FIXED_DB_M6G_LARGE_HOURLY_USD = 0.171


@dataclass
class DseTelemetry:
    """Measured signals extracted from v0-init / diagnostic point for refreshing option deltas."""

    measured_f_n_hourly_usd: float | None = None
    measured_aurora_acu_mean: float | None = None
    measured_ecs_mem_peak_pct: float | None = None
    measured_ecs_cpu_peak_pct: float | None = None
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
        measured_aurora_acu_mean=round(acu_mean, 3) if acu_mean is not None else None,
        measured_ecs_mem_peak_pct=round(mem_peak, 2) if mem_peak is not None else None,
        measured_ecs_cpu_peak_pct=round(cpu_peak, 2) if cpu_peak is not None else None,
        has_online_long_route=has_online_long,
        requires_fixed_egress_ip=requires_fixed_egress_ip,
        lambda_uses_sqs_vpce=has_lambda_consumer,
        data_layer_is_asv2=data_layer_is_asv2,
    )


def _score_option_for_regime(
    opt: DesignSpaceOption,
    regime: str,
    tel: DseTelemetry,
) -> float:
    """Return effective hourly cost delta (NEGATIVE = cheaper = better) for this option & regime."""
    if opt.applicable_regime not in ("all", regime):
        # Penalize strongly out-of-regime choices unless telemetry forces a flip below
        base_score = float(opt.expected_f_n_delta_hourly_usd) + 0.50
    else:
        base_score = float(opt.expected_f_n_delta_hourly_usd)

    ov = opt.overrides or {}

    # Telemetry-driven override #1: Measured Aurora Sv2 ACU vs fixed RDS db.m6g.large at steady L4+
    if opt.axis == "data_layer" and regime == "steady_high" and tel.measured_aurora_acu_mean is not None:
        asv2_steady_hr = tel.measured_aurora_acu_mean * ASV2_ACU_HOURLY_USD
        if ov.get("db_mode") == "aurora_serverless_v2":
            # Effective delta relative to fixed db.m6g.large
            return asv2_steady_hr - FIXED_DB_M6G_LARGE_HOURLY_USD
        if ov.get("db_mode") == "rds_postgresql":
            # When Aurora Sv2 actually costs > $0.171/h at L4, flipping BACK to fixed RDS saves real money!
            fixed_hr = float(ov.get("hourly_usd", FIXED_DB_M6G_LARGE_HOURLY_USD))
            return fixed_hr - asv2_steady_hr if tel.data_layer_is_asv2 else 0.0

    # Telemetry-driven override #2: Low measured ECS memory activates right-sizing (SEED-TUNE-21)
    if opt.axis == "compute" and ov.get("task_memory_mib"):
        if tel.measured_ecs_mem_peak_pct is not None and tel.measured_ecs_mem_peak_pct >= 55.0:
            # Unsafe to shrink memory when peak utilization is already high
            return 9.99

    # Telemetry-driven override #3: Fixed egress IP compliance blocks no-NAT
    if opt.axis == "network" and ov.get("nat_gateway_enabled") is False and tel.requires_fixed_egress_ip:
        return 9.99

    # Telemetry-driven override #4: Online >30s HTTP route blocks APIGW HTTP API (29s hard cap)
    if opt.axis == "entry" and ov.get("entry_kind") == "apigw_http_front" and tel.has_online_long_route:
        return 9.99

    return base_score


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
        if ov.get("service_group"):
            for u_opt in plan.selected_units.values():
                if u_opt.extract and u_opt.compute in ("ecs_fargate", "ecs_express"):
                    u_opt.service_group = str(ov["service_group"])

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
    """Verify `conflicts_with` and `requires` across the chosen 5-axis vector."""
    chosen_ids = {opt.option_id for opt in chosen.values()}
    issues: list[str] = []
    for axis, opt in chosen.items():
        for c_id in opt.conflicts_with:
            if c_id in chosen_ids:
                issues.append(f"conflict: {axis}:{opt.option_id} conflicts_with {c_id}")
        for r_id in opt.requires:
            if r_id not in chosen_ids:
                issues.append(f"missing_req: {axis}:{opt.option_id} requires {r_id}")
    return (len(issues) == 0, issues)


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
    requires_fixed_egress_ip: bool = False,
) -> DseRecomposeResult:
    """Recompose full 5-axis vectors for each target regime and verify every vector via Stage B gates."""
    tel = extract_dse_telemetry(
        v0_report, monolith, base_plan, requires_fixed_egress_ip=requires_fixed_egress_ip
    )
    by_axis: dict[DesignAxis, list[DesignSpaceOption]] = {a: [] for a in ALL_AXES}
    for opt in design_space.options:
        by_axis[opt.axis].append(opt)

    baseline_by_axis: dict[DesignAxis, DesignSpaceOption] = {}
    for axis, opts in by_axis.items():
        base_opt = next((o for o in opts if o.is_baseline_v0), None)
        if base_opt is None and opts:
            base_opt = opts[0]
        if base_opt is not None:
            baseline_by_axis[axis] = base_opt

    candidates: list[DArchCandidateSpec] = []
    audit_log: list[dict[str, Any]] = []
    seen_signatures: set[tuple[str, ...]] = set()

    for idx, regime in enumerate(regimes):
        chosen: dict[DesignAxis, DesignSpaceOption] = {}
        for axis in ALL_AXES:
            opts = by_axis[axis]
            if not opts:
                continue
            ranked = sorted(opts, key=lambda o: (_score_option_for_regime(o, regime, tel), o.option_id))
            chosen[axis] = ranked[0]

        repaired_axes: list[dict[str, str]] = []

        # 1. Seed ID traceability check on every chosen option card
        valid_seeds = seed_registry.valid_ids()
        for axis, opt in list(chosen.items()):
            unknown = [s for s in opt.seed_ids if s not in valid_seeds]
            if not opt.seed_ids or unknown:
                fallback = baseline_by_axis.get(axis)
                if fallback and fallback.option_id != opt.option_id:
                    repaired_axes.append(
                        {"axis": axis, "from": opt.option_id, "to": fallback.option_id, "reason": f"invalid_seeds={unknown}"}
                    )
                    chosen[axis] = fallback

        # 2. Enforce `conflicts_with` / `requires` constraints (repair offending non-baseline axis)
        for _ in range(len(ALL_AXES)):
            ok_dep, dep_issues = _check_dependency_constraints(chosen)
            if ok_dep:
                break
            repaired_any = False
            for axis, opt in list(chosen.items()):
                if opt.is_baseline_v0:
                    continue
                if any(opt.option_id in msg for msg in dep_issues):
                    fallback = baseline_by_axis.get(axis)
                    if fallback and fallback.option_id != opt.option_id:
                        repaired_axes.append(
                            {"axis": axis, "from": opt.option_id, "to": fallback.option_id, "reason": "; ".join(dep_issues)}
                        )
                        chosen[axis] = fallback
                        repaired_any = True
                        break
            if not repaired_any:
                break

        # 3. Run the EXACT Stage B deterministic hard gates on the recomposed plan
        composed_plan = _apply_vector_to_plan(base_plan, chosen)
        b4_res = validate_b4_global_consistency(
            monolith, workload, baseline, cal, decomposition, composed_plan, seed_registry
        )
        cite_res = verify_seed_citations(seed_registry, plan=composed_plan)

        if not (b4_res.passed and cite_res.passed):
            # Repair offending axes deterministically back to v0 baseline option
            all_v = list(b4_res.hard_conflicts) + list(cite_res.violations)
            for axis in ("entry", "async", "network", "compute", "data_layer"):
                if b4_res.passed and cite_res.passed:
                    break
                cur = chosen.get(axis)
                fallback = baseline_by_axis.get(axis)
                if cur is None or fallback is None or cur.option_id == fallback.option_id:
                    continue
                trial = dict(chosen)
                trial[axis] = fallback
                trial_plan = _apply_vector_to_plan(base_plan, trial)
                t_b4 = validate_b4_global_consistency(
                    monolith, workload, baseline, cal, decomposition, trial_plan, seed_registry
                )
                t_cite = verify_seed_citations(seed_registry, plan=trial_plan)
                if len(t_b4.hard_conflicts) + len(t_cite.violations) < len(all_v):
                    repaired_axes.append(
                        {
                            "axis": axis,
                            "from": cur.option_id,
                            "to": fallback.option_id,
                            "reason": "; ".join(all_v[:3]),
                        }
                    )
                    chosen = trial
                    composed_plan = trial_plan
                    b4_res = t_b4
                    cite_res = t_cite
                    all_v = list(b4_res.hard_conflicts) + list(cite_res.violations)

        sig = tuple(f"{a}:{chosen[a].option_id}" for a in ALL_AXES if a in chosen)
        if not (b4_res.passed and cite_res.passed):
            audit_log.append(
                {
                    "regime": regime,
                    "status": "rejected_by_b_gates",
                    "vector": dict(item.split(":", 1) for item in sig),
                    "repaired_axes": repaired_axes,
                    "hard_conflicts": list(b4_res.hard_conflicts) + list(cite_res.violations),
                }
            )
            continue

        if sig in seen_signatures:
            audit_log.append(
                {
                    "regime": regime,
                    "status": "dedup_identical_vector",
                    "vector": dict(item.split(":", 1) for item in sig),
                    "repaired_axes": repaired_axes,
                }
            )
            continue
        seen_signatures.add(sig)

        est_delta = round(sum(float(opt.expected_f_n_delta_hourly_usd) for opt in chosen.values()), 5)
        combined_seeds = list(
            dict.fromkeys(s for opt in chosen.values() for s in opt.seed_ids if s in valid_seeds)
        )
        vid = "DA-DSE-BURST" if regime == "idle_bursty" else "DA-DSE-STEADY"
        vector_map = {a: chosen[a].option_id for a in ALL_AXES if a in chosen}
        overrides_merged = {a: dict(chosen[a].overrides) for a in ALL_AXES if a in chosen}
        desc = (
            f"V13 Factorized DSE ({regime}) 全轴组合方案："
            + " | ".join(f"{a}={chosen[a].option_id}" for a in ALL_AXES if a in chosen)
            + f"（预计 ΔF_n≈${est_delta:.4f}/h；依据 {', '.join(combined_seeds)}）。"
        )
        has_db_change = (
            "data_layer" in chosen and not chosen["data_layer"].is_baseline_v0
        )
        candidates.append(
            DArchCandidateSpec(
                variant_id=vid,
                axis="h5_data_layer" if has_db_change else "compute_interaction_entry",
                description=desc,
                target_units=sorted(base_plan.selected_units.keys()),
                replacement_summary={
                    "dse_regime": regime,
                    "selected_options_by_axis": vector_map,
                    "overrides_by_axis": overrides_merged,
                    "repaired_axes": repaired_axes,
                    "b_gates_passed": True,
                },
                source_reason="d_arch_compose",
                seed_ids=combined_seeds,
                priority=idx + 1,
                expected_f_n_delta_hourly_usd=est_delta,
            )
        )
        audit_log.append(
            {
                "regime": regime,
                "variant_id": vid,
                "status": "accepted_gate_passed",
                "vector": vector_map,
                "estimated_f_n_delta_hourly_usd": est_delta,
                "repaired_axes": repaired_axes,
            }
        )

    return DseRecomposeResult(
        composed_candidates=candidates,
        audit_log=audit_log,
        telemetry={
            "measured_f_n_hourly_usd": tel.measured_f_n_hourly_usd,
            "measured_aurora_acu_mean": tel.measured_aurora_acu_mean,
            "measured_ecs_mem_peak_pct": tel.measured_ecs_mem_peak_pct,
            "measured_ecs_cpu_peak_pct": tel.measured_ecs_cpu_peak_pct,
            "has_online_long_route": tel.has_online_long_route,
            "requires_fixed_egress_ip": tel.requires_fixed_egress_ip,
            "data_layer_is_asv2": tel.data_layer_is_asv2,
        },
    )
