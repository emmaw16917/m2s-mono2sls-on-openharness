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
    DArchCandidateSpec,
    DecompositionPlan,
    MigrationPlan,
    MonolithProfile,
    WorkloadProfile,
)

# B-OPT-3: Explicit REST API v1-only hard requirements (HS256 Authorizer TTL / custom 401-403 envelope do NOT qualify)
REST_ONLY_REQUIREMENT_KEYWORDS = (
    "aws waf",
    "wafv2",
    "waf ",
    "usage plan",
    "usage_plan",
    "api key plan",
    "vtl",
    "mapping template",
    "response cache",
    "response_cache",
    "gwcache",
    "private api",
    "private_api",
    "request validator",
    "json schema validation",
    "schema_validation",
)


def has_rest_only_requirement(plan: MigrationPlan, monolith: MonolithProfile | None = None) -> tuple[bool, list[str]]:
    """Return (has_req, matched_keywords) for REST API-only hard requirements (B-OPT-3)."""
    haystack_parts = [plan.entry.rationale or ""]
    for cr in plan.conflict_resolutions or []:
        if isinstance(cr, dict):
            haystack_parts.append(str(cr))
    if monolith is not None and getattr(monolith, "auth_mechanism", "") == "api_key":
        # Note: API key auth alone is still doable via Lambda Authorizer on HTTP API unless usage plans/quotas are required
        pass
    hay = " ".join(haystack_parts).lower()
    matched = [kw.strip() for kw in REST_ONLY_REQUIREMENT_KEYWORDS if kw in hay]
    # Deduplicate preserving order
    uniq = list(dict.fromkeys(matched))
    return (len(uniq) > 0, uniq)


def ensure_http_fallback_candidate(plan: MigrationPlan) -> tuple[bool, str]:
    """B-OPT-3: Idempotently inject DA-ENTRY-HTTP-AUTO when REST API lacks a REST-only requirement."""
    if plan.entry.entry_kind != "apigw_rest_front":
        return False, ""
    for cand in plan.d_arch_candidates:
        rs = cand.replacement_summary or {}
        if rs.get("entry_kind") == "apigw_http_front" or "http_front" in cand.variant_id.lower() or "http-jwt" in cand.variant_id.lower() or "entry-http" in cand.variant_id.lower():
            return False, cand.variant_id
    auto_id = "DA-ENTRY-HTTP-AUTO"
    plan.d_arch_candidates.append(
        DArchCandidateSpec(
            variant_id=auto_id,
            axis="compute_interaction_entry",
            description=(
                "B-OPT-3 自动保底候选：将 apigw_rest_front ($3.5/M) 替换为 apigw_http_front ($1.0/M) + "
                "embedded_jwt_verifier，消除 3.5x 网关价差（依据 SEED-ENTRY-01, SEED-ENTRY-02）。"
            ),
            target_units=[],
            replacement_summary={"entry_kind": "apigw_http_front", "auth_carrier": "embedded_jwt_verifier"},
            source_reason="b4_soft_conflict",
            seed_ids=["SEED-ENTRY-01", "SEED-ENTRY-02"],
            priority=2,
            expected_f_n_delta_hourly_usd=0.0,
        )
    )
    return True, auto_id


def ensure_scale_to_zero_db_candidate(
    monolith: MonolithProfile,
    plan: MigrationPlan,
    cost_preview: CostStructurePreview,
) -> tuple[bool, str]:
    """V7-OPT-2: Idempotently inject a scale-to-zero DB D-arch candidate when Q1.7 DB does not scale to zero."""
    if cost_preview.data_layer_scales_to_zero:
        return False, ""
    if monolith.database.uses_stored_procs_or_triggers:
        return False, ""
    for cand in plan.d_arch_candidates:
        if cand.axis == "h5_data_layer":
            return False, cand.variant_id

    engine = (monolith.database.engine_family or "").lower()
    if engine == "mongodb":
        auto_id = "DA-H5-DDB-AUTO"
        target_db = "dynamodb_on_demand"
        desc = (
            "V7-OPT-2 自动保底候选：DocumentDB 常驻固定费不缩零，评估按量付费 DynamoDB On-Demand 替换"
            "（依据 SEED-DATA-14, SEED-DATA-03）。"
        )
        seeds = ["SEED-DATA-14", "SEED-DATA-03"]
    elif engine in ("postgresql", "mysql", "sqlite"):
        # Note: SQLite monoliths deployed on managed RDS/Aurora PostgreSQL under Q1.7 share the same PG replacement rules
        if engine != "sqlite" and not monolith.database.extensions and not monolith.database.cross_table_transactions:
            auto_id = "DA-H5-DDB-AUTO"
            target_db = "dynamodb_on_demand"
            desc = (
                "V7-OPT-2 自动保底候选：关系型主库无扩展与跨表事务阻断，评估 DynamoDB On-Demand 或可缩零数据层"
                "（依据 SEED-DATA-14, SEED-DATA-15）。"
            )
            seeds = ["SEED-DATA-14", "SEED-DATA-15"]
        else:
            auto_id = "DA-H5-ASV2-AUTO"
            target_db = "aurora_serverless_v2"
            desc = (
                "V7-OPT-2 自动保底候选：保留原 SQL 引擎语义并将常开固定规格库替换为 Aurora Serverless v2"
                "（注意 E5-F3：实测地板按 min_acu + 负载 ACU(mix, rps) 计费，而非标称 min_acu；"
                "依据 SEED-DATA-15, SEED-DATA-01）。"
            )
            seeds = ["SEED-DATA-15", "SEED-DATA-01"]
    else:
        return False, ""

    # V12.1 (E5-F3): Conservative discount for Aurora Serverless v2 (load ACU erodes idle savings)
    fn_factor = -0.30 if target_db == "aurora_serverless_v2" else -0.50
    plan.d_arch_candidates.append(
        DArchCandidateSpec(
            variant_id=auto_id,
            axis="h5_data_layer",
            description=desc,
            target_units=sorted(plan.selected_units.keys()),
            replacement_summary={"proposed_db_replacement": target_db},
            source_reason="h5_data_candidate",
            seed_ids=seeds,
            priority=2,
            expected_f_n_delta_hourly_usd=round(cost_preview.f_n_hourly_usd * fn_factor, 4) if cost_preview.f_n_hourly_usd > 0 else 0.0,
        )
    )
    return True, auto_id


def ensure_service_coalescing_candidate(
    monolith: MonolithProfile,
    plan: MigrationPlan,
    cost_preview: CostStructurePreview,
    prices: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """V10-OPT-1: Idempotently inject DA-COALESCE-FARGATE-AUTO when >=2 separate Fargate floors inflate F_n."""
    fargate_units = {
        uid: opt
        for uid, opt in plan.selected_units.items()
        if opt.extract and opt.compute in ("ecs_fargate", "ecs_express")
    }
    if len(fargate_units) < 2:
        return False, ""
    distinct_groups = {
        (opt.service_group.strip() if opt.service_group and opt.service_group.strip() else uid)
        for uid, opt in fargate_units.items()
    }
    if len(distinct_groups) < 2:
        return False, ""
    for cand in plan.d_arch_candidates:
        cid_l = cand.variant_id.lower()
        if "coalesce" in cid_l or "merge" in cid_l or "sidecar" in cid_l:
            return False, cand.variant_id
    p = prices or load_prices()
    task_hr = float(p["fargate"]["arm64_vcpu_per_hour"]) * 1.0 + float(p["fargate"]["arm64_gb_per_hour"]) * 2.0
    delta_hr = round(-(len(distinct_groups) - 1) * task_hr, 4)
    auto_id = "DA-COALESCE-FARGATE-AUTO"
    plan.d_arch_candidates.append(
        DArchCandidateSpec(
            variant_id=auto_id,
            axis="compute_interaction_entry",
            description=(
                f"V10-OPT-1 服务组凝聚自动保底候选：将 {len(distinct_groups)} 个同运行时（{monolith.language}）"
                "独立 Fargate 服务凝聚进 1 个共享 service_group='core-api'（轻量后台 worker 作为同任务 sidecar），"
                f"保留原有模块边界但消除 {len(distinct_groups) - 1} 份冗余容器常驻地板"
                f"（预计 ΔF_n≈${delta_hr:.4f}/h；依据 SEED-DECOMP-01, SEED-COMP-21）。"
            ),
            target_units=sorted(fargate_units.keys()),
            replacement_summary={
                "service_group": "core-api",
                "coalesced_units": sorted(fargate_units.keys()),
                "worker_mode": "sidecar",
            },
            source_reason="b4_soft_conflict",
            seed_ids=["SEED-DECOMP-01", "SEED-COMP-21"],
            priority=1,
            expected_f_n_delta_hourly_usd=delta_hr,
        )
    )
    return True, auto_id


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
    monolith: MonolithProfile | None = None,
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

    billed_fargate_groups: set[str] = set()
    for uid, opt in plan.selected_units.items():
        if opt.extract and opt.compute in ("ecs_fargate", "ecs_express"):
            # V10-OPT-1: Coalesced units sharing service_group incur 1 Fargate task floor instead of N
            group_key = opt.service_group.strip() if opt.service_group and opt.service_group.strip() else uid
            if group_key not in billed_fargate_groups:
                billed_fargate_groups.add(group_key)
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

    lambda_units = [
        (uid, opt) for uid, opt in plan.selected_units.items() if opt.compute in ("lambda_event", "lambda_web")
    ]
    decomp_by_id = {u.unit_id: u for u in decomposition.units} if decomposition else {}
    if lambda_units:
        # V13.2: Account for per-unit compute tier (heavy/cpu_intensive units -> 1024-2560 MiB)
        # instead of hardcoding 1 x 50ms @ 512MB, plus weighted multi-hop fan-out across edges.
        lam_req_price = float(p["lambda_event"]["request_price"])
        lam_gbs_price = float(p["lambda_event"]["arm64_gb_second"])
        edge_weights_tmp = _estimate_edge_trigger_weights(plan, workload=workload, decomposition=decomposition)
        primary_units = [(uid, opt) for uid, opt in lambda_units if opt.routing != "no_external_route"]
        if not primary_units:
            primary_units = [lambda_units[0]]
        heavy_count = sum(
            1
            for uid, _ in primary_units
            if (uid in decomp_by_id and (decomp_by_id[uid].cpu_intensive or decomp_by_id[uid].heavy_dependencies))
        )
        heavy_share = heavy_count / max(len(primary_units), 1)
        avg_mem_gb = 0.5 * (1.0 - heavy_share) + 2.0 * heavy_share
        avg_dur_s = 0.05 * (1.0 - heavy_share) + 0.12 * heavy_share
        v_n += lam_req_price + avg_mem_gb * avg_dur_s * lam_gbs_price

        # Add weighted downstream Lambda invocations (fan-out hops)
        for idx, edge in enumerate(plan.edges):
            w = edge_weights_tmp.get(idx, 0.0)
            if w <= 0.0:
                continue
            callee_opt = plan.selected_units.get(edge.callee)
            if callee_opt and callee_opt.compute in ("lambda_event", "lambda_web"):
                callee_u = decomp_by_id.get(edge.callee)
                c_mem_gb = 1.5 if (callee_u and (callee_u.cpu_intensive or callee_u.heavy_dependencies)) else 0.5
                c_dur_s = 0.10 if (callee_u and (callee_u.cpu_intensive or callee_u.heavy_dependencies)) else 0.05
                v_n += w * (lam_req_price + c_mem_gb * c_dur_s * lam_gbs_price)

    # V13.2: Account for DynamoDB On-Demand RRU/WRU, GSI write amplification, and read/scan amplification
    is_primary_ddb = (
        (monolith is not None and monolith.database.engine_family == "dynamodb")
        or baseline.db_engine.lower() == "dynamodb"
    )
    uses_ddb = (
        any(opt.externalized_state_store == "dynamodb_state" or opt.storage == "dynamodb" for opt in plan.selected_units.values())
        or is_primary_ddb
    )
    ddb_rru_cost = 0.0
    ddb_wru_cost = 0.0
    if uses_ddb:
        ddb_p = p.get("dynamodb") or {"on_demand_wru_per_million": 0.625, "on_demand_rru_per_million": 0.125}
        w_read = 0.0
        w_write = 0.0
        w_browse = 0.0
        if workload is not None:
            for cat in workload.categories:
                cw = float(cat.weight)
                if cat.is_write:
                    w_write += cw
                else:
                    w_read += cw
                    cid_low = cat.category_id.lower()
                    if any(tok in cid_low for tok in ("list", "browse", "search", "catalog", "scan")):
                        w_browse += cw
        if w_read + w_write <= 0.0:
            w_read, w_write = 0.8, 0.2
        # Primary DDB tables typically carry 1-2 GSIs + multi-item reads on browse/list routes
        est_gsi_count = 2.0 if is_primary_ddb else 0.0
        avg_read_rru = 1.0 if is_primary_ddb else 0.5
        browse_extra_rru = 4.0 * w_browse if is_primary_ddb else 0.0
        avg_write_wcu = 1.0
        est_rru_per_req = (w_read * avg_read_rru) + browse_extra_rru
        est_wru_per_req = w_write * (1.0 + est_gsi_count) * avg_write_wcu
        ddb_rru_cost = (est_rru_per_req / 1_000_000.0) * float(ddb_p["on_demand_rru_per_million"])
        ddb_wru_cost = (est_wru_per_req / 1_000_000.0) * float(ddb_p["on_demand_wru_per_million"])
        v_n += ddb_rru_cost + ddb_wru_cost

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
        baseline, calibration, plan, workload=workload, decomposition=decomposition, monolith=monolith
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

    # B-OPT-3: REST API vs HTTP API (3.5x price gap) soft warning + idempotent HTTP fallback candidate
    if plan.entry.entry_kind == "apigw_rest_front":
        has_rest_req, matched_kws = has_rest_only_requirement(plan, monolith)
        if not has_rest_req:
            injected, cid = ensure_http_fallback_candidate(plan)
            msg = (
                "[B-OPT-3] 入口选择了 apigw_rest_front（$3.5/M，为 HTTP API $1.0/M 的 3.5 倍），"
                "但未声明 REST 独有硬刚需（WAF/Usage Plan/VTL/Response Cache/Private API/Schema 校验）；"
                "仅 HS256 Authorizer TTL 或自定义 401/403 文案不构成刚需。"
            )
            if injected:
                msg += f" 已自动保底注入候选 {cid}。"
            soft.append(msg)

    # V7-OPT-1: Out-of-band long routes (>30s seed/admin/batch) should not lock online traffic onto ALB
    oob_long_routes = [
        f"{ep.method} {ep.path} ({ep.estimated_max_duration_s}s)"
        for ep in monolith.endpoints
        if ep.protocol == "http" and ep.out_of_band_ops and ep.estimated_max_duration_s > 30.0
    ]
    if oob_long_routes and plan.entry.entry_kind == "alb_front":
        soft.append(
            f"[V7-OPT-1] 检测到 {len(oob_long_routes)} 条离线/运维长路由 >30s（{oob_long_routes[:5]}），"
            "线上入口无需因运维路由被锁死在 ALB；可在 D-arch 评估 HTTP API 承接线上流量 + 运维路由独立承载。"
        )

    # V10-OPT-1: Detect uncoalesced Fargate over-splitting and inject service coalescing candidate
    coal_injected, coal_cid = ensure_service_coalescing_candidate(monolith, plan, cost_preview)
    distinct_fg = {
        (opt.service_group.strip() if opt.service_group and opt.service_group.strip() else uid)
        for uid, opt in plan.selected_units.items()
        if opt.extract and opt.compute in ("ecs_fargate", "ecs_express")
    }
    if len(distinct_fg) >= 3:
        msg = (
            f"[V10-COALESCE] 检测到 {len(distinct_fg)} 个未凝聚的独立 Fargate 常驻地板；"
            "建议同运行时/同主库的 online-api 共享 service_group（worker 可作 sidecar），避免 N 倍固定成本。"
        )
        if coal_injected:
            msg += f" 已自动保底注入候选 {coal_cid}。"
        soft.append(msg)

    # V7-OPT-2: Ensure a scale-to-zero DB D-arch candidate exists when data layer has fixed hourly cost
    db_injected, db_cid = ensure_scale_to_zero_db_candidate(monolith, plan, cost_preview)
    if db_injected:
        soft.append(
            f"[V7-OPT-2] 数据层当前不随占空比缩零，已自动幂等注入可缩零 DB D-arch 候选 {db_cid} 供 V6-OPT-2 评估。"
        )

    return B4ValidationResult(
        passed=not hard,
        hard_conflicts=hard,
        soft_warnings=soft,
        computed_cost_preview=cost_preview,
    )
