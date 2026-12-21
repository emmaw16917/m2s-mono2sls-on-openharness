"""B4 Global Consistency Validator (5 conflict classes) & 1st-order Cost Preview."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rsi_mono2esls.config_loader import load_defaults, load_prices
from rsi_mono2esls.engine.hard_gate import evaluate_entry_topology, evaluate_unit_candidate, verify_seed_citations
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    CostStructurePreview,
    DecompositionPlan,
    MigrationPlan,
    MonolithProfile,
    WorkloadProfile,
)


@dataclass
class B4ValidationResult:
    passed: bool
    hard_conflicts: list[str] = field(default_factory=list)
    soft_warnings: list[str] = field(default_factory=list)
    computed_cost_preview: CostStructurePreview | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "hard_conflicts": list(self.hard_conflicts),
            "soft_warnings": list(self.soft_warnings),
            "computed_cost_preview": self.computed_cost_preview.model_dump() if self.computed_cost_preview else None,
        }


def _estimate_edge_trigger_weights(
    plan: MigrationPlan,
    workload: WorkloadProfile | None = None,
    decomposition: DecompositionPlan | None = None,
) -> dict[int, float]:
    """Estimate expected per-arrival trigger probability for each async edge (B-OPT-2).

    Prevents the 10.7x overestimation of summing every async edge as if every HTTP request
    triggered all EventBridge/SQS edges simultaneously.
    """
    async_edges = [
        (idx, e) for idx, e in enumerate(plan.edges) if e.interaction in ("sqs", "eventbridge", "step-functions")
    ]
    if not async_edges:
        return {}

    if workload is None:
        # Conservative fallback when workload mix is unavailable: spread average async fan-out across edges
        per_edge = min(0.25, 1.0 / max(len(async_edges), 1))
        return {idx: per_edge for idx, _ in async_edges}

    # Build unit -> traffic weight map from workload categories whose endpoints match unit routes
    unit_async_weight: dict[str, float] = {}
    if decomposition is not None:
        unit_routes = {u.unit_id: set(u.routes) for u in decomposition.units}
        for uid, routes in unit_routes.items():
            w = 0.0
            for cat in workload.categories:
                if not (cat.is_async or cat.is_write):
                    continue
                if routes and any(ep in routes for ep in cat.endpoints):
                    w += cat.weight
            unit_async_weight[uid] = w

    # Total async-triggering traffic share in the frozen mix
    total_async_share = sum(c.weight for c in workload.categories if c.is_async)
    if total_async_share <= 0:
        total_async_share = sum(c.weight for c in workload.categories if c.is_write)

    # Group async edges by caller so a caller with K outgoing async edges shares its trigger weight cleanly
    by_caller: dict[str, list[int]] = {}
    for idx, edge in async_edges:
        by_caller.setdefault(edge.caller, []).append(idx)

    weights: dict[int, float] = {}
    for caller, idxs in by_caller.items():
        cw = unit_async_weight.get(caller, 0.0)
        if cw <= 0.0:
            cw = total_async_share / max(len(by_caller), 1)
        # Each outgoing edge from a caller fires on a subset of that unit's requests (average 1/len(idxs), capped at cw)
        per_edge_prob = min(cw, cw / max(len(idxs), 1))
        for idx in idxs:
            weights[idx] = per_edge_prob
    return weights


def estimate_first_order_cost(
    baseline: BaselineSpec,
    calibration: CalibrationReport,
    plan: MigrationPlan,
    prices: dict[str, Any] | None = None,
    workload: WorkloadProfile | None = None,
    decomposition: DecompositionPlan | None = None,
) -> CostStructurePreview:
    """Compute 1st-order fixed hourly cost (F_m vs F_n) and weighted variable per-request cost (v_n)."""
    p = prices or load_prices()
    if baseline.db_engine.lower() == "dynamodb" or baseline.db_instance_class.lower() in ("on-demand", "none", ""):
        db_hr = 0.0
    else:
        db_key = f"{baseline.db_instance_class}_hourly"
        db_hr = float(p["rds_aurora"].get(db_key, 0.26))
    alb_hr = float(p["alb"]["hourly"])
    ec2_hr = float(p["ec2_hourly"].get(baseline.instance_type, 0.0816))

    f_m = calibration.monolith_hourly_fixed_cost_usd or (ec2_hr * max(1, baseline.asg_min_capacity) + alb_hr + db_hr)

    # F_n: same-tier managed DB (Q1.7) + entry fixed + NAT + RDS Proxy + retained/container units
    f_n = db_hr
    if plan.entry.entry_kind == "alb_front":
        f_n += alb_hr
    if plan.entry.nat_gateway_enabled:
        f_n += float(p["storage_network"]["nat_gateway_hourly"])

    uses_rds_proxy = any(opt.rds_proxy for opt in plan.selected_units.values())
    if uses_rds_proxy:
        f_n += float(p["rds_aurora"]["rds_proxy_vcpu_hourly"]) * max(2, baseline.instance_vcpu)

    has_retained_monolith = any(not opt.extract for opt in plan.selected_units.values())
    if has_retained_monolith:
        f_n += ec2_hr  # Q1.6 same sizing rule, min=1

    for opt in plan.selected_units.values():
        if opt.extract and opt.compute in ("ecs_fargate", "ecs_express"):
            f_n += float(p["fargate"]["arm64_vcpu_per_hour"]) * 1.0 + float(p["fargate"]["arm64_gb_per_hour"]) * 2.0
        elif opt.extract and opt.compute == "ec2":
            f_n += ec2_hr

    # V4-OPT-6 (E5-IMP-2): Account for SQS EventSourceMapping idle polling floor on Lambda consumers
    sqs_esm_consumers = {
        edge.callee
        for edge in plan.edges
        if edge.interaction == "sqs"
        and edge.callee in plan.selected_units
        and plan.selected_units[edge.callee].compute in ("lambda_event", "lambda_web")
    }
    sqs_esm_floor_hr = len(sqs_esm_consumers) * float(
        p["messaging_orchestration"].get("sqs_esm_idle_hourly", 0.018)
    )
    f_n += sqs_esm_floor_hr

    # v_n: 1st-order variable per-request estimate
    v_n = 0.0
    if plan.entry.entry_kind == "apigw_http_front":
        v_n += float(p["api_gateway"]["http_api_per_request"])
    elif plan.entry.entry_kind == "apigw_rest_front":
        v_n += float(p["api_gateway"]["rest_api_per_request"])

    lambda_units = [opt for opt in plan.selected_units.values() if opt.compute in ("lambda_event", "lambda_web")]
    if lambda_units:
        # Rough 50ms @ 512MB arm64 per request fan-out
        v_n += float(p["lambda_event"]["request_price"]) + 0.5 * 0.05 * float(p["lambda_event"]["arm64_gb_second"])

    edge_weights = _estimate_edge_trigger_weights(plan, workload=workload, decomposition=decomposition)
    for idx, edge in enumerate(plan.edges):
        w = edge_weights.get(idx, 0.0)
        if w <= 0.0:
            continue
        if edge.interaction == "sqs":
            v_n += w * 3 * float(p["messaging_orchestration"]["sqs_per_request"])
        elif edge.interaction == "eventbridge":
            v_n += w * float(p["messaging_orchestration"]["eventbridge_per_event"])
        elif edge.interaction == "step-functions":
            v_n += w * 2 * float(p["messaging_orchestration"]["step_functions_express_per_request"])

    data_layer_scales_to_zero = db_hr <= 1e-12
    h_breakeven_day = round(24.0 * f_n / f_m, 2) if f_m > 1e-12 else None

    # V5-OPT-1: Check whether burst_daily (e.g. 90h monolith vs 730h serverless floor) can have a positive N*
    profiles = (load_defaults().get("billing_profiles") or {})
    burst_cfg = profiles.get("burst_daily") or {"hours_per_month": 730.0, "monolith_active_hours": 90.0}
    h_bill_burst = float(burst_cfg.get("hours_per_month", 730.0))
    h_mono_burst = float(burst_cfg.get("monolith_active_hours", 90.0))
    dv_est = v_n - calibration.monolith_per_request_var_cost_usd
    if f_m * h_mono_burst > f_n * h_bill_burst:
        burst_inflection_feasible = True
    elif dv_est < 0:
        burst_inflection_feasible = True
    else:
        burst_inflection_feasible = False

    fixed_warning = f_n >= f_m
    if fixed_warning and v_n >= calibration.monolith_per_request_var_cost_usd:
        regime = "none_warning"
    elif f_n < f_m and v_n > calibration.monolith_per_request_var_cost_usd:
        regime = "low_and_bursty"
    elif f_n < f_m and v_n <= calibration.monolith_per_request_var_cost_usd:
        regime = "all_regimes"
    else:
        regime = "high_steady_only"

    base_note = (
        "F_n >= F_m 黄灯：固定件过多抵消了缩零收益"
        if fixed_warning
        else "F_n < F_m：具备低负载/突发区间成本优势潜力"
    )
    if sqs_esm_floor_hr > 0:
        base_note += f"（含 {len(sqs_esm_consumers)} 个 SQS EventSourceMapping 常驻轮询地板 ${sqs_esm_floor_hr:.4f}/h）"
    if not data_layer_scales_to_zero:
        base_note += f"；数据层固定件不随占空比缩零（${db_hr:.4f}/h）"
    if not burst_inflection_feasible and h_breakeven_day is not None:
        base_note += f"；占空比门槛 h*={h_breakeven_day:.2f}h/天，每日突发形态预计无月拐点 N*"

    return CostStructurePreview(
        f_m_hourly_usd=round(f_m, 6),
        f_n_hourly_usd=round(f_n, 6),
        v_m_per_req_usd=round(calibration.monolith_per_request_var_cost_usd, 9),
        v_n_per_req_est_usd=round(v_n, 9),
        fixed_cost_warning=fixed_warning,
        predicted_advantage_regime=regime,
        data_layer_scales_to_zero=data_layer_scales_to_zero,
        h_breakeven_hours_per_day=h_breakeven_day,
        burst_inflection_feasible=burst_inflection_feasible,
        notes=base_note,
    )


def validate_b4_global_consistency(
    monolith: MonolithProfile,
    workload: WorkloadProfile,
    baseline: BaselineSpec,
    calibration: CalibrationReport,
    decomposition: DecompositionPlan,
    plan: MigrationPlan,
    seed_registry: SeedRegistry,
) -> B4ValidationResult:
    """Run all 5 global conflict checks defined in §4.2 B4."""
    hard: list[str] = []
    soft: list[str] = []
    units_by_id = {u.unit_id: u for u in decomposition.units}

    # Check 0: Every B1 unit is accounted for & 100% Seed ID traceability
    missing_units = set(units_by_id) - set(plan.selected_units)
    if missing_units:
        hard.append(f"[B4-Coverage] 以下 B1 候选单位未在 migration_plan.selected_units 中给出决策: {sorted(missing_units)}")

    cite_verdict = verify_seed_citations(seed_registry, plan=plan)
    if not cite_verdict.passed:
        hard.extend(cite_verdict.violations)

    # V4-OPT-6 (E5-IMP-5): Bidirectional Seed ID -> prose citation check across B4 decision blocks
    missing_in_prose: list[str] = []
    for sid in plan.entry.seed_ids:
        if sid not in (plan.entry.rationale or ""):
            missing_in_prose.append(f"entry:{sid}")
    for uid, opt in plan.selected_units.items():
        for sid in opt.seed_ids:
            if sid not in (opt.rationale or ""):
                missing_in_prose.append(f"{uid}:{sid}")
    for cand in plan.d_arch_candidates:
        for sid in cand.seed_ids:
            if sid not in (cand.description or ""):
                missing_in_prose.append(f"{cand.variant_id}:{sid}")
    if missing_in_prose:
        soft.append(
            f"[B4-Seed-Prose] 以下 {len(missing_in_prose)} 条声明的 seed_ids 未在对应块散文 rationale/description 中逐字具名"
            f"（建议与 B3 一致做到 100% 双向具名）：{missing_in_prose[:10]}"
        )

    # Class ①: Entry x Routing x Payload/Protocol conflicts
    entry_verdict = evaluate_entry_topology(monolith, workload, plan.entry, units_by_id, plan.selected_units)
    if not entry_verdict.passed:
        hard.extend(entry_verdict.violations)

    for uid, opt in plan.selected_units.items():
        unit = units_by_id.get(uid)
        if not unit:
            continue
        u_verdict = evaluate_unit_candidate(monolith, unit, opt)
        if not u_verdict.passed:
            hard.extend([f"[{uid}] {msg}" for msg in u_verdict.violations])

        if plan.entry.entry_kind == "alb_front" and opt.routing == "apigw_integration":
            hard.append(f"[B4-Conflict-1] 入口为 alb_front，但单位 {uid} 的被路由方式却选了 apigw_integration")
        if plan.entry.entry_kind in ("apigw_http_front", "apigw_rest_front") and opt.routing == "alb_target" and opt.compute == "lambda_event":
            hard.append(f"[B4-Conflict-1] 入口为 API Gateway，但 Lambda 单位 {uid} 的被路由方式选了 alb_target")

    # Class ②: Call edge mismatch & deep synchronous Lambda call chains (>= 3 sync Lambda hops)
    sync_adj: dict[str, list[str]] = {}
    for edge in plan.edges:
        caller_opt = plan.selected_units.get(edge.caller)
        callee_opt = plan.selected_units.get(edge.callee)
        if edge.origin == "monolith" and caller_opt and caller_opt.extract:
            hard.append(f"[B4-Conflict-2] 边 {edge.caller}->{edge.callee} 标了 origin=monolith，但调用方 {edge.caller} 已被拆出")
        if edge.interaction in ("sync-http", "sync-sdk") and caller_opt and callee_opt:
            if caller_opt.compute == "lambda_event" and callee_opt.compute == "lambda_event":
                sync_adj.setdefault(edge.caller, []).append(edge.callee)

    def _longest_chain(node: str, visited: set[str]) -> int:
        best = 1
        for nxt in sync_adj.get(node, []):
            if nxt in visited:
                hard.append(f"[B4-Conflict-2] 同步 Lambda 调用图存在环: {node} -> {nxt}")
                continue
            best = max(best, 1 + _longest_chain(nxt, visited | {nxt}))
        return best

    for start in sync_adj:
        depth = _longest_chain(start, {start})
        if depth >= 3:
            soft.append(f"[B4-Conflict-2] 检测到深度={depth} 的同步 Lambda 调用链（起点 {start}），会叠加冷启动与双倍计费")

    # Class ③: High-concurrency Lambda -> relational DB without RDS Proxy & unexternalized state
    if monolith.database.engine_family in ("postgresql", "mysql"):
        lambda_db_units = [
            uid for uid, opt in plan.selected_units.items()
            if opt.compute == "lambda_event" and units_by_id.get(uid) and units_by_id[uid].tables
        ]
        if len(lambda_db_units) >= 2 and not any(plan.selected_units[u].rds_proxy for u in lambda_db_units):
            hard.append(
                f"[B4-Conflict-3] 多个 Event Function 单位 {lambda_db_units} 直连关系型主库却未启用 RDS Proxy，高并发下易耗尽连接"
            )

    if monolith.in_process_state:
        extracted_without_state = [
            uid for uid, opt in plan.selected_units.items()
            if opt.extract and units_by_id.get(uid) and units_by_id[uid].has_independent_state and opt.externalized_state_store == "none"
        ]
        if extracted_without_state:
            hard.append(f"[B4-Conflict-3] 有状态拆出单位 {extracted_without_state} 未外置进程内共享状态 (externalized_state_store='none')")

    # Class ④: Fixed component (F_n) amortization imbalance
    cost_preview = estimate_first_order_cost(
        baseline, calibration, plan, workload=workload, decomposition=decomposition
    )
    if cost_preview.fixed_cost_warning:
        soft.append(
            f"[B4-Conflict-4] 一阶固定成本预警 F_n (${cost_preview.f_n_hourly_usd}/h) >= F_m (${cost_preview.f_m_hourly_usd}/h)，请复核 NAT/RDS Proxy/留存实例是否可消除"
        )
    if cost_preview.burst_inflection_feasible is False:
        soft.append(
            f"[B4-Conflict-4/V5-OPT-1] 占空比盈亏平衡门槛 h*={cost_preview.h_breakeven_hours_per_day}h/天"
            f"（data_layer_scales_to_zero={cost_preview.data_layer_scales_to_zero}），"
            "每日突发形态预计无月拐点 N*；请勿宣称突发段更省，或挂载 H5 可缩零数据层变体对比"
        )

    # Class ⑤: Retained monolith alignment
    retained_units = [uid for uid, opt in plan.selected_units.items() if not opt.extract]
    if retained_units and plan.entry.entry_kind == "web_function_direct":
        hard.append(f"[B4-Conflict-5] 存在留存单体单位 {retained_units}，入口不能选 web_function_direct")

    return B4ValidationResult(
        passed=not hard,
        hard_conflicts=hard,
        soft_warnings=soft,
        computed_cost_preview=cost_preview,
    )
