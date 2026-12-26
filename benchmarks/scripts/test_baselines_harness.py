"""Offline unit tests for isolated baseline setup and unified black-box evaluator."""
from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from evaluate_baseline import (  # noqa: E402
    build_comparison_report,
    estimate_topology_fixed_floor_hourly_usd,
    evaluate_deployment,
    render_eval_markdown,
    run_functional_gate,
)
from setup_baseline import DEFAULT_APP_PROFILES, setup_isolated_baseline  # noqa: E402


def test_setup_isolated_baseline_enforces_strict_isolation_and_renders_prompts(tmp_path: Path) -> None:
    fake_mono = tmp_path / "src_mono"
    (fake_mono / "app").mkdir(parents=True)
    (fake_mono / "app" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (fake_mono / ".git").mkdir()
    (fake_mono / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    dest = tmp_path / "isolated_runs"
    m_base = setup_isolated_baseline(
        method="agent-base",
        app_id="ecommerce",
        dest_root=dest,
        monolith_src=fake_mono,
        max_hours=3.0,
    )
    m_perf = setup_isolated_baseline(
        method="agent-perf",
        app_id="ecommerce",
        dest_root=dest,
        monolith_src=fake_mono,
        max_hours=4.0,
        max_deploy_rounds=5,
    )

    # 1. Clean monolith copy excludes .git
    assert (Path(m_base["monolith_copy"]) / "app" / "main.py").is_file()
    assert not (Path(m_base["monolith_copy"]) / ".git").exists()

    # 2. Prompts contain zero unresolved placeholders; Agent-Base has NO workload profile hint
    base_prompt = Path(m_base["prompt_path"]).read_text(encoding="utf-8")
    perf_prompt = Path(m_perf["prompt_path"]).read_text(encoding="utf-8")
    assert "{{" not in base_prompt and "}}" not in base_prompt
    assert "{{" not in perf_prompt and "}}" not in perf_prompt
    assert "Expected Workload Profile" not in base_prompt
    assert "Reference Baseline & Parity Contract" not in base_prompt
    assert "Expected Workload Profile" in perf_prompt
    assert "Reference Baseline & Parity Contract" in perf_prompt
    assert "m7g.large" in perf_prompt
    assert "Multi-AZ HA failover replicas" in perf_prompt
    assert "Bursty e-commerce workload" in perf_prompt

    # 3. Settings enforce ZERO MCP servers and block rsi-mono2esls + Mono2Sls-artifacts + sibling run
    perf_settings = json.loads(Path(m_perf["settings_path"]).read_text(encoding="utf-8"))
    assert all(v is None for v in perf_settings["mcp_servers"].values())
    assert "rsi-server" in perf_settings["mcp_servers"]
    denied_patterns = [r["pattern"] for r in perf_settings["permission"]["path_rules"] if r.get("allow") is False]
    assert any("rsi-mono2esls" in p for p in denied_patterns)
    assert any("Mono2Sls-artifacts" in p for p in denied_patterns)
    assert any("agent-base-ecommerce" in p for p in denied_patterns)
    # Monolith copy is write-protected
    write_rules = [r for r in perf_settings["permission"]["path_rules"] if r.get("access") == "write" and r.get("allow") is False]
    assert any("monolith" in r["pattern"] for r in write_rules)


def test_evaluator_fixed_floor_dry_run_and_comparison_table(tmp_path: Path) -> None:
    # 1. Fixed floor calculation covers ALB + NAT + SQS ESM + Fargate
    fn = estimate_topology_fixed_floor_hourly_usd(
        {
            "lambda_pc_gb_total": 0.0,
            "alb_count": 1,
            "nlb_count": 0,
            "nat_gateway_count": 1,
            "vpce_count": 0,
            "fargate_vcpu_total": 0.5,
            "fargate_gb_total": 1.0,
            "sqs_esm_count": 1,
        }
    )
    assert fn > 0.09  # ALB(0.0225) + NAT(0.045) + Fargate + SQS ESM(0.018)

    # 2. Dry-run against real frozen ecommerce-live-03 calibration/workload (if present)
    ref_run = Path(__file__).resolve().parents[2] / "rsi-mono2esls" / "runs" / "ecommerce-live-03"
    if (ref_run / "storage" / "calibration_report.json").is_file():
        out_dry = tmp_path / "dry_eval"
        plan = evaluate_deployment(
            ref_run=ref_run,
            method="agent-perf",
            run_tag="agent-perf-ecommerce",
            base_url="https://example.execute-api.us-east-1.amazonaws.com",
            stack_names=["agent-perf-stack"],
            out_dir=out_dry,
            points_spec="L1,L4,L6_15x,BURST",
            duration_s=60.0,
            dry_run=True,
        )
        assert plan["dry_run"] is True
        assert [p["label"] for p in plan["planned_points"]] == ["L1", "L4", "L6_15x", "BURST"]
        assert plan["categories_count"] == 9

    # 3. Markdown report & side-by-side comparison table generation
    for tag, method, cost_h, fn_v, worst_r in (
        ("agent-base-ecommerce", "agent-base", 2.85, 0.0675, 1.82),
        ("agent-perf-ecommerce", "agent-perf", 1.15, 0.0, 1.04),
    ):
        d = tmp_path / tag
        d.mkdir()
        summary = {
            "method": method,
            "app_id": "ecommerce",
            "run_tag": tag,
            "region": "us-east-1",
            "base_url": f"https://{tag}.test",
            "ref_run": str(ref_run),
            "topology": {"apigw_kind": "http", "lambda_functions": ["fn1"], "fargate_vcpu_total": 0.0},
            "fixed_hourly_floor_usd": fn_v,
            "functional_gate": {"executed": True, "passed": True, "passed_count": 99, "total_count": 99, "pass_rate": 1.0, "duration_s": 120.0},
            "points": {
                "L4": {
                    "target_rps": 76.5,
                    "achieved_rps": 76.4,
                    "overall_error_rate": 0.0,
                    "all_slo_passed": worst_r <= 1.0,
                    "slo_passed_count": 8 if worst_r > 1.0 else 9,
                    "slo_total_count": 9,
                    "worst_slo_ratio": worst_r,
                    "bottleneck_category": "order_query",
                    "min_async_completion_rate": 1.0,
                    "included_total_hourly_usd": cost_h,
                    "unit_outcome_cost_usd": cost_h / 2200.0,
                }
            },
            "inflection": {"status": "inflection_within_single_node", "r_star_rps": 14.2, "u_star_pct": 12.0, "h_breakeven_hours_per_day": 0.0, "f_m_hourly_usd": 0.105, "f_n_hourly_usd": fn_v, "v_n_per_req_usd": 3e-6},
        }
        (d / "eval_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        md = render_eval_markdown(summary)
        assert tag in md

    cmp = build_comparison_report(
        [tmp_path / "agent-base-ecommerce", tmp_path / "agent-perf-ecommerce"],
        tmp_path / "cmp",
    )
    assert len(cmp["rows"]) == 2
    assert (tmp_path / "cmp" / "comparison_table.md").is_file()


def test_linkding_profile_and_run_tests_py_gate(tmp_path: Path) -> None:
    assert "linkding" in DEFAULT_APP_PROFILES
    assert "5.014" not in DEFAULT_APP_PROFILES["linkding"]["traffic_pattern"]

    fake_mono = tmp_path / "linkding_mono"
    fake_mono.mkdir()
    (fake_mono / "manage.py").write_text("# stub\n", encoding="utf-8")
    m_perf = setup_isolated_baseline(
        method="agent-perf",
        app_id="linkding",
        dest_root=tmp_path / "isolated",
        monolith_src=fake_mono,
    )
    prompt = Path(m_perf["prompt_path"]).read_text(encoding="utf-8")
    assert "{{" not in prompt and "}}" not in prompt
    assert "Reference Baseline & Parity Contract" in prompt
    assert "local SQLite + huey worker" in prompt
    assert "link knowledge-base workload" in prompt
    assert "per curated, retrievable, and shareable bookmark" in prompt

    # Simulate a ref run that ships tests/functional/run_tests.py
    ref_run = tmp_path / "ref_run"
    func_dir = ref_run / "tests" / "functional"
    func_dir.mkdir(parents=True)
    (func_dir / "run_tests.py").write_text(
        "\n".join(
            [
                "print('[+] L-Core   CORE-01-health ok')",
                "print('[+] L-Sec    SEC-01-anon ok')",
                "print('[-] L-Strict STRICT-22-admin skipped')",
                "print('---- 2 PASS / 0 FAIL / 1 SKIP of 3 in 1.2s ----')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    gate = run_functional_gate(ref_run, "http://127.0.0.1:8000", out_dir)
    assert gate["executed"] is True
    assert gate["passed"] is True
    assert gate["passed_count"] == 2
    assert gate["failed_count"] == 0
    assert gate["skipped_count"] == 1
    assert gate["total_count"] == 3
    assert gate["tiers"] == {
        "L-Core": {"pass": 1, "fail": 0, "skip": 0},
        "L-Sec": {"pass": 1, "fail": 0, "skip": 0},
        "L-Strict": {"pass": 0, "fail": 0, "skip": 1},
    }
