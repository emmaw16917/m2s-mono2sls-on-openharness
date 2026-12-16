from __future__ import annotations

from rsi_mono2esls.engine.b4_validator import validate_b4_global_consistency
from rsi_mono2esls.engine.hard_gate import evaluate_entry_topology, evaluate_unit_candidate, verify_seed_citations
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    ApiEndpointSpec,
    BaselineSpec,
    CalibrationReport,
    CandidateUnit,
    CostStructurePreview,
    DatabaseProfile,
    DecompositionPlan,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    RequestCategorySpec,
    BusinessFlowSpec,
    UnitOptionCandidate,
    UnitRecommendationItem,
    UnitRecommendations,
    WorkloadProfile,
)


def _sample_monolith(**overrides: object) -> MonolithProfile:
    base = dict(
        app_id="immich-like",
        language="nodejs",
        arm64_compatible=True,
        endpoints=[
            ApiEndpointSpec(method="POST", path="/api/assets", max_req_payload_mb=25.0, max_resp_payload_mb=0.1),
            ApiEndpointSpec(method="GET", path="/api/albums", max_req_payload_mb=0.05, max_resp_payload_mb=0.2),
        ],
        database=DatabaseProfile(engine_family="postgresql", extensions=["pgvector"], tables=["assets", "albums"]),
    )
    base.update(overrides)
    return MonolithProfile(**base)  # type: ignore[arg-type]


def _sample_workload() -> WorkloadProfile:
    return WorkloadProfile(
        app_id="immich-like",
        categories=[
            RequestCategorySpec(category_id="upload_asset", weight=0.2, critical_path=True, is_write=True),
            RequestCategorySpec(category_id="list_albums", weight=0.8, critical_path=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="asset_flow", outcome_unit="asset_ingested", request_categories=["upload_asset"])
        ],
    )


def test_hard_gate_catches_c1_c2_i4_and_c5_violations() -> None:
    mono = _sample_monolith(language="python")
    unit_big = CandidateUnit(
        unit_id="asset_upload",
        roles=["online-api"],
        max_req_payload_mb=25.0,
        max_resp_payload_mb=0.2,
        cpu_intensive=True,
        seed_ids=["SEED-DECOMP-02"],
    )

    # 1. Web Functions rejected on Python + CPU intensive
    v_web = evaluate_unit_candidate(mono, unit_big, UnitOptionCandidate(option_id="o1", compute="lambda_web"))
    assert not v_web.passed
    assert any("C1" in msg for msg in v_web.violations)

    # 2. Event Functions rejected on 25 MB synchronous payload (> 6 MB C2) & ALB > 1 MB (I4)
    v_ev = evaluate_unit_candidate(
        mono,
        unit_big,
        UnitOptionCandidate(option_id="o2", compute="lambda_event", routing="alb_target"),
    )
    assert not v_ev.passed
    assert any("6 MB" in msg for msg in v_ev.violations)
    assert any("1 MB" in msg for msg in v_ev.violations)

    # 3. I4: 2 MB response fails ALB -> Lambda even though < 6 MB Event Function limit
    unit_2mb = CandidateUnit(
        unit_id="report_api",
        roles=["online-api"],
        max_req_payload_mb=0.1,
        max_resp_payload_mb=2.0,
        seed_ids=["SEED-DECOMP-02"],
    )
    v_i4 = evaluate_unit_candidate(
        mono,
        unit_2mb,
        UnitOptionCandidate(option_id="o3", compute="lambda_event", routing="alb_target"),
    )
    assert not v_i4.passed
    assert any("I4" in msg for msg in v_i4.violations)

    # 4. C5: pgvector disqualifies Aurora DSQL in D-arch
    v_dsql = evaluate_unit_candidate(
        mono,
        unit_2mb,
        UnitOptionCandidate(option_id="o4", compute="ecs_fargate", routing="alb_target"),
        proposed_db_replacement="dsql",
    )
    assert not v_dsql.passed
    assert any("pgvector" in msg for msg in v_dsql.violations)


def test_entry_gate_and_b4_global_consistency_and_seed_traceability() -> None:
    reg = SeedRegistry.load()
    mono = _sample_monolith()
    wl = _sample_workload()

    u_upload = CandidateUnit(
        unit_id="upload_svc",
        roles=["online-api"],
        tables=["assets"],
        max_req_payload_mb=25.0,
        seed_ids=["SEED-DECOMP-02"],
    )
    u_album = CandidateUnit(
        unit_id="album_svc",
        roles=["online-api"],
        tables=["albums"],
        max_req_payload_mb=0.05,
        max_resp_payload_mb=0.2,
        seed_ids=["SEED-DECOMP-02"],
    )
    b1 = DecompositionPlan(units=[u_upload, u_album])

    # API Gateway in front MUST fail when 25 MB upload endpoint exists (> 10 MB hard limit)
    bad_entry = EntryTopologyPlan(entry_kind="apigw_http_front", seed_ids=["SEED-ENTRY-05"], rationale="try apigw")
    opts = {
        "upload_svc": UnitOptionCandidate(
            option_id="u1", compute="ecs_fargate", routing="alb_target", seed_ids=["SEED-COMP-10"]
        ),
        "album_svc": UnitOptionCandidate(
            option_id="a1", compute="lambda_event", routing="alb_target", rds_proxy=True, seed_ids=["SEED-COMP-02"]
        ),
    }
    eg = evaluate_entry_topology(mono, wl, bad_entry, {"upload_svc": u_upload, "album_svc": u_album}, opts)
    assert not eg.passed
    assert any("10 MB" in m for m in eg.violations)

    # Missing/fake Seed ID must fail O7 L1 traceability
    fake_recs = UnitRecommendations(
        items=[
            UnitRecommendationItem(
                unit_id="album_svc",
                top_k=[UnitOptionCandidate(option_id="bad", seed_ids=["SEED-FAKE-999"])],
            )
        ]
    )
    assert not verify_seed_citations(reg, recommendations=fake_recs).passed

    # Valid ALB-front hybrid plan passes B4 5-class check
    good_entry = EntryTopologyPlan(entry_kind="alb_front", seed_ids=["SEED-ENTRY-02", "SEED-ENTRY-03"], rationale="ALB front")
    base = BaselineSpec(instance_type="m7g.large", db_instance_class="db.r6g.large")
    cal = CalibrationReport(
        slope_u_per_rps=0.5,
        intercept_u_pct=2.0,
        r_max_rps=180.0,
        load_points_rps={"L0": 0.0, "L1": 6.0, "L2": 36.0, "L3": 96.0, "L4": 136.0, "L5": 176.0},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.3641,
    )
    plan = MigrationPlan(
        app_id="immich-like",
        selected_scenario="bursty",
        entry=good_entry,
        selected_units=opts,
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.3641,
            f_n_hourly_usd=0.3484,
            v_n_per_req_est_usd=0.000001,
            predicted_advantage_regime="low_and_bursty",
        ),
    )
    b4_res = validate_b4_global_consistency(mono, wl, base, cal, b1, plan, reg)
    assert b4_res.passed, f"Unexpected hard conflicts: {b4_res.hard_conflicts}"
