"""Pydantic v2 file-contract schemas for Stages A-E and the O6 ledger."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

ComputeForm = Literal[
    "lambda_event",
    "lambda_web",
    "ecs_fargate",
    "ecs_express",
    "ec2",
    "monolith_retained",
]

TechRole = Literal["online-api", "async-worker", "scheduled-job", "internal-service"]

GranularityChoice = Literal["retain_monolith", "migrate_whole", "split_sync_async", "split_by_endpoint"]

RoutingMode = Literal["apigw_integration", "alb_target", "monolith_internal", "no_external_route"]

InteractionKind = Literal[
    "sync-http",
    "sync-sdk",
    "sqs",
    "sns",
    "eventbridge",
    "s3-event",
    "scheduler",
    "step-functions",
    "lambda-durable",
    "realtime-push",
]

EntryKind = Literal["alb_front", "apigw_http_front", "apigw_rest_front", "web_function_direct", "appsync_graphql"]

TierLabel = Literal["preferred", "alternative", "cautious", "tied_needs_measurement"]


# --------------------------------------------------------------------------- Stage A

class ApiEndpointSpec(BaseModel):
    method: str
    path: str
    max_req_payload_mb: float = 0.1
    max_resp_payload_mb: float = 0.5
    streaming: bool = False
    protocol: Literal["http", "websocket", "socketio", "sse", "graphql"] = "http"
    auth_required: bool = True
    estimated_max_duration_s: float = 5.0
    out_of_band_ops: bool = False  # V7-OPT-1: True for offline seed/admin/batch routes excluded from online mix


class DatabaseProfile(BaseModel):
    engine_family: Literal["postgresql", "mysql", "mongodb", "dynamodb", "sqlite", "none"] = "postgresql"
    engine_version: str = "16"
    extensions: list[str] = Field(default_factory=list)  # e.g. ["pgvector", "postgis"]
    uses_stored_procs_or_triggers: bool = False
    cross_table_transactions: list[list[str]] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)


class MonolithProfile(BaseModel):
    """A1 deliverable: storage/monolith_profile.json."""

    app_id: str
    language: Literal["nodejs", "python", "java", "go", "dotnet", "ruby", "php", "rust", "other"] = "nodejs"
    runtime_version: str = "nodejs24.x"
    framework: str = "express"
    arm64_compatible: bool = True
    cpu_intensive: bool = False
    official_min_memory_gb: float = 1.0
    measured_idle_memory_gb: float = 0.5
    init_startup_s: float = 2.0
    unpacked_bundle_mb: float = 50.0
    max_tmp_mb: float = 64.0
    heavy_os_binaries: list[str] = Field(default_factory=list)
    in_process_state: list[str] = Field(default_factory=list)
    auth_mechanism: Literal["stateless_jwt", "api_key", "stateful_session_cookie", "monolith_coupled", "none"] = "stateless_jwt"
    endpoints: list[ApiEndpointSpec] = Field(default_factory=list)
    database: DatabaseProfile = Field(default_factory=DatabaseProfile)


class RequestCategorySpec(BaseModel):
    category_id: str
    description: str = ""
    endpoints: list[str] = Field(default_factory=list)
    weight: float = Field(gt=0.0, le=1.0)
    critical_path: bool = True
    is_write: bool = False
    is_async: bool = False
    async_kind: Literal["monolith_async", "eventual_decouplable"] | None = Field(
        default=None,
        description=(
            "V11: 'monolith_async' when the monolith itself uses a background worker/queue/fire-and-forget task; "
            "'eventual_decouplable' when synchronous in the monolith but eligible for SQS/EventBridge decoupling in Serverless."
        ),
    )
    avg_payload_kb: float = 4.0


class BusinessFlowSpec(BaseModel):
    flow_id: str
    outcome_unit: str
    request_categories: list[str] = Field(default_factory=list)
    outcomes_per_request_mix: float = Field(default=1.0, gt=0.0)
    has_async_completion: bool = False
    t_func_override_s: float | None = None


class AsyncCanarySpec(BaseModel):
    """V2-OPT-2 / V6-OPT-1: Declarative single-hop async edge contract for low-rate C4-compliant Canary probing."""

    canary_id: str
    category_id: str
    description: str = ""
    trigger_method: str = "POST"
    trigger_path: str
    trigger_headers: dict[str, str] = Field(default_factory=dict)
    trigger_body: Any = None
    extract_id_path: str = ""
    poll_method: str = "GET"
    poll_path_template: str
    poll_headers: dict[str, str] = Field(default_factory=dict)
    expect_status: int = 200
    expect_json_path: str = ""
    expect_json_equals: Any = None
    expect_json_contains_id: bool = False
    expect_numeric_delta: bool = False
    poll_interval_ms: int = Field(default=75, ge=25, le=2000)
    timeout_s: float = Field(default=60.0, gt=0.0)
    canary_rps: float = Field(default=1.0, gt=0.0, le=5.0)
    trigger_pool: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Per-trigger fixture pool for stateful one-shot async edges. Each item may provide template vars "
            "(e.g. {'order_id': 'ord-1'} substituted into {order_id}/{{order_id}} in trigger_path/poll_path_template/body) "
            "or explicit overrides ('trigger_path', 'trigger_body', 'trigger_headers', 'poll_path_template', 'poll_headers', "
            "'expect_json_equals', 'id'). Each trigger consumes one distinct item and trigger count is capped at len(trigger_pool)."
        ),
    )
    max_triggers: int | None = Field(
        default=None,
        ge=1,
        description="Optional cap on total triggers fired for this canary within a single load window.",
    )
    bounded_view_capacity: int | None = Field(
        default=None,
        ge=1,
        description=(
            "V8-OPT-1: Optional capacity of a shared bounded list/Top-K poll target (e.g. 20 for Top-20 bestseller). "
            "Prefer point lookup by extracted ID; if polling a bounded view, keep total canary_rps <= 0.5."
        ),
    )
    requires_external_network: bool = Field(
        default=False,
        description=(
            "V10.2: True if completing this async canary requires public internet / external scraping (e.g. Chromium or favicon fetch). "
            "Under full_async, at least one canary must be deterministic and internal (requires_external_network=False)."
        ),
    )
    async_kind: Literal["monolith_async", "eventual_decouplable"] | None = Field(
        default=None,
        description="V11: Distinguishes true monolith background async edges from synchronous writes eligible for Serverless async decoupling.",
    )

    @model_validator(mode="after")
    def _validate_poll_expectations(self) -> "AsyncCanarySpec":
        active_modes = sum(
            [
                self.expect_json_equals is not None,
                bool(self.expect_json_contains_id),
                bool(self.expect_numeric_delta),
            ]
        )
        if active_modes > 1:
            raise ValueError(
                f"AsyncCanarySpec '{self.canary_id}': expect_json_equals, expect_json_contains_id, "
                "and expect_numeric_delta are mutually exclusive (enable at most one)."
            )
        pool_has_ids = bool(self.trigger_pool) and all(
            isinstance(item, dict) and any(k in item for k in ("id", "extracted_id", "order_id"))
            for item in self.trigger_pool
        )
        if self.expect_json_contains_id and not self.extract_id_path.strip() and not pool_has_ids:
            raise ValueError(
                f"AsyncCanarySpec '{self.canary_id}': expect_json_contains_id=True requires non-empty "
                "extract_id_path (or trigger_pool entries supplying id/extracted_id/order_id)."
            )
        if "{id}" in self.poll_path_template and not self.extract_id_path.strip() and not pool_has_ids:
            raise ValueError(
                f"AsyncCanarySpec '{self.canary_id}': poll_path_template contains '{{id}}' which requires "
                "non-empty extract_id_path (or trigger_pool entries supplying id)."
            )
        return self


class WorkloadProfile(BaseModel):
    """A2 deliverable: storage/workload_profile.json."""

    app_id: str
    mix_source: Literal["official_suite", "peer_benchmark", "synthesized_core_flow"] = "official_suite"
    mix_citation: str = ""
    frozen: bool = True
    reference_traffic_pattern: Literal["steady", "bursty"] = "bursty"
    data_grows_with_load: bool = False
    reset_strategy: Literal["snapshot_restore", "cleanup_hook", "annotated_delta"] = "snapshot_restore"
    categories: list[RequestCategorySpec]
    business_flows: list[BusinessFlowSpec]
    async_canary_specs: list[AsyncCanarySpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_weights(self) -> "WorkloadProfile":
        total = sum(c.weight for c in self.categories)
        if abs(total - 1.0) > 1e-4:
            raise ValueError(f"Request category weights must sum to 1.0 (got {total:.6f})")
        return self


class BaselineSpec(BaseModel):
    """A3 deliverable: storage/baseline_spec.json."""

    region: str = "us-east-1"
    primary_az: str = "us-east-1a"
    secondary_subnet_az: str = "us-east-1b"
    instance_type: str = "m7g.large"
    instance_vcpu: int = 2
    instance_memory_gb: float = 8.0
    arm64_used: bool = True
    arm64_diff_note: str = ""
    db_engine: str = "aurora-postgresql"
    db_instance_class: str = "db.r6g.large"
    asg_min_capacity: int = 1
    asg_target_utilization_pct: float = 70.0
    app_log_level: str = "INFO"
    app_concurrency_config: dict[str, Any] = Field(default_factory=dict)
    db_rightsize_status: Literal["initial", "verified_right_sized", "db_bound", "unchanged"] = "initial"
    background_worker_mode: Literal[
        "in_process",
        "external_queue",
        "db_leader_lock",
        "disabled_sync_only",
        "none",
    ] = Field(
        default="none",
        description=(
            "V10.2: How M-asg runs background/async workers. Prefer db_leader_lock (e.g. PG advisory lock, $0 extra F_m) "
            "when native queue is local/file-based; use external_queue when app natively uses an external broker or single-leader bottlenecks. "
            "disabled_sync_only is forbidden under full_async."
        ),
    )
    background_worker_note: str = ""


class CategorySloEntry(BaseModel):
    category_id: str
    critical_path: bool
    ref_p99_ms: float
    max_allowed_p99_ms: float
    max_error_rate: float = 0.001
    is_async: bool = False
    ref_async_s: float | None = None
    max_allowed_async_s: float | None = None
    min_async_completion_rate: float = 0.95


class CalibrationReport(BaseModel):
    """A4 deliverable: storage/calibration_report.json."""

    bottleneck_resource: Literal[
        "cpu", "disk_io", "network_io", "memory", "database_truncated", "concurrency_or_lock_capped"
    ] = "cpu"
    memory_headroom_ok: bool = True
    min_observed_memory_headroom: float = 0.45
    db_saturated_early: bool = False
    slope_u_per_rps: float
    intercept_u_pct: float
    r_squared: float = 0.99
    r_max_rps: float
    load_points_rps: dict[str, float]  # L0..L6_20x
    steady_slos_by_point: dict[str, list[CategorySloEntry]]
    burst_slos_anchored_l4: list[CategorySloEntry]
    monolith_hourly_fixed_cost_usd: float
    monolith_per_request_var_cost_usd: float = 0.0
    degraded_anchor_overrides: dict[str, Any] = Field(default_factory=dict)
    # V10-STAGE-A optional diagnostic & provenance fields (backward compatible defaults)
    calibration_mode: Literal["slo_relative", "utilization_fit"] = "utilization_fit"
    concurrency_config: dict[str, Any] = Field(default_factory=dict)
    bottleneck_util_at_rmax_pct: float | None = None
    db_cpu_at_rmax_pct: float | None = None
    early_wall_detected: bool = False
    early_wall_reason: str = ""
    db_rightsize_recommendation: dict[str, Any] = Field(default_factory=dict)
    load_point_derivation: str = ""


# --------------------------------------------------------------------------- Stage B

class CandidateUnit(BaseModel):
    unit_id: str
    roles: list[TechRole]
    routes: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    modules: list[str] = Field(default_factory=list)
    has_independent_state: bool = False
    heavy_dependencies: list[str] = Field(default_factory=list)
    cpu_intensive: bool = False
    max_req_payload_mb: float = 0.1
    max_resp_payload_mb: float = 0.5
    max_duration_s: float = 5.0
    requires_persistent_ws: bool = False
    requires_private_inbound_only: bool = False
    periodic_jobs: list[str] = Field(default_factory=list)
    polling_loops: list[str] = Field(default_factory=list)
    seed_ids: list[str] = Field(default_factory=list)
    rationale: str = ""


class DependencyEdge(BaseModel):
    caller: str
    callee: str
    transactional: bool = False
    interaction: InteractionKind = "sync-http"
    origin: Literal["unit", "monolith"] = "unit"


class DecompositionPlan(BaseModel):
    """B1 deliverable: storage/b1_units.json."""

    units: list[CandidateUnit]
    edges: list[DependencyEdge] = Field(default_factory=list)
    embedded_shared_libs: list[str] = Field(default_factory=list)
    cross_cutting_concerns: dict[str, str] = Field(default_factory=dict)


class UnitOptionCandidate(BaseModel):
    option_id: str
    extract: bool = True
    granularity: GranularityChoice = "migrate_whole"
    compute: ComputeForm = "lambda_event"
    routing: RoutingMode = "apigw_integration"
    interactions_out: list[InteractionKind] = Field(default_factory=list)
    rds_proxy: bool = False
    storage: Literal["s3", "efs", "lambda_tmp", "ebs", "none"] = "none"
    externalized_state_store: Literal["primary_db", "elasticache", "dynamodb_state", "none"] = "none"
    service_group: str | None = Field(
        default=None,
        description=(
            "V10-OPT-1: Optional shared deployment/runtime service group (e.g. 'core-api'). "
            "Same-runtime/same-DB Fargate units sharing a service_group deploy as 1 container service "
            "(optional sidecar worker) and incur 1 Fargate task floor instead of N."
        ),
    )
    tier: TierLabel = "preferred"
    rank: int = 1
    seed_ids: list[str] = Field(default_factory=list)
    rationale: str = ""


class EliminatedOptionRecord(BaseModel):
    option_summary: str
    violations: list[str]


class UnitRecommendationItem(BaseModel):
    unit_id: str
    top_k: list[UnitOptionCandidate]
    eliminated_by_hard_gate: list[EliminatedOptionRecord] = Field(default_factory=list)
    d_arch_data_candidates: list[str] = Field(default_factory=list)  # e.g. ["dynamodb", "aurora_serverless_v2", "dsql"]


class UnitRecommendations(BaseModel):
    """B2 deliverable: storage/b2_recommendations.json."""

    items: list[UnitRecommendationItem]


class EntryTopologyPlan(BaseModel):
    """B3 deliverable: storage/b3_entry.json."""

    entry_kind: EntryKind
    vpc_private_subnets: bool = True
    primary_az_集中: bool = True
    s3_dynamodb_gateway_endpoints: bool = True
    nat_gateway_enabled: bool = False
    auth_carrier: Literal[
        "gateway_authorizer",
        "embedded_jwt_verifier",
        "externalized_session_store",
        "monolith_internal_trigger",
        "none",
    ] = "embedded_jwt_verifier"
    seed_ids: list[str]
    rationale: str
    eliminated_entries: list[EliminatedOptionRecord] = Field(default_factory=list)


class DArchCandidateSpec(BaseModel):
    variant_id: str  # e.g. "v1", "v2"
    axis: Literal["compute_interaction_entry", "h5_data_layer"]
    description: str
    target_units: list[str] = Field(default_factory=list)
    replacement_summary: dict[str, Any] = Field(default_factory=dict)
    source_reason: Literal[
        "o8_secondary_scenario",
        "b2_tied_candidate",
        "b4_soft_conflict",
        "h5_data_candidate",
        "d_arch_compose",
    ]
    seed_ids: list[str] = Field(default_factory=list)
    priority: int = Field(default=99, ge=1)  # 1 = highest priority (B-OPT-1)
    depends_on_variant: str | None = None    # causal prerequisite variant_id (e.g. v2 depends on v4)
    expected_f_n_delta_hourly_usd: float | None = None
    conflicts_with: list[str] = Field(
        default_factory=list,
        description="V10.3: Optional variant_ids that cannot be orthogonally composed with this candidate (e.g. two mutually exclusive DB engines).",
    )


class CostStructurePreview(BaseModel):
    f_m_hourly_usd: float
    f_n_hourly_usd: float
    v_m_per_req_usd: float = 0.0
    v_n_per_req_est_usd: float
    fixed_cost_warning: bool = False
    predicted_advantage_regime: Literal["low_and_bursty", "all_regimes", "high_steady_only", "none_warning"]
    data_layer_scales_to_zero: bool = True
    h_breakeven_hours_per_day: float | None = None
    burst_inflection_feasible: bool | None = None
    notes: str = ""


class MigrationPlan(BaseModel):
    """B4 deliverable: storage/migration_plan.json."""

    app_id: str
    selected_scenario: Literal["steady", "bursty"]
    entry: EntryTopologyPlan
    selected_units: dict[str, UnitOptionCandidate]  # unit_id -> chosen candidate
    edges: list[DependencyEdge] = Field(default_factory=list)
    conflict_resolutions: list[dict[str, Any]] = Field(default_factory=list)
    cost_preview: CostStructurePreview
    d_arch_candidates: list[DArchCandidateSpec] = Field(default_factory=list)


# --------------------------------------------------------------------------- V13 Factorized DSE

DesignAxis = Literal["entry", "compute", "network", "data_layer", "async"]


class DesignSpaceOption(BaseModel):
    """One component/axis option card emitted by Stage B for D-stage factorized recomposition."""

    option_id: str
    axis: DesignAxis
    summary: str
    applicable_regime: Literal["idle_bursty", "steady_high", "all"] = "all"
    expected_f_n_delta_hourly_usd: float = 0.0
    expected_v_n_delta_per_req_usd: float = 0.0
    requires: list[str] = Field(default_factory=list)
    requires_any: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    shared_delta_group: str | None = None
    shared_delta_hourly_usd: float | None = None
    seed_ids: list[str] = Field(default_factory=list)
    rationale: str = ""
    is_baseline_v0: bool = False
    overrides: dict[str, Any] = Field(default_factory=dict)


class DesignSpaceTable(BaseModel):
    """Required Stage B4 deliverable (V13.1): storage/design_space.json (5 orthogonal axes)."""

    app_id: str
    base_variant_id: str = "v0"
    options: list[DesignSpaceOption] = Field(default_factory=list)


# --------------------------------------------------------------------------- Stage D & E

class CategoryMetricResult(BaseModel):
    category_id: str
    p50_ms: float
    p95_ms: float
    p99_ms: float
    p99_warm_ms: float | None = None
    p99_cold_ms: float | None = None
    cold_start_rate: float | None = None
    dominant_tail_cause: Literal["cold_start", "warm_execution", "mixed", "within_budget"] | None = None
    error_rate: float
    throughput_rps: float
    async_completion_p50_s: float | None = None
    async_completion_p95_s: float | None = None
    async_completion_p99_s: float | None = None
    async_completion_rate: float | None = None
    slo_passed: bool = True
    slo_status: Literal["pass", "fail", "inconclusive"] = "pass"
    sample_count: int | None = None
    insufficient_samples: bool = False
    slo_ratio: float | None = None


class DiagnosticEvalReport(BaseModel):
    """E_INIT / D_LOCAL checkpoint: eval/variants/<variant>-<stage>.json."""

    variant_id: str          # "v0", "v1", "v2"
    stage_tag: str           # "init", "round-1", ..., "tuned"
    c3_passed: bool = True
    all_slo_passed: bool
    bottleneck_category: str
    bottleneck_p99_ms: float
    target_unit_outcome_cost_usd: float
    outcome_denominator: str = "completed_and_settled_order"
    fixed_hourly_cost_usd: float | None = None
    diagnostic_point: str | None = Field(
        default=None,
        description="MUST be an exact canonical load-point key present in `points` (e.g. 'L4', 'L1', 'BURST'); never free text.",
    )
    window_hygiene: str | None = None
    points: dict[str, list[CategoryMetricResult]] = Field(default_factory=dict)
    component_attribution: dict[str, Any] = Field(default_factory=dict)


class O6CaseNote(BaseModel):
    """Single-application empirical record in ledger/o6_case_notes.jsonl."""

    note_id: str
    app_id: str
    source_stage: Literal["C3_rollback", "D_local", "D_arch_comparison", "E5_final"]
    baseline_variant: str
    compared_variant: str
    related_seed_ids: list[str]
    direction: Literal["confirms_seed", "contradicts_seed", "refines_threshold", "exposes_hidden_constraint"]
    slo_delta_summary: str
    unit_cost_delta_pct: float
    q36_root_cause: str
    proposed_note: str
    timestamp: str = ""
