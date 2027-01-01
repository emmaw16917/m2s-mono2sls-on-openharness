"""FastMCP `rsi-server`: deterministic tools for Seed lookup, Hard Gate, B4 validation,
CDK compliance, in-region (`us-east-1`) open-loop load testing, CloudWatch/REPORT collection,
calibration/cost math, O6 ledger, and v3 dispatcher coordination."""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe, scale_canary_specs_for_point
from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.migration_cdk_template import generate_migration_cdk_project
from rsi_mono2esls.aws_ops.stage_a_accel import (
    run_stage_a4_auto,
    scan_monolith_codebase,
    verify_a3_baseline_all,
)
from rsi_mono2esls.aws_ops.bundler_scaffold import generate_bundler_scaffold
from rsi_mono2esls.aws_ops.c3_probes import (
    verify_apigw_route_parity,
    verify_h7_auth_isolation,
    verify_zero_runtime_errors,
)
from rsi_mono2esls.aws_ops.cdk_runner import check_cdk_out_directory
from rsi_mono2esls.aws_ops.deploy_guard import (
    extract_expected_env_from_cdk_out,
    extract_expected_env_from_manifest,
    verify_live_lambda_env_readback,
)
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    collect_asg_1m_cpu_metrics,
    collect_cwagent_memory_metrics,
    collect_lambda_reports_from_cloudwatch,
    run_adaptive_steady_load,
    run_in_region_async_canary_probe,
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
from rsi_mono2esls.metrics.calibration import (
    StepObservation,
    evaluate_db_rightsize,
    fit_calibration,
    next_rmax_probe_rps,
    recommend_concurrency_grid,
    reconcile_archived_points_with_calibration,
)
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
def run_hard_gate_units_batch(items_json: str) -> str:
    """V3-OPT-6: Batch-evaluate multiple B2 (unit, candidate) pairs in one deterministic call.

    Each item in ``items_json`` is ``{"unit": <CandidateUnit dict> | omit if "unit_id" given,
    "unit_id": <str optional, resolved from WS/storage/b1_units.json>,
    "candidate": <UnitOptionCandidate dict>, "proposed_db_replacement": <str optional>}``.
    """
    ws = _ws()
    mono = MonolithProfile.model_validate_json((ws / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    b1_path = ws / "storage" / "b1_units.json"
    b1_map: dict[str, CandidateUnit] = {}
    if b1_path.is_file():
        b1 = DecompositionPlan.model_validate_json(b1_path.read_text(encoding="utf-8"))
        b1_map = {u.unit_id: u for u in b1.units}

    items = json.loads(items_json)
    results: list[dict] = []
    passed_count = 0
    for idx, item in enumerate(items):
        if "unit" in item and item["unit"] is not None:
            unit = CandidateUnit.model_validate(item["unit"])
        else:
            uid = str(item.get("unit_id") or "")
            if uid not in b1_map:
                raise ValueError(f"Item #{idx}: unknown unit_id '{uid}' and no inline 'unit' supplied")
            unit = b1_map[uid]
        cand = UnitOptionCandidate.model_validate(item["candidate"])
        verdict = evaluate_unit_candidate(mono, unit, cand, item.get("proposed_db_replacement") or None)
        vdict = verdict.to_dict()
        vdict["unit_id"] = unit.unit_id
        vdict["option_id"] = getattr(cand, "option_id", None) or getattr(cand, "compute_tier", "")
        if verdict.passed:
            passed_count += 1
        results.append(vdict)

    return json.dumps(
        {
            "total": len(results),
            "passed_count": passed_count,
            "failed_count": len(results) - passed_count,
            "results": results,
        },
        ensure_ascii=False,
    )


@mcp.tool()
def run_hard_gate_entries_batch(entries_json: str, chosen_options_json: str) -> str:
    """V3-OPT-6: Batch-evaluate multiple B3 EntryTopologyPlan candidates in one deterministic call."""
    ws = _ws()
    mono = MonolithProfile.model_validate_json((ws / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    b1 = DecompositionPlan.model_validate_json((ws / "storage" / "b1_units.json").read_text(encoding="utf-8"))
    raw_opts = json.loads(chosen_options_json)
    opts = {k: UnitOptionCandidate.model_validate(v) for k, v in raw_opts.items()}
    units_by_id = {u.unit_id: u for u in b1.units}

    raw_entries = json.loads(entries_json)
    results: list[dict] = []
    passed_count = 0
    for idx, raw_e in enumerate(raw_entries):
        entry = EntryTopologyPlan.model_validate(raw_e)
        verdict = evaluate_entry_topology(mono, wl, entry, units_by_id, opts)
        vdict = verdict.to_dict()
        vdict["index"] = idx
        vdict["entry_kind"] = entry.entry_kind
        if verdict.passed:
            passed_count += 1
        results.append(vdict)

    return json.dumps(
        {
            "total": len(results),
            "passed_count": passed_count,
            "failed_count": len(results) - passed_count,
            "results": results,
        },
        ensure_ascii=False,
    )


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
    duration_s: float = 60.0,
    scenarios_json: str = "",
    scenarios_path: str = "",
    region: str = "us-east-1",
    adaptive: bool = False,
    canary_specs_path: str = "",
) -> str:
    """Execute a strict open-loop constant-arrival-rate load point from inside `us-east-1` (<2ms in-region RTT).

    C-OPT-2: Pass ``scenarios_path`` (file path to scenarios.json) instead of inlining large 440 KB JSON payloads.
    A-OPT-5: Set ``adaptive=True`` to stop dynamically once CW buckets, min samples, and p99 converge.
    V2-OPT-2: Pass ``canary_specs_path`` (JSON list of AsyncCanarySpec, or workload_profile.json) to run low-rate
    C4-compliant async canary probing concurrently under live load without perturbing main arrival rate.
    """
    import concurrent.futures

    ws = _ws()
    if scenarios_path:
        p = Path(scenarios_path)
        if not p.is_absolute():
            p = ws / p
        scenarios = json.loads(p.read_text(encoding="utf-8"))
    elif scenarios_json:
        scenarios = json.loads(scenarios_json)
    else:
        raise ValueError("Provide either scenarios_path or scenarios_json")

    canary_specs: list[dict] = []
    if canary_specs_path:
        cp = Path(canary_specs_path)
        if not cp.is_absolute():
            cp = ws / cp
        raw_c = json.loads(cp.read_text(encoding="utf-8"))
        if isinstance(raw_c, dict) and isinstance(raw_c.get("async_canary_specs"), list):
            canary_specs = raw_c["async_canary_specs"]
        elif isinstance(raw_c, list):
            canary_specs = raw_c

    def _run_main() -> dict:
        if adaptive:
            return run_adaptive_steady_load(
                run_tag=ws.name,
                base_url=base_url,
                target_rps=float(target_rps),
                scenarios=scenarios,
                region=region,
            )
        return run_in_region_open_loop_load(
            run_tag=ws.name,
            base_url=base_url,
            target_rps=float(target_rps),
            duration_s=float(duration_s),
            scenarios=scenarios,
            region=region,
        )

    if canary_specs:
        scaled_specs = scale_canary_specs_for_point(
            canary_specs, target_rps=float(target_rps), duration_s=float(duration_s)
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_main = pool.submit(_run_main)
            f_can = pool.submit(
                run_in_region_async_canary_probe,
                ws.name,
                base_url,
                scaled_specs,
                float(duration_s),
                region=region,
            )
            res = f_main.result()
            canary_res = f_can.result()
        cats = res.setdefault("categories", {})
        for cid, cmetrics in (canary_res.get("by_category") or {}).items():
            entry = cats.setdefault(
                cid,
                {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0},
            )
            for k in ("async_completion_p50_s", "async_completion_p95_s", "async_completion_p99_s", "async_completion_rate"):
                if cmetrics.get(k) is not None:
                    entry[k] = cmetrics[k]
            if cmetrics.get("async_completion_p99_s") is not None:
                entry["async_p99_s"] = cmetrics["async_completion_p99_s"]
        res["async_canary"] = canary_res
        res["q2_canary_requests_total"] = int(canary_res.get("q2_canary_requests_total", 0))
    else:
        res = _run_main()
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def run_async_canary_tool(
    base_url: str,
    duration_s: float = 60.0,
    canary_specs_json: str = "",
    canary_specs_path: str = "",
    local_canary: bool = False,
    region: str = "us-east-1",
) -> str:
    """V2-OPT-2 / V11: Run low-rate C4-compliant async canary probes in-region (`us-east-1` Lambda by default)."""
    ws = _ws()
    if canary_specs_path:
        cp = Path(canary_specs_path)
        if not cp.is_absolute():
            cp = ws / cp
        raw_c = json.loads(cp.read_text(encoding="utf-8"))
        specs = raw_c["async_canary_specs"] if isinstance(raw_c, dict) and "async_canary_specs" in raw_c else raw_c
    elif canary_specs_json:
        specs = json.loads(canary_specs_json)
    else:
        wl_p = ws / "storage" / "workload_profile.json"
        raw_wl = json.loads(wl_p.read_text(encoding="utf-8"))
        specs = raw_wl.get("async_canary_specs") or []
    if local_canary:
        res = run_async_canary_probe(base_url, specs, float(duration_s))
    else:
        res = run_in_region_async_canary_probe(ws.name, base_url, specs, float(duration_s), region=region)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def collect_ec2_asg_cpu_tool(
    asg_name: str,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    start_utc: str = "",
    end_utc: str = "",
) -> str:
    """Fetch 1-minute AWS/EC2 CPUUtilization series for an Auto Scaling Group in CloudWatch (supports exact UTC window)."""
    res = collect_asg_1m_cpu_metrics(
        asg_name=asg_name,
        lookback_minutes=lookback_minutes,
        region=region,
        start_utc=start_utc or None,
        end_utc=end_utc or None,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def collect_cwagent_memory_tool(
    asg_name: str,
    cw_namespace: str = "RSI/Baseline",
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    start_utc: str = "",
    end_utc: str = "",
) -> str:
    """V3-OPT-5: Fetch 1-minute CloudWatch Agent memory metrics (`mem_used_percent`, `mem_free_ratio_1m`) for an ASG."""
    res = collect_cwagent_memory_metrics(
        asg_name=asg_name,
        cw_namespace=cw_namespace,
        lookback_minutes=lookback_minutes,
        region=region,
        start_utc=start_utc or None,
        end_utc=end_utc or None,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def collect_lambda_reports_tool(
    function_names_json: str,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    start_utc: str = "",
    end_utc: str = "",
) -> str:
    """Fetch and parse CloudWatch Logs `REPORT` lines with exact UTC [start_utc, end_utc] window support (C-OPT-2)."""
    fns = json.loads(function_names_json)
    res = collect_lambda_reports_from_cloudwatch(
        function_names=fns,
        lookback_minutes=lookback_minutes,
        region=region,
        start_utc=start_utc or None,
        end_utc=end_utc or None,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def plan_concurrency_sweep_tool(language: str, vcpu: int = 2) -> str:
    """V10-STAGE-A: Return a deterministic app-server concurrency grid for A4 pre-sweep tuning."""
    return json.dumps(recommend_concurrency_grid(language, int(vcpu)), ensure_ascii=False)


@mcp.tool()
def next_rmax_probe_tool(
    observations_json: str,
    start_rps: float = 10.0,
    growth_factor: float = 2.0,
    max_bisect_steps: int = 4,
    tol_ratio: float = 0.08,
) -> str:
    """V10-STAGE-A: Exponential expansion + binary search step controller for SLO-valid R_max."""
    obs = json.loads(observations_json or "[]")
    res = next_rmax_probe_rps(
        obs,
        start_rps=float(start_rps),
        growth_factor=float(growth_factor),
        max_bisect_steps=int(max_bisect_steps),
        tol_ratio=float(tol_ratio),
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def evaluate_db_rightsize_tool(current_db_class: str, db_cpu_at_rmax_pct: float) -> str:
    """V10-STAGE-A: Recommend whether to keep or downgrade-and-reverify the baseline DB class after R_max."""
    return json.dumps(evaluate_db_rightsize(current_db_class, float(db_cpu_at_rmax_pct)), ensure_ascii=False)


@mcp.tool()
def compute_monolith_fixed_cost_tool(storage_gb: float = 20.0, include_alb: bool = True) -> str:
    """Deterministically compute M-asg hourly fixed cost (F_m) from WS/storage/baseline_spec.json and config/prices_us_east_1.json.

    Always use this tool (never hand-write ALB/RDS unit prices) when preparing fit_calibration_tool.
    """
    from rsi_mono2esls.cost.calculator import compute_monolith_fixed_hourly_usd

    ws = _ws()
    spec_path = ws / "storage" / "baseline_spec.json"
    if not spec_path.is_file():
        return json.dumps({"ok": False, "error": f"Missing {spec_path}"}, ensure_ascii=False)
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
    res = compute_monolith_fixed_hourly_usd(spec, storage_gb=float(storage_gb), include_alb=bool(include_alb))
    return json.dumps({"ok": True, **res}, ensure_ascii=False)


@mcp.tool()
def fit_calibration_tool(
    steps_json: str,
    monolith_hourly_fixed_cost_usd: float = 0.0,
    masg_p99_by_point_json: str = "{}",
    masg_async_by_point_json: str = "{}",
    calibration_mode: str = "slo_relative",
    concurrency_config_json: str = "{}",
    current_db_class: str = "",
    use_canonical_prices: bool = True,
    db_storage_gb: float = 20.0,
    monolith_per_request_var_cost_usd: float = -1.0,
) -> str:
    """Fit U(R), solve R_max, derive L0-L6 rates and steady+burst SLOs, and save WS/storage/calibration_report.json.

    When `use_canonical_prices=True` (default) or `monolith_hourly_fixed_cost_usd <= 0`, F_m is computed
    deterministically from `WS/storage/baseline_spec.json` + `config/prices_us_east_1.json` (never hand-typed prices).
    """
    from rsi_mono2esls.cost.calculator import compute_monolith_fixed_hourly_usd

    ws = _ws()
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    fm_usd = float(monolith_hourly_fixed_cost_usd)
    spec_path = ws / "storage" / "baseline_spec.json"
    if (use_canonical_prices or fm_usd <= 0.0) and spec_path.is_file():
        spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
        try:
            fm_usd = float(compute_monolith_fixed_hourly_usd(spec, storage_gb=float(db_storage_gb))["monolith_hourly_fixed_cost_usd"])
        except ValueError:
            pass
    raw_steps = json.loads(steps_json)
    steps = [StepObservation(**item) for item in raw_steps]
    # V10.7.2: Auto-aggregate measured DynamoDB on-demand per-request variable cost from L2..L5
    eff_var_cost = float(monolith_per_request_var_cost_usd)
    if eff_var_cost < 0.0:
        obs_vars: list[float] = []
        for lbl in ("L2", "L3", "L4", "L5"):
            pt_p = ws / "eval" / "masg_baseline" / lbl / "point.json"
            if pt_p.is_file():
                try:
                    pd = json.loads(pt_p.read_text(encoding="utf-8"))
                    vc = float(pd.get("per_request_var_cost_usd") or 0.0)
                    if vc > 0.0:
                        obs_vars.append(vc)
                except Exception:
                    pass
        eff_var_cost = round(sum(obs_vars) / len(obs_vars), 9) if obs_vars else 0.0

    rep = fit_calibration(
        steps=steps,
        workload=wl,
        monolith_hourly_fixed_cost_usd=fm_usd,
        masg_p99_by_point=json.loads(masg_p99_by_point_json or "{}"),
        masg_async_by_point=json.loads(masg_async_by_point_json or "{}"),
        calibration_mode=calibration_mode,
        concurrency_config=json.loads(concurrency_config_json or "{}"),
        current_db_class=current_db_class,
        monolith_per_request_var_cost_usd=eff_var_cost,
    )
    coord_tools.write_json_atomic(ws / "storage" / "calibration_report.json", rep.model_dump())
    reconciled_pts = reconcile_archived_points_with_calibration(ws, rep)
    payload_out = rep.model_dump()
    if reconciled_pts:
        payload_out["reconciled_archived_points"] = reconciled_pts
    return json.dumps(payload_out, ensure_ascii=False)


@mcp.tool()
def evaluate_categories_against_slo_tool(
    raw_categories_json: str,
    load_point: str = "L4",
    min_samples_per_category: int = 30,
) -> str:
    """Evaluate observed per-category metrics `{cat_id: {p50_ms, p95_ms, p99_ms, error_rate, throughput_rps, count}}`
    against WS/storage/calibration_report.json's relative SLOs (`load_point` in L0..L6_15x or `BURST`).

    V4-OPT-4: Defaults `min_samples_per_category=30` so sparse windows (e.g. L1) return `slo_status="inconclusive"`
    instead of false red on single-sample cold tails; pass `0` to disable the low-sample guard.
    """
    ws = _ws()
    cal = CalibrationReport.model_validate_json((ws / "storage" / "calibration_report.json").read_text(encoding="utf-8"))
    slos = cal.burst_slos_anchored_l4 if load_point.upper() == "BURST" else cal.steady_slos_by_point.get(load_point, cal.burst_slos_anchored_l4)
    min_s = int(min_samples_per_category) if min_samples_per_category and int(min_samples_per_category) > 0 else None
    all_ok, results = evaluate_k6_categories(json.loads(raw_categories_json), slos, min_samples_per_category=min_s)
    return json.dumps({"all_slo_passed": all_ok, "categories": [r.model_dump() for r in results]}, ensure_ascii=False)


@mcp.tool()
def check_cdk_compliance(
    cdk_out_path: str,
    allow_h5_db_replacement: bool = False,
    output_path: str = "",
    allow_fast_scaling: bool = False,
) -> str:
    """Validate synthesized CDK templates against H1, Q1.1, Q1.6, Q1.7 and save verdict JSON (V13.1: allow_fast_scaling unlocks D-stage step/request scaling)."""
    ws = _ws()
    base = BaselineSpec.model_validate_json((ws / "storage" / "baseline_spec.json").read_text(encoding="utf-8"))
    verdict = check_cdk_out_directory(
        Path(cdk_out_path), base, allow_h5_db_replacement, allow_fast_scaling=allow_fast_scaling
    )
    if output_path:
        out_p = Path(output_path)
        if not out_p.is_absolute():
            out_p = ws / out_p
    else:
        out_p = ws / "storage" / "cdk_compliance.json"
    coord_tools.write_json_atomic(out_p, verdict)
    return json.dumps(verdict, ensure_ascii=False)


@mcp.tool()
def verify_live_env_readback_tool(
    cdk_out_path: str,
    manifest_path: str = "",
    region: str = "us-east-1",
) -> str:
    """D-OPT-2: Verify live AWS Lambda Environment.Variables against cdk.out template and deployment_manifest.json."""
    ws = _ws()
    out_dir = Path(cdk_out_path)
    if not out_dir.is_absolute():
        out_dir = ws / out_dir
    expected = extract_expected_env_from_cdk_out(out_dir)
    if manifest_path:
        mp = Path(manifest_path)
        if not mp.is_absolute():
            mp = ws / mp
        for fn, keys in extract_expected_env_from_manifest(mp).items():
            expected.setdefault(fn, set()).update(keys)
    verdict = verify_live_lambda_env_readback(expected, region=region)
    return json.dumps(verdict.to_dict(), ensure_ascii=False)


@mcp.tool()
def scan_monolith_ast_tool(monolith_dir: str = "") -> str:
    """V11-A1-ACCEL: Fast (<2s) deterministic static scanner for Python & Node.js monolith repositories.

    Extracts language, framework, runtime hints, native/heavy dependencies, route definitions,
    database engines & table/env hints, auth signals, and background worker / async task clues.
    """
    target = monolith_dir or os.environ.get("RSI_MONOLITH_DIR") or ""
    if not target:
        ws = _ws()
        rcfg = ws / "coord" / "run_config.json"
        if rcfg.is_file():
            try:
                target = str(json.loads(rcfg.read_text(encoding="utf-8")).get("monolith") or "")
            except Exception:
                target = ""
    if not target:
        return json.dumps({"ok": False, "error": "Provide monolith_dir"}, ensure_ascii=False)
    return json.dumps(scan_monolith_codebase(Path(target)), ensure_ascii=False)


@mcp.tool()
def verify_a3_baseline_all_tool(
    alb_url: str = "",
    asg_name: str = "",
    health_path: str = "",
    cw_namespace: str = "",
    region: str = "us-east-1",
    run_functional_smoke: bool = True,
    smoke_timeout_s: float = 600.0,
    install_cdk_deps_if_missing: bool = False,
) -> str:
    """V11-A3-ACCEL: One-shot deterministic A3 baseline verifier (baseline_spec + CDK compliance + live ALB/TargetGroup/CWAgent + isolated smoke test)."""
    ws = _ws()
    res = verify_a3_baseline_all(
        ws,
        region=region,
        alb_url=alb_url,
        asg_name=asg_name,
        health_path=health_path,
        cw_namespace=cw_namespace,
        run_functional_smoke=bool(run_functional_smoke),
        smoke_timeout_s=float(smoke_timeout_s),
        install_cdk_deps_if_missing=bool(install_cdk_deps_if_missing),
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def run_stage_a4_auto_tool(
    reset_cmd: str = "",
    scenarios_tpl: str = "",
    canary_tpl: str = "",
    base_url: str = "",
    asg_name: str = "",
    rds_instance_id: str = "",
    start_rps: float = 20.0,
    probe_duration_s: float = 30.0,
    confirm_duration_s: float = 90.0,
    skip_golden: bool = False,
    destroy_on_success: bool = False,
    detach: bool = False,
    region: str = "us-east-1",
) -> str:
    """V11-A4-ACCEL / V11.2: Deterministic end-to-end Stage A4 orchestrator (supports detach=True + poll_stage_a4_auto_status_tool)."""
    ws = _ws()
    if detach:
        from rsi_mono2esls.aws_ops.stage_a_accel import start_stage_a4_auto_background

        fwd = ["--ws", str(ws), "--start-rps", str(float(start_rps)), "--probe-duration-s", str(float(probe_duration_s)), "--confirm-duration-s", str(float(confirm_duration_s)), "--region", region]
        for flag, val in (("--reset-cmd", reset_cmd), ("--scenarios", scenarios_tpl), ("--canary-specs", canary_tpl), ("--base-url", base_url), ("--asg-name", asg_name), ("--rds-instance-id", rds_instance_id)):
            if val:
                fwd.extend([flag, val])
        if skip_golden:
            fwd.append("--skip-golden")
        if destroy_on_success:
            fwd.append("--destroy-on-success")
        return json.dumps(start_stage_a4_auto_background(ws, fwd), ensure_ascii=False)

    res = run_stage_a4_auto(
        ws,
        reset_cmd=reset_cmd,
        scenarios_tpl=scenarios_tpl,
        canary_tpl=canary_tpl,
        base_url=base_url,
        asg_name=asg_name,
        rds_instance_id=rds_instance_id,
        region=region,
        start_rps=float(start_rps),
        probe_duration_s=float(probe_duration_s),
        confirm_duration_s=float(confirm_duration_s),
        skip_golden=bool(skip_golden),
        destroy_on_success=bool(destroy_on_success),
        overlap_cw=True,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def poll_stage_a4_auto_status_tool(tail_lines: int = 30) -> str:
    """V11.2: Poll live progress, completed points, and log tail of a detached stage-a4-auto run."""
    from rsi_mono2esls.aws_ops.stage_a_accel import poll_stage_a4_auto_status

    ws = _ws()
    return json.dumps(poll_stage_a4_auto_status(ws, tail_lines=int(tail_lines)), ensure_ascii=False)


@mcp.tool()
def purge_ddb_tables_in_region_tool(tables_json: str, region: str = "us-east-1") -> str:
    """V11.2: Fast in-region Lambda DynamoDB purge (<2ms RTT inside us-east-1; accepts JSON list of table names or specs)."""
    from rsi_mono2esls.aws_ops.snapshot_reset import fast_purge_dynamodb_tables

    ws = _ws()
    tables = json.loads(tables_json or "[]")
    res = fast_purge_dynamodb_tables(tables, run_tag=ws.name, region=region, prefer_in_region_lambda=True)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def generate_baseline_cdk_tool(
    app_id: str,
    app_port: int = 5000,
    health_path: str = "/health",
    start_cmd: str = "python3 run.py",
    runtime: str = "python",
    monolith_dir: str = "",
    cw_namespace: str = "RSI/Baseline",
    dynamodb_tables_json: str = "[]",
) -> str:
    """A-OPT-2 / V3-OPT-4: Generate parameterized A3 monolith baseline CDK v2 project + S3 uploader + CWAgent verifier under WS/baseline_infra/."""
    ws = _ws()
    spec_path = ws / "storage" / "baseline_spec.json"
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else BaselineSpec()
    res = generate_baseline_cdk_project(
        ws / "baseline_infra",
        spec,
        run_tag=ws.name,
        app_id=app_id,
        app_port=app_port,
        health_path=health_path,
        start_cmd=start_cmd,
        runtime=runtime,
        monolith_dir=monolith_dir,
        cw_namespace=cw_namespace,
        dynamodb_tables=json.loads(dynamodb_tables_json or "[]"),
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def generate_migration_cdk_tool(
    variant: str = "v0",
    repo_rel_path: str = "output/repo/infra",
    db_replacement: str = "",
    app_port: int = 8000,
    health_path: str = "/health",
    db_name: str = "appdb",
    force: bool = False,
) -> str:
    """V12: Generate parameterized Stage C2 hybrid/serverless CDK v2 project from migration_plan.json + baseline_spec.json."""
    ws = _ws()
    plan_path = ws / "storage" / "migration_plan.json"
    if not plan_path.is_file():
        return json.dumps({"error": f"missing {plan_path}"}, ensure_ascii=False)
    from rsi_mono2esls.schemas import MigrationPlan

    plan = MigrationPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    spec_path = ws / "storage" / "baseline_spec.json"
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else BaselineSpec()
    out_dir = Path(repo_rel_path)
    if not out_dir.is_absolute():
        out_dir = ws / out_dir
    res = generate_migration_cdk_project(
        out_dir,
        plan,
        spec,
        run_tag=ws.name,
        variant=variant,
        db_replacement=db_replacement,
        app_port=app_port,
        health_path=health_path,
        db_name=db_name,
        force=force,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def generate_bundler_scaffold_tool(
    runtime: str = "nodejs",
    repo_rel_path: str = "output/repo",
    entries_json: str = "[]",
    never_bundle_json: str = "",
) -> str:
    """V3-OPT-2: Generate standardized Q4.7 Node.js/Python minimal bundler & closure validator under WS/output/repo/tools/."""
    ws = _ws()
    target_dir = Path(repo_rel_path)
    if not target_dir.is_absolute():
        target_dir = ws / target_dir
    entries = json.loads(entries_json or "[]")
    never_bundle = json.loads(never_bundle_json) if never_bundle_json else None
    res = generate_bundler_scaffold(target_dir, runtime=runtime, entries=entries, never_bundle_global=never_bundle)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def run_c3_probes_tool(
    base_url: str,
    expected_routes_json: str,
    public_routes_json: str = "[]",
    protected_routes_json: str = "[]",
    api_id: str = "",
    function_names_json: str = "[]",
    dlq_urls_json: str = "[]",
    region: str = "us-east-1",
) -> str:
    """C-OPT-3: Built-in C3 auxiliary probes (APIGW route parity + H7 auth isolation + zero Lambda errors/DLQ)."""
    route_parity = (
        verify_apigw_route_parity(json.loads(expected_routes_json), api_id=api_id, region=region)
        if api_id
        else {"passed": True, "skipped": "no api_id supplied"}
    )
    h7 = verify_h7_auth_isolation(
        base_url, json.loads(public_routes_json or "[]"), json.loads(protected_routes_json or "[]")
    )
    fns = json.loads(function_names_json or "[]")
    dlqs = json.loads(dlq_urls_json or "[]")
    err_chk = (
        verify_zero_runtime_errors(fns, dlqs, region=region)
        if (fns or dlqs)
        else {"passed": True, "skipped": "no functions/dlqs supplied"}
    )
    passed = bool(route_parity.get("passed")) and bool(h7.get("passed")) and bool(err_chk.get("passed"))
    return json.dumps(
        {"passed": passed, "route_parity": route_parity, "h7_auth_isolation": h7, "runtime_errors": err_chk},
        ensure_ascii=False,
    )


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
