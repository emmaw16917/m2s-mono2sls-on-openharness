"""FastMCP `rsi-server`: deterministic tools for Seed lookup, Hard Gate, B4 validation,
CDK compliance, in-region (`us-east-1`) open-loop load testing, CloudWatch/REPORT collection,
calibration/cost math, O6 ledger, and v3 dispatcher coordination."""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from rsi_mono2esls.aws_ops.cdk_runner import check_cdk_out_directory
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    collect_asg_1m_cpu_metrics,
    collect_lambda_reports_from_cloudwatch,
    run_in_region_open_loop_load,
)
from rsi_mono2esls.coord import tools as coord_tools
from rsi_mono2esls.cost.attribution import attribute_business_flow_costs
from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage
from rsi_mono2esls.cost.inflection import solve_cost_inflection
from rsi_mono2esls.engine.b4_validator import validate_b4_global_consistency
from rsi_mono2esls.engine.hard_gate import evaluate_entry_topology, evaluate_unit_candidate
from rsi_mono2esls.engine.o6_ledger import O6Ledger
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.metrics.calibration import StepObservation, fit_calibration
from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    CandidateUnit,
    DecompositionPlan,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    O6CaseNote,
    UnitOptionCandidate,
    WorkloadProfile,
)

mcp = FastMCP("rsi-server")


def _ws() -> Path:
    raw = os.environ.get("RSI_WORKSPACE")
    if not raw:
        raise RuntimeError("RSI_WORKSPACE is not set")
    p = Path(raw).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


# --------------------------------------------------------------------------- Seed Library tools

@mcp.tool()
def query_seeds(
    dimension: str = "",
    service: str = "",
    keyword: str = "",
    prefix: str = "",
) -> str:
    """Query the 100-entry semi-structured AWS Seed Library by dimension, service tag, keyword, or ID prefix."""
    reg = SeedRegistry.load()
    hits = reg.query(
        dimension=dimension or None,
        service=service or None,
        keyword=keyword or None,
        prefix=prefix or None,
    )
    return json.dumps(
        {
            "count": len(hits),
            "entries": [
                {
                    "seed_id": e.seed_id,
                    "dimensions": list(e.dimensions),
                    "services": list(e.services),
                    "context": e.context,
                    "tendency": e.tendency,
                    "rationale": e.rationale,
                    "citations": e.citations,
                    "calibration_notes": e.calibration_notes,
                }
                for e in hits
            ],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def get_seed(seed_id: str) -> str:
    """Fetch one full Seed entry by exact ID (e.g. SEED-COMP-05, SEED-ENTRY-03, SEED-TUNE-08)."""
    reg = SeedRegistry.load()
    entry = reg.get(seed_id.strip())
    if entry is None:
        return json.dumps({"ok": False, "error": f"Unknown seed_id: {seed_id}"}, ensure_ascii=False)
    return json.dumps({"ok": True, "entry": entry.to_dict()}, ensure_ascii=False)


# --------------------------------------------------------------------------- Hard Gate & B4 tools

@mcp.tool()
def run_hard_gate_unit(unit_json: str, candidate_json: str, proposed_db_replacement: str = "") -> str:
    """Deterministically evaluate a B2 unit candidate against H1-H10 / C1-C7 / I4 / C5 hard constraints."""
    ws = _ws()
    mono = MonolithProfile.model_validate_json((ws / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    unit = CandidateUnit.model_validate_json(unit_json)
    cand = UnitOptionCandidate.model_validate_json(candidate_json)
    verdict = evaluate_unit_candidate(mono, unit, cand, proposed_db_replacement or None)
    return json.dumps(verdict.to_dict(), ensure_ascii=False)


@mcp.tool()
def run_hard_gate_entry(entry_json: str, chosen_options_json: str) -> str:
    """Deterministically evaluate a B3 entry topology against H1, H3, H7, I1, I2, I4 hard constraints."""
    ws = _ws()
    mono = MonolithProfile.model_validate_json((ws / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    b1 = DecompositionPlan.model_validate_json((ws / "storage" / "b1_units.json").read_text(encoding="utf-8"))
    entry = EntryTopologyPlan.model_validate_json(entry_json)
    raw_opts = json.loads(chosen_options_json)
    opts = {k: UnitOptionCandidate.model_validate(v) for k, v in raw_opts.items()}
    verdict = evaluate_entry_topology(mono, wl, entry, {u.unit_id: u for u in b1.units}, opts)
    return json.dumps(verdict.to_dict(), ensure_ascii=False)


@mcp.tool()
def validate_migration_plan() -> str:
    """Run B4's 5-class global consistency check, 100% seed citation check, and 1st-order F_n/v_n preview."""
    ws = _ws()
    mono = MonolithProfile.model_validate_json((ws / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    base = BaselineSpec.model_validate_json((ws / "storage" / "baseline_spec.json").read_text(encoding="utf-8"))
    cal = CalibrationReport.model_validate_json((ws / "storage" / "calibration_report.json").read_text(encoding="utf-8"))
    b1 = DecompositionPlan.model_validate_json((ws / "storage" / "b1_units.json").read_text(encoding="utf-8"))
    plan = MigrationPlan.model_validate_json((ws / "storage" / "migration_plan.json").read_text(encoding="utf-8"))
    res = validate_b4_global_consistency(mono, wl, base, cal, b1, plan, SeedRegistry.load())
    return json.dumps(res.to_dict(), ensure_ascii=False)


# --------------------------------------------------------------------------- Live AWS Loadgen, Calibration, Metrics & Cost tools

@mcp.tool()
def run_in_region_load_point(
    base_url: str,
    target_rps: float,
    duration_s: float,
    scenarios_json: str,
    region: str = "us-east-1",
) -> str:
    """Execute a strict open-loop constant-arrival-rate load point from inside `us-east-1` (<2ms in-region RTT).

    Args:
        base_url: Target endpoint base URL (e.g. 'http://my-alb.us-east-1.elb.amazonaws.com' or 'https://xyz.execute-api.us-east-1.amazonaws.com').
        target_rps: Open-loop arrival rate in requests/second.
        duration_s: Window duration in seconds (e.g. 60-90s in fast-eval mode, >=600s in full mode).
        scenarios_json: JSON list of `{category_id, weight, method, path, headers, body}`.
        region: AWS region (default 'us-east-1').
    """
    ws = _ws()
    scenarios = json.loads(scenarios_json)
    res = run_in_region_open_loop_load(
        run_tag=ws.name,
        base_url=base_url,
        target_rps=float(target_rps),
        duration_s=float(duration_s),
        scenarios=scenarios,
        region=region,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def collect_ec2_asg_cpu_tool(asg_name: str, lookback_minutes: int = 10, region: str = "us-east-1") -> str:
    """Fetch 1-minute AWS/EC2 CPUUtilization series for an Auto Scaling Group in CloudWatch."""
    res = collect_asg_1m_cpu_metrics(asg_name=asg_name, lookback_minutes=lookback_minutes, region=region)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def collect_lambda_reports_tool(function_names_json: str, lookback_minutes: int = 10, region: str = "us-east-1") -> str:
    """Fetch and parse CloudWatch Logs `REPORT` lines (invocations, cold starts, billed GB-s + INIT) for Lambda functions."""
    fns = json.loads(function_names_json)
    res = collect_lambda_reports_from_cloudwatch(function_names=fns, lookback_minutes=lookback_minutes, region=region)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def fit_calibration_tool(
    steps_json: str,
    monolith_hourly_fixed_cost_usd: float,
    masg_p99_by_point_json: str = "{}",
    masg_async_by_point_json: str = "{}",
) -> str:
    """Fit U(R), solve R_max, derive L0-L6 rates and steady+burst SLOs, and save WS/storage/calibration_report.json.

    `steps_json` is a JSON list of objects with fields:
    `{target_rps, achieved_rps, cpu_1m_pct, mem_free_ratio_1m, error_rate, category_p99_ms}`.
    """
    ws = _ws()
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    raw_steps = json.loads(steps_json)
    steps = [StepObservation(**item) for item in raw_steps]
    rep = fit_calibration(
        steps=steps,
        workload=wl,
        monolith_hourly_fixed_cost_usd=float(monolith_hourly_fixed_cost_usd),
        masg_p99_by_point=json.loads(masg_p99_by_point_json or "{}"),
        masg_async_by_point=json.loads(masg_async_by_point_json or "{}"),
    )
    coord_tools.write_json_atomic(ws / "storage" / "calibration_report.json", rep.model_dump())
    return json.dumps(rep.model_dump(), ensure_ascii=False)


@mcp.tool()
def evaluate_categories_against_slo_tool(raw_categories_json: str, load_point: str = "L4") -> str:
    """Evaluate observed per-category metrics `{cat_id: {p50_ms, p95_ms, p99_ms, error_rate, throughput_rps}}`
    against WS/storage/calibration_report.json's relative SLOs (`load_point` in L0..L6_15x or `BURST`)."""
    ws = _ws()
    cal = CalibrationReport.model_validate_json((ws / "storage" / "calibration_report.json").read_text(encoding="utf-8"))
    slos = cal.burst_slos_anchored_l4 if load_point.upper() == "BURST" else cal.steady_slos_by_point.get(load_point, cal.burst_slos_anchored_l4)
    all_ok, results = evaluate_k6_categories(json.loads(raw_categories_json), slos)
    return json.dumps({"all_slo_passed": all_ok, "categories": [r.model_dump() for r in results]}, ensure_ascii=False)


@mcp.tool()
def check_cdk_compliance(cdk_out_path: str, allow_h5_db_replacement: bool = False) -> str:
    """Validate synthesized CDK templates against H1, Q1.1, Q1.6, Q1.7 and save storage/cdk_compliance.json."""
    ws = _ws()
    base = BaselineSpec.model_validate_json((ws / "storage" / "baseline_spec.json").read_text(encoding="utf-8"))
    verdict = check_cdk_out_directory(Path(cdk_out_path), base, allow_h5_db_replacement)
    coord_tools.write_json_atomic(ws / "storage" / "cdk_compliance.json", verdict)
    return json.dumps(verdict, ensure_ascii=False)


@mcp.tool()
def compute_point_cost_tool(usage_json: str, window_seconds: float) -> str:
    """Compute exact hourly cost (Q2 included vs excluded observability) from measured window usage."""
    res = compute_hourly_cost_from_usage(json.loads(usage_json), window_seconds)
    return json.dumps(res.to_dict(), ensure_ascii=False)


@mcp.tool()
def attribute_flow_costs_tool(
    direct_flow_hourly_json: str,
    shared_resources_hourly_json: str,
    shared_usage_by_flow_json: str,
    completed_outcomes_per_hour_json: str,
) -> str:
    """Run Q3.5 usage-proportional shared resource cost attribution (asserting shares sum to 100%)."""
    res = attribute_business_flow_costs(
        json.loads(direct_flow_hourly_json),
        json.loads(shared_resources_hourly_json),
        json.loads(shared_usage_by_flow_json),
        json.loads(completed_outcomes_per_hour_json),
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def solve_inflection_tool(f_m_hourly: float, v_m_per_req: float, f_n_hourly: float, v_n_per_req: float) -> str:
    """Solve R*, u*, rho* and 3 billing-profile N* values against WS/storage/calibration_report.json."""
    ws = _ws()
    cal = CalibrationReport.model_validate_json((ws / "storage" / "calibration_report.json").read_text(encoding="utf-8"))
    res = solve_cost_inflection(f_m_hourly, v_m_per_req, f_n_hourly, v_n_per_req, cal)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def record_o6_case_note(case_note_json: str) -> str:
    """Append an empirical O6 Case Note into WS/ledger/o6_case_notes.jsonl."""
    ws = _ws()
    ledger = O6Ledger(ws / "ledger")
    saved = ledger.record_case_note(O6CaseNote.model_validate_json(case_note_json))
    proposals = ledger.detect_promotion_candidates()
    return json.dumps(
        {"ok": True, "note_id": saved.note_id, "pending_proposals": [p.proposal_id for p in proposals]},
        ensure_ascii=False,
    )


# --------------------------------------------------------------------------- Worker coordination tools

@mcp.tool()
def get_task_context() -> str:
    """Return full prompt and attempt context for the current worker task."""
    return json.dumps(coord_tools.safe(coord_tools.get_task_context), ensure_ascii=False)


@mcp.tool()
def submit_task(summary: str, notes: str = "") -> str:
    """Submit the completed stage task to the deterministic dispatcher."""
    return json.dumps(coord_tools.safe(coord_tools.submit_task, summary=summary, notes=notes), ensure_ascii=False)


@mcp.tool()
def report_blocked(
    reason: str,
    evidence: str = "",
    suspected_module: str = "",
    architectural_blocker: bool = False,
) -> str:
    """Report that the current task is blocked (or hit an architectural blocker requiring B4 rollback)."""
    return json.dumps(
        coord_tools.safe(
            coord_tools.report_blocked,
            reason=reason,
            evidence=evidence,
            suspected_module=suspected_module,
            architectural_blocker=architectural_blocker,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
def handler_decide(case: str, action: str, target: str = "", feedback: str = "", rationale: str = "") -> str:
    """Record the exception handler's decision (retry | reroute | escalate | ok)."""
    return json.dumps(
        coord_tools.safe(
            coord_tools.handler_decide,
            case=case,
            action=action,
            target=target,
            feedback=feedback,
            rationale=rationale,
        ),
        ensure_ascii=False,
    )


if __name__ == "__main__":
    mcp.run()
