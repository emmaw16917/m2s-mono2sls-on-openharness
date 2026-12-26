"""Unit tests for V10-OPT-1 (service coalescing), V10-OPT-2 (early branching), V10-OPT-3 (isolated parallel D-arch)."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.coord.checks import resolve_check
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.engine.b4_validator import (
    ensure_scale_to_zero_db_candidate,
    ensure_service_coalescing_candidate,
    estimate_first_order_cost,
)
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    CandidateUnit,
    CostStructurePreview,
    DArchCandidateSpec,
    DatabaseProfile,
    DecompositionPlan,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    UnitOptionCandidate,
)


def _sample_inputs(service_group: str | None = None, engine_family: str = "sqlite"):
    mono = MonolithProfile(
        app_id="linkding",
        language="python",
        framework="django",
        database=DatabaseProfile(engine_family=engine_family, extensions=["sqlite_icu"] if engine_family == "sqlite" else []),
    )
    base = BaselineSpec(db_engine="rds-postgresql", db_instance_class="db.r6g.large", instance_type="m7g.large")
    cal = CalibrationReport(
        slope_u_per_rps=0.67,
        intercept_u_pct=3.6,
        r_max_rps=26.0,
        load_points_rps={"L0": 0.0, "L1": 2.0, "L4": 98.0},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.3663,
    )
    units = {}
    decomp_units = []
    for uid in ("u-bookmarks", "u-account", "u-bundles", "u-assets"):
        decomp_units.append(CandidateUnit(unit_id=uid, roles=["online-api"]))
        units[uid] = UnitOptionCandidate(
            option_id=f"{uid}-o1",
            compute="ecs_fargate",
            routing="alb_target",
            service_group=service_group,
            seed_ids=["SEED-COMP-19"],
            rationale="SEED-COMP-19",
        )
    plan = MigrationPlan(
        app_id="linkding",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(entry_kind="alb_front", seed_ids=["SEED-ENTRY-02"], rationale="SEED-ENTRY-02"),
        selected_units=units,
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.3663,
            f_n_hourly_usd=0.44,
            v_n_per_req_est_usd=1e-6,
            predicted_advantage_regime="none_warning",
        ),
    )
    decomp = DecompositionPlan(units=decomp_units)
    return mono, base, cal, decomp, plan


def test_service_group_coalesces_fargate_fixed_cost_and_injects_candidate():
    mono, base, cal, decomp, plan_split = _sample_inputs(service_group=None)
    _, _, _, _, plan_merged = _sample_inputs(service_group="core-api")

    c_split = estimate_first_order_cost(base, cal, plan_split, decomposition=decomp)
    c_merged = estimate_first_order_cost(base, cal, plan_merged, decomposition=decomp)
    # 4 separate tasks vs 1 coalesced task saves 3 * Fargate task floor
    assert c_split.f_n_hourly_usd - c_merged.f_n_hourly_usd > 0.11

    inj, cid = ensure_service_coalescing_candidate(mono, plan_split, c_split)
    assert inj is True and cid == "DA-COALESCE-FARGATE-AUTO"
    assert plan_split.d_arch_candidates[0].expected_f_n_delta_hourly_usd < -0.11

    # Already coalesced -> no redundant injection
    inj2, _ = ensure_service_coalescing_candidate(mono, plan_merged, c_merged)
    assert inj2 is False


def test_sqlite_on_rds_pg_injects_asv2_candidate():
    mono, base, cal, decomp, plan = _sample_inputs(service_group="core-api", engine_family="sqlite")
    cp = estimate_first_order_cost(base, cal, plan, decomposition=decomp)
    assert cp.data_layer_scales_to_zero is False
    inj, cid = ensure_scale_to_zero_db_candidate(mono, plan, cp)
    assert inj is True and cid == "DA-H5-ASV2-AUTO"


def test_dynamic_variant_c1_c2_c3_checks(tmp_path: Path):
    vid = "DA-COALESCE-FARGATE-AUTO"
    for d in ("services", "shared", "infra"):
        (tmp_path / "output" / f"repo-{vid}" / d).mkdir(parents=True)
    var_dir = tmp_path / "storage" / "variants" / vid
    var_dir.mkdir(parents=True)
    (var_dir / "cdk_compliance.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
    (var_dir / "c3_functional_gate.json").write_text(json.dumps({"passed": True}), encoding="utf-8")

    assert resolve_check(f"check_c1_{vid}")(tmp_path).ok is True
    assert resolve_check(f"check_c2_{vid}")(tmp_path).ok is True
    assert resolve_check(f"check_c3_{vid}")(tmp_path).ok is True


def test_parallel_d_arch_mounts_independent_repo_and_deps(tmp_path: Path):
    class FakeBoard:
        def __init__(self):
            self.items = {}
            self.added_deps = []

        def tasks(self):
            return self.items

        def add_task(self, spec_json, deps):
            self.items[spec_json["id"]] = {"spec": spec_json, "deps": list(deps)}

        def add_dep(self, tid, dep):
            self.added_deps.append((tid, dep))

    class FakeEvents:
        def __init__(self):
            self.log = []

        def append(self, typ, **kw):
            self.log.append((typ, kw))

    class FakeDispatcher:
        def __init__(self, ws: Path):
            self.ws = ws
            self.board = FakeBoard()
            self.events = FakeEvents()

    mono, base, cal, decomp, plan = _sample_inputs(service_group=None)
    plan.d_arch_candidates = [
        DArchCandidateSpec(
            variant_id="DA-COALESCE",
            axis="compute_interaction_entry",
            description="coalesce",
            seed_ids=["SEED-COMP-19"],
            source_reason="b4_soft_conflict",
            priority=1,
            expected_f_n_delta_hourly_usd=-0.20,
        ),
        DArchCandidateSpec(
            variant_id="DA-DATA-ZERO",
            axis="h5_data_layer",
            description="asv2",
            seed_ids=["SEED-DATA-15"],
            source_reason="h5_data_candidate",
            priority=2,
            expected_f_n_delta_hourly_usd=-0.20,
        ),
    ]
    (tmp_path / "storage").mkdir(parents=True)
    (tmp_path / "eval" / "variants").mkdir(parents=True)
    (tmp_path / "storage" / "migration_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    (tmp_path / "storage" / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")
    (tmp_path / "eval" / "variants" / "v0-tuned.json").write_text(
        json.dumps(
            {
                "variant_id": "v0",
                "stage_tag": "tuned",
                "c3_passed": True,
                "all_slo_passed": False,
                "diagnostic_point": "L4",
                "target_unit_outcome_cost_usd": 0.01,
                "worst_category_p99_ms": 200.0,
                "bottleneck_category": "library_browsing",
                "bottleneck_p99_ms": 200.0,
                "fixed_hourly_cost_usd": 0.50,
                "points": {"L4": []},
            }
        ),
        encoding="utf-8",
    )

    disp = FakeDispatcher(tmp_path)
    flow = HybridMigrationFlow(mode="benchmark", max_arch_variants=2)
    from rsi_mono2esls.coord.template import TaskSpec

    spec = TaskSpec(id="D_ARCH_DECIDE", runner="dispatcher", stage="D_ARCH_DECIDE")
    res = flow._act_d_arch_decide(spec, disp)
    assert res.ok is True
    # Both variants run in parallel straight after D_ARCH_DECIDE inside isolated repo dirs
    assert disp.board.items["C1_DA-COALESCE"]["deps"] == ["D_ARCH_DECIDE"]
    assert disp.board.items["C1_DA-DATA-ZERO"]["deps"] == ["D_ARCH_DECIDE"]
    assert "output/repo-DA-COALESCE/**" in disp.board.items["C1_DA-COALESCE"]["spec"]["scope"]
    assert "output/repo-DA-DATA-ZERO/**" in disp.board.items["C1_DA-DATA-ZERO"]["spec"]["scope"]
    assert disp.board.items["C1_DA-COALESCE"]["spec"]["check"] == ["check_c1_DA-COALESCE"]
    assert disp.board.items["C2_DA-DATA-ZERO"]["spec"]["check"] == ["check_c2_DA-DATA-ZERO"]


def test_b4_close_coalesces_parallel_c1_tasks_by_service_group(tmp_path: Path):
    class FakeBoard:
        def __init__(self):
            self.items = {}
            self.added_deps = []

        def tasks(self):
            return self.items

        def add_task(self, spec_json, deps):
            self.items[spec_json["id"]] = {"spec": spec_json, "deps": list(deps)}

        def add_dep(self, tid, dep):
            self.added_deps.append((tid, dep))

    class FakeEvents:
        def __init__(self):
            self.log = []

        def append(self, typ, **kw):
            self.log.append((typ, kw))

    class FakeDispatcher:
        def __init__(self, ws: Path):
            self.ws = ws
            self.board = FakeBoard()
            self.events = FakeEvents()

    _, _, _, _, plan = _sample_inputs(service_group="core-api")
    (tmp_path / "storage").mkdir(parents=True)
    (tmp_path / "storage" / "migration_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")

    disp = FakeDispatcher(tmp_path)
    flow = HybridMigrationFlow(mode="benchmark", parallel_c1_units=True)
    from rsi_mono2esls.coord.template import TaskSpec

    flow.on_task_closed(TaskSpec(id="B4", runner="agent", stage="B4"), disp)
    unit_tasks = [tid for tid in disp.board.items if tid.startswith("C1_v0_u_")]
    assert unit_tasks == ["C1_v0_u_core-api"]
    assert "output/repo/services/core-api/**" in disp.board.items["C1_v0_u_core-api"]["spec"]["scope"]
    assert "output/repo/services/u-bookmarks/**" in disp.board.items["C1_v0_u_core-api"]["spec"]["scope"]
    assert ("C1_v0", "C1_v0_u_core-api") in disp.board.added_deps


def test_e_init_structural_early_branch_skips_d_local_v0(tmp_path: Path):
    class FakeBoard:
        def __init__(self):
            self.statuses = {"D_LOCAL_v0": "open"}
            self.events = []

        def tasks(self):
            return {"D_LOCAL_v0": {}}

        def status(self, tid):
            return self.statuses[tid]

        def claim(self, tid, actor):
            self.statuses[tid] = "claimed"
            self.events.append(("claim", tid, actor))

        def set_status(self, tid, st):
            self.statuses[tid] = st
            self.events.append(("set_status", tid, st))

        def report_gate(self, tid, ok):
            self.events.append(("report_gate", tid, ok))

        def close(self, tid, comment=""):
            self.statuses[tid] = "closed"
            self.events.append(("close", tid, comment))

    class FakeShadow:
        def snapshot(self, msg):
            return "snap-init-0"

    class FakeEvents:
        def __init__(self):
            self.log = []

        def append(self, typ, **kw):
            self.log.append((typ, kw))

    class FakeDispatcher:
        def __init__(self, ws: Path):
            self.ws = ws
            self.coord = ws / "coord"
            self.coord.mkdir(parents=True, exist_ok=True)
            self.board = FakeBoard()
            self.shadow = FakeShadow()
            self.events = FakeEvents()

    _, _, cal, _, plan = _sample_inputs(service_group=None)
    plan.d_arch_candidates = [
        DArchCandidateSpec(
            variant_id="DA-COALESCE",
            axis="compute_interaction_entry",
            description="coalesce",
            seed_ids=["SEED-COMP-19"],
            source_reason="b4_soft_conflict",
            priority=1,
            expected_f_n_delta_hourly_usd=-0.20,
        )
    ]
    (tmp_path / "storage" / "stage_reports").mkdir(parents=True)
    (tmp_path / "eval" / "variants").mkdir(parents=True)
    (tmp_path / "storage" / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")
    (tmp_path / "storage" / "migration_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    (tmp_path / "eval" / "variants" / "v0-init.json").write_text(
        json.dumps(
            {
                "variant_id": "v0",
                "stage_tag": "init",
                "c3_passed": True,
                "all_slo_passed": False,
                "diagnostic_point": "L4",
                "target_unit_outcome_cost_usd": 0.01,
                "worst_category_p99_ms": 200.0,
                "bottleneck_category": "library_browsing",
                "bottleneck_p99_ms": 200.0,
                "fixed_hourly_cost_usd": 0.6435,
                "points": {"L4": []},
            }
        ),
        encoding="utf-8",
    )

    disp = FakeDispatcher(tmp_path)
    flow = HybridMigrationFlow(mode="benchmark")
    from rsi_mono2esls.coord.template import TaskSpec

    flow.on_task_closed(TaskSpec(id="E_INIT_v0", runner="agent", stage="E_INIT", variant="v0"), disp)
    assert disp.board.statuses["D_LOCAL_v0"] == "closed"
    state = json.loads((disp.coord / "d_local_v0_state.json").read_text(encoding="utf-8"))
    assert state["converged"] is True
    assert state["skipped_early_branch"] is True
    tuned = json.loads((tmp_path / "eval" / "variants" / "v0-tuned.json").read_text(encoding="utf-8"))
    assert tuned["stage_tag"] == "tuned"
    report = json.loads((tmp_path / "storage" / "stage_reports" / "D_LOCAL_v0.json").read_text(encoding="utf-8"))
    assert report["status"] == "skipped_early_branch"
    assert any(typ == "structural_early_branch" for typ, _ in disp.events.log)
