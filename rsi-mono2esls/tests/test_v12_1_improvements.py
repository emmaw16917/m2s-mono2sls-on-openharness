"""Unit tests for V12.1 pipeline improvements derived from linkding-pg-v11-01."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.aws_ops.bundler_scaffold import check_pip_dep_closure, generate_bundler_scaffold
from rsi_mono2esls.coord.checks import check_e_full
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.hard_gate import verify_seed_citations
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    CategoryMetricResult,
    CostStructurePreview,
    DArchCandidateSpec,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    UnitOptionCandidate,
)


def _cat(cid: str, p99: float, ratio: float, passed: bool = False, err: float = 0.03) -> CategoryMetricResult:
    return CategoryMetricResult(
        category_id=cid,
        p50_ms=p99 * 0.4,
        p95_ms=p99 * 0.8,
        p99_ms=p99,
        p99_warm_ms=p99,
        dominant_tail_cause="warm_execution",
        error_rate=err,
        throughput_rps=20.0,
        slo_passed=passed,
        slo_ratio=ratio,
    )


def test_v12_1_extract_cost_breakdown_and_orthogonal_axis() -> None:
    """E_INIT per_point_cost_and_usage schema activates has_cost_breakdown and slot #2 prefers orthogonal axis."""
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="archive_transition",
        bottleneck_p99_ms=15008.3,
        target_unit_outcome_cost_usd=1.29e-5,
        fixed_hourly_cost_usd=0.40248,
        diagnostic_point="L4",
        points={
            "L4": [
                _cat("archive_transition", 15008.3, 191.68, False),
                _cat("api_list_active", 15000.0, 145.22, False),
            ]
        },
        component_attribution={
            "fixed_hourly_cost": {
                "component_hourly_usd": {"fargate": 0.18648, "database": 0.171, "alb": 0.045},
            },
            "per_point_cost_and_usage": {
                "L4": {
                    "cost": {
                        "component_hourly_usd": {
                            "fargate": 0.186603,
                            "lambda_event": 0.032295,
                            "alb": 0.046306,
                            "database": 0.171096,
                            "messaging": 0.079525,
                        }
                    }
                }
            },
        },
    )
    cands = [
        DArchCandidateSpec(
            variant_id="DA-H5-ASV2",
            axis="h5_data_layer",
            description="Replace db.m6g.large with Aurora Serverless v2",
            target_units=["core-api"],
            source_reason="h5_data_candidate",
            seed_ids=["SEED-DATA-15"],
            priority=1,
            expected_f_n_delta_hourly_usd=-0.111,
        ),
        DArchCandidateSpec(
            variant_id="DA-H5-DDB-STATE",
            axis="h5_data_layer",
            description="Move state tables to DynamoDB",
            target_units=["core-api"],
            source_reason="h5_data_candidate",
            seed_ids=["SEED-DATA-03"],
            priority=5,
            expected_f_n_delta_hourly_usd=0.0,
        ),
        DArchCandidateSpec(
            variant_id="DA-COALESCE-FARGATE",
            axis="compute_interaction_entry",
            description="Coalesce core-api and snapshot-worker Fargate tasks",
            target_units=["core-api", "snapshot-worker"],
            replacement_summary={"service_group": "core-api"},
            source_reason="b4_soft_conflict",
            seed_ids=["SEED-COMP-21"],
            priority=2,
            expected_f_n_delta_hourly_usd=-0.0395,
        ),
    ]

    picked, details, attr = HybridMigrationFlow._rank_d_arch_candidates_with_details(
        cands, v0, cost_above_masg=True, max_vars=2, prefer_orthogonal_axis=True
    )
    assert attr["has_cost_breakdown"] is True
    assert attr["cost_shares"]["compute"] > 0.35
    assert attr["cost_shares"]["database"] > 0.30
    assert [c.variant_id for c in picked] == ["DA-H5-ASV2", "DA-COALESCE-FARGATE"]
    coal_row = next(r for r in details if r["variant_id"] == "DA-COALESCE-FARGATE")
    assert coal_row["orthogonal_promoted"] is True


def test_v12_1_check_e_full_catches_root_mirror_contradiction(tmp_path: Path) -> None:
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    bad_payload = {
        "all_slo_passed": True,
        "diagnostic_point": "L4",
        "bottleneck_p99_ms": 1676.8,
        "inflection": {"status": "never_cheaper"},
        "points": {"L4": []},
        "verdict": {
            "headline_load_point": "L4",
            "headline_bottleneck_p99_ms": 1676.8,
            "all_slo_passed_by_point": {"L0": True, "L1": False, "L4": False},
        },
    }
    (eval_dir / "e_full_metrics_and_cost.json").write_text(json.dumps(bad_payload), encoding="utf-8")
    res = check_e_full(tmp_path)
    assert res.ok is False
    assert "all_slo_passed" in res.summary or "contradicts" in res.summary

    good_payload = {**bad_payload, "all_slo_passed": False}
    (eval_dir / "e_full_metrics_and_cost.json").write_text(json.dumps(good_payload), encoding="utf-8")
    assert check_e_full(tmp_path).ok is True


def test_v12_1_select_winner_discloses_worst_slo_ratio_tradeoff_and_budget_parity() -> None:
    asv2 = DiagnosticEvalReport(
        variant_id="DA-H5-ASV2",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="archive_transition",
        bottleneck_p99_ms=453.7,
        target_unit_outcome_cost_usd=1.1295e-5,
        fixed_hourly_cost_usd=0.29148,
        outcome_denominator="saved_bookmark",
        diagnostic_point="L4",
        points={"L4": [_cat("archive_transition", 453.7, 3.3632, False, err=0.0)]},
    )
    ddb = DiagnosticEvalReport(
        variant_id="DA-H5-DDB-STATE",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="archive_transition",
        bottleneck_p99_ms=4627.6,
        target_unit_outcome_cost_usd=1.0598e-5,
        fixed_hourly_cost_usd=0.40248,
        outcome_denominator="saved_bookmark",
        diagnostic_point="L4",
        points={"L4": [_cat("archive_transition", 4627.6, 59.1009, False, err=0.01)]},
    )
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="archive_transition",
        bottleneck_p99_ms=15008.3,
        target_unit_outcome_cost_usd=1.29e-5,
        fixed_hourly_cost_usd=0.40248,
        outcome_denominator="saved_bookmark",
        diagnostic_point="L4",
        points={"L4": [_cat("archive_transition", 15008.3, 191.6769, False, err=0.03)]},
    )
    res_cf = select_fair_winner_and_ablation(
        {"v0": v0, "DA-H5-ASV2": asv2, "DA-H5-DDB-STATE": ddb},
        pareto_preference="cost_first",
        d_local_rounds_by_variant={"v0": 0, "DA-H5-ASV2": 3, "DA-H5-DDB-STATE": 4},
    )
    assert res_cf["pareto_tradeoff"] is True
    assert res_cf["recommended_review_variant"] == "DA-H5-ASV2"
    assert res_cf["infeasible_tradeoff_warning"] is not None
    assert res_cf["o7_l3_counterfactual"]["budget_parity_equal"] is False
    assert res_cf["o7_l3_counterfactual"]["untested_arms"] == ["v0"]

    res_sr = select_fair_winner_and_ablation(
        {"v0": v0, "DA-H5-ASV2": asv2, "DA-H5-DDB-STATE": ddb},
        pareto_preference="slo_ratio_first",
    )
    assert res_sr["winner_variant_id"] == "DA-H5-ASV2"


def test_v12_1_verify_seed_citations_checks_prose_tokens() -> None:
    reg = SeedRegistry()
    plan = MigrationPlan(
        app_id="linkding",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind="alb_front",
            auth_carrier="embedded_jwt_verifier",
            rationale="Uses SEED-ENTRY-01 cleanly.",
            seed_ids=["SEED-ENTRY-01"],
        ),
        selected_units={
            "U-metadata-enrichment": UnitOptionCandidate(
                option_id="O-lambda",
                compute="lambda_event",
                routing="no_external_route",
                externalized_state_store="none",
                rationale="Backpressure per SEED-ENTRY-16 (typo for SEED-INTER-16).",
                seed_ids=["SEED-INTER-16"],
            )
        },
        edges=[],
        d_arch_candidates=[],
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.2787,
            f_n_hourly_usd=0.40248,
            v_n_per_req_est_usd=1e-6,
            predicted_advantage_regime="none_warning",
        ),
    )
    verdict = verify_seed_citations(reg, plan=plan)
    assert verdict.passed is False
    assert any("SEED-ENTRY-16" in msg for msg in verdict.violations)


def test_v12_1_pip_dep_closure_and_bundler_scaffold(tmp_path: Path) -> None:
    # 1. Catch missing transitive dependency (e.g. typing_extensions omitted by --no-deps)
    asset = tmp_path / "asset"
    dist = asset / "pydantic-2.10.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        "Name: pydantic\n"
        "Requires-Dist: typing-extensions>=4.6.1\n"
        "Requires-Dist: pytest; extra == 'test'\n",
        encoding="utf-8",
    )
    res_bad = check_pip_dep_closure(asset)
    assert res_bad["ok"] is False
    assert res_bad["missing"] == [{"package": "typing-extensions", "required_by": ["pydantic"]}]

    dist_ok = asset / "typing_extensions-4.12.2.dist-info"
    dist_ok.mkdir()
    (dist_ok / "METADATA").write_text("Metadata-Version: 2.1\nName: typing_extensions\n", encoding="utf-8")
    assert check_pip_dep_closure(asset)["ok"] is True

    # 2. Scaffold script contains --smoke-import and has valid Python syntax (no stray `...` stub!)
    repo = tmp_path / "repo"
    generate_bundler_scaffold(repo, runtime="python", entries=[])
    bundle_src = (repo / "tools" / "bundle.py").read_text(encoding="utf-8")
    assert "--smoke-import" in bundle_src
    assert "if not check_only:\n        ..." not in bundle_src
    import ast
    ast.parse(bundle_src)
