"""Deterministic machine-executable Hard Constraint Gate (O2 Layer 1 & O7 L1).

Enforces H1-H10, C1-C7, I2, I4 (ALB->Lambda 1 MB hard limit), C5 (Aurora DSQL
disqualification when PostgreSQL extensions or stored procs/triggers exist),
and 100% Seed ID citation traceability across Stage B recommendations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    CandidateUnit,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    UnitOptionCandidate,
    UnitRecommendations,
    WorkloadProfile,
)

ALLOWED_COMPUTE_H4 = {
    "lambda_event",
    "lambda_web",
    "ecs_fargate",
    "ecs_express",
    "ec2",
    "monolith_retained",
}

FORBIDDEN_COMPUTE_KEYWORDS = {"eks", "batch", "app_runner", "apprunner", "microvm", "managed_instances", "lightsail"}


@dataclass
class GateVerdict:
    passed: bool
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "violations": list(self.violations)}


def evaluate_unit_candidate(
    monolith: MonolithProfile,
    unit: CandidateUnit,
    candidate: UnitOptionCandidate,
    proposed_db_replacement: str | None = None,
) -> GateVerdict:
    """Deterministic hard-constraint check for one unit option candidate."""
    v: list[str] = []

    # H4: Compute candidate set
    if candidate.compute not in ALLOWED_COMPUTE_H4 or candidate.compute.lower() in FORBIDDEN_COMPUTE_KEYWORDS:
        v.append(f"[H4] 计算形态 {candidate.compute!r} 不在允许集合 {sorted(ALLOWED_COMPUTE_H4)} 内")

    # Consistency between extract flag and compute form
    if not candidate.extract and candidate.compute != "monolith_retained":
        v.append("[O1] extract=False 时 compute 必须为 'monolith_retained'")
    if candidate.extract and candidate.compute == "monolith_retained":
        v.append("[O1] extract=True 时 compute 不能为 'monolith_retained'")

    # C1: Lambda Web Functions constraints
    if candidate.compute == "lambda_web":
        if monolith.language != "nodejs":
            v.append(f"[C1] Web Functions 生产环境仅支持 Node.js + Arm64，当前语言为 {monolith.language!r}")
        if not monolith.arm64_compatible:
            v.append("[C1] Web Functions 强制要求 Arm64，但单体标记为不兼容 Arm64")
        if unit.cpu_intensive:
            v.append("[C1] Web Functions 为单线程 Node 事件循环且固定 2vCPU/2GB，禁止承载 CPU 密集同步计算")
        if monolith.official_min_memory_gb > 2.0 or monolith.measured_idle_memory_gb > 1.6:
            v.append("[C1] Web Functions 执行环境固定 2 GB 内存上限，应用内存需求超限")
        if monolith.init_startup_s > 10.0:
            v.append(f"[C1] Web Functions 初始化超时严格 10s，实测启动需 {monolith.init_startup_s}s")
        if monolith.unpacked_bundle_mb > 512.0 or monolith.max_tmp_mb > 512.0:
            v.append("[C1] Web Functions 解压包体与 /tmp 上限均为 512 MB，当前超限")
        if unit.max_duration_s > 900.0:
            v.append(f"[C1/C3] Web Functions 请求超时上限 900s，单位最大耗时 {unit.max_duration_s}s")
        if unit.requires_persistent_ws:
            v.append("[C1] Web Functions 仅支持半双工 HTTP/1.1，不支持 WebSocket 长连接")
        if unit.requires_private_inbound_only:
            v.append("[C1] Web Functions 仅提供公网端点、无 PrivateLink，不能用于纯 VPC 私有入站单位")
        if unit.roles and all(r in ("async-worker", "scheduled-job") for r in unit.roles):
            v.append("[C1] Web Functions 仅面向 HTTP 请求，不用于纯异步队列/定时任务")

    # C2 & C3: Lambda Event Functions constraints
    if candidate.compute == "lambda_event":
        if unit.max_duration_s > 1800.0:
            v.append(f"[C3] Lambda Event Functions 单次超时上限 1800s (30min)，当前 {unit.max_duration_s}s")
        is_sync_routed = candidate.routing in ("apigw_integration", "alb_target")
        if is_sync_routed and unit.max_req_payload_mb > 6.0:
            v.append(f"[C2/H3] Event Functions 同步请求载荷硬上限 6 MB，当前 {unit.max_req_payload_mb} MB（且 H3 禁改预签名直传）")
        if candidate.routing == "alb_target" and (unit.max_req_payload_mb > 1.0 or unit.max_resp_payload_mb > 1.0):
            v.append(
                f"[I4/C2] ALB -> Lambda 目标组请求与响应硬上限均为 1 MB，当前 req={unit.max_req_payload_mb} MB / resp={unit.max_resp_payload_mb} MB"
            )
        if unit.requires_persistent_ws and "realtime-push" not in candidate.interactions_out:
            v.append("[C1] Event Functions 不能在计算层直接持有持久 WebSocket 连接（须走 API GW WebSocket API 或换常驻容器）")

    # Storage /tmp constraint
    if candidate.storage == "lambda_tmp":
        if candidate.compute not in ("lambda_event", "lambda_web"):
            v.append("[O1] 非 Lambda 计算形态不能选 'lambda_tmp' 存储")
        if candidate.compute == "lambda_web" and monolith.max_tmp_mb > 512.0:
            v.append("[C1] Web Functions /tmp 硬上限 512 MB")
        if candidate.compute == "lambda_event" and monolith.max_tmp_mb > 10240.0:
            v.append("[C2] Event Functions /tmp 硬上限 10,240 MB (10 GB)")

    # C5 / H5: Database replacement hard constraint (for D-arch validation)
    if proposed_db_replacement == "dsql":
        if monolith.database.engine_family != "postgresql":
            v.append(f"[C5] Aurora DSQL 仅兼容 PostgreSQL 族，当前引擎为 {monolith.database.engine_family!r}")
        if monolith.database.extensions:
            v.append(f"[C5] 单体使用了 PostgreSQL 扩展 {monolith.database.extensions}，禁止使用 Aurora DSQL")
        if monolith.database.uses_stored_procs_or_triggers:
            v.append("[C5] 单体使用了存储过程或触发器，禁止使用 Aurora DSQL")

    return GateVerdict(passed=not v, violations=v)


def evaluate_entry_topology(
    monolith: MonolithProfile,
    workload: WorkloadProfile,
    entry: EntryTopologyPlan,
    units_by_id: dict[str, CandidateUnit],
    chosen_options: dict[str, UnitOptionCandidate],
) -> GateVerdict:
    """Deterministic hard-constraint check for workload-level entry topology (H1, H3, H7, I1, I2, I4)."""
    v: list[str] = []

    max_req_mb = max([ep.max_req_payload_mb for ep in monolith.endpoints] or [0.0])
    has_socketio = any(ep.protocol == "socketio" for ep in monolith.endpoints)
    has_graphql = any(ep.protocol == "graphql" for ep in monolith.endpoints)
    # V7-OPT-1: Separate online sync routes from offline/ops/seed long routes (>30s)
    online_sync_s = [
        ep.estimated_max_duration_s
        for ep in monolith.endpoints
        if ep.protocol == "http" and not ep.out_of_band_ops
    ]
    max_sync_s = max(online_sync_s or [0.0])

    if entry.entry_kind == "appsync_graphql" and not has_graphql:
        v.append("[B2/B3] 单体原始对外契约并非 GraphQL，按 H3 禁止将入口改为 AppSync")

    if entry.entry_kind in ("apigw_http_front", "apigw_rest_front"):
        if max_req_mb > 10.0:
            v.append(f"[C2/B3] 存在 > 10 MB 同步请求载荷 ({max_req_mb} MB)，API Gateway 硬上限 10 MB，必须选 ALB 在前")
        if has_socketio:
            v.append("[H3/B3] 存在 Socket.IO/粘性 WebSocket 协议，API Gateway 不支持，必须选 ALB 在前")
        if max_sync_s > 30.0:
            v.append(f"[B3] 存在 > 30s 线上同步 HTTP 请求 ({max_sync_s}s)，超出 API Gateway 集成超时上限")

    if entry.entry_kind == "alb_front":
        for uid, opt in chosen_options.items():
            unit = units_by_id.get(uid)
            if not unit:
                continue
            if opt.routing == "alb_target" and opt.compute == "lambda_event":
                if unit.max_req_payload_mb > 1.0 or unit.max_resp_payload_mb > 1.0:
                    v.append(
                        f"[I4] 单位 {uid} 走 ALB -> Lambda 目标组，但载荷 ({unit.max_req_payload_mb}/{unit.max_resp_payload_mb} MB) 超 1 MB 硬上限"
                    )
            if opt.routing == "alb_target" and opt.compute == "lambda_web":
                v.append(f"[C1] 单位 {uid} 选了 Lambda Web Functions（仅独立公网端点、无 PrivateLink/ALB 目标组集成）")

    if entry.entry_kind == "web_function_direct":
        extracted = [opt for opt in chosen_options.values() if opt.extract]
        retained = [opt for opt in chosen_options.values() if not opt.extract]
        externally_routed = [opt for opt in extracted if opt.routing != "no_external_route"]
        if retained or len(externally_routed) != 1 or externally_routed[0].compute != "lambda_web":
            v.append("[H3/B3] web_function_direct 仅适用于无留存单体且对外同步流量由单一 Lambda Web Function 承载的拓扑")

    if not entry.primary_az_集中:
        v.append("[H1] 必须遵循主 AZ 集中放置原则以规避非必要跨 AZ 流量费与延迟抖动")

    # H7 authentication carrier check
    if monolith.auth_mechanism == "stateful_session_cookie" and entry.auth_carrier in ("embedded_jwt_verifier", "none"):
        v.append("[H7] 单体采用有状态 Session/Cookie 认证，拆出后必须外置共享 Session 存储或由单体内部触发，不能降级为无状态/无鉴权")

    return GateVerdict(passed=not v, violations=v)


import re

_SEED_TOKEN_RE = re.compile(r"\bSEED-[A-Z]+-\d+\b")


def verify_seed_citations(
    registry: SeedRegistry,
    recommendations: UnitRecommendations | None = None,
    plan: MigrationPlan | None = None,
) -> GateVerdict:
    """Enforce O2 / O7 L1: 100% of recommendations and decisions (structured + prose) must cite valid Seed IDs."""
    valid = registry.valid_ids()
    v: list[str] = []

    def _check_ids(context_label: str, ids: list[str]) -> None:
        if not ids:
            v.append(f"[O2/O7-L1] {context_label} 未引用任何 Seed ID（要求 100% 显式溯源）")
            return
        unknown = [sid for sid in ids if sid not in valid]
        if unknown:
            v.append(f"[O2/O7-L1] {context_label} 引用了不存在的 Seed ID: {unknown}")

    def _check_prose(context_label: str, text: str | None) -> None:
        if not text:
            return
        found = list(dict.fromkeys(_SEED_TOKEN_RE.findall(str(text))))
        unknown = [sid for sid in found if sid not in valid]
        if unknown:
            v.append(f"[O2/O7-L1] {context_label} 散文引用了不存在的 Seed ID: {unknown}")

    if recommendations is not None:
        for item in recommendations.items:
            if not item.top_k:
                v.append(f"[B2] 单位 {item.unit_id} 的 Top-k 候选为空")
            for cand in item.top_k:
                _check_ids(f"B2 单位 {item.unit_id} 候选 {cand.option_id}", cand.seed_ids)
                _check_prose(f"B2 单位 {item.unit_id} 候选 {cand.option_id}", getattr(cand, "rationale", None))

    if plan is not None:
        _check_ids("B3 入口拓扑决策", plan.entry.seed_ids)
        _check_prose("B3 入口拓扑决策", plan.entry.rationale)
        for uid, cand in plan.selected_units.items():
            _check_ids(f"B4 选定单位 {uid} ({cand.option_id})", cand.seed_ids)
            _check_prose(f"B4 选定单位 {uid} ({cand.option_id})", getattr(cand, "rationale", None))
        for d_cand in plan.d_arch_candidates:
            _check_ids(f"B4 d_arch_candidate {d_cand.variant_id}", d_cand.seed_ids)
            _check_prose(f"B4 d_arch_candidate {d_cand.variant_id}", getattr(d_cand, "description", None))
        for idx, cr in enumerate(plan.conflict_resolutions or []):
            _check_prose(f"B4 conflict_resolutions[{idx}]", str(cr))

    return GateVerdict(passed=not v, violations=v)
