"""Command-line entrypoint for rsi-mono2esls."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from rsi_mono2esls.coord import harness
from rsi_mono2esls.coord.board import TaskBoard
from rsi_mono2esls.coord.dispatcher import EXIT_DONE, EXIT_ERROR, Dispatcher
from rsi_mono2esls.coord.events import EventLog
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.handler import Casebook
from rsi_mono2esls.engine.o6_ledger import O6Ledger
from rsi_mono2esls.engine.seeds import SeedRegistry


def _cmd_validate_seeds(_args: argparse.Namespace) -> int:
    reg = SeedRegistry.load()
    by_file: dict[str, int] = {}
    for entry in reg.by_id.values():
        by_file[entry.source_file] = by_file.get(entry.source_file, 0) + 1
    payload = {
        "total_seeds": len(reg),
        "seeds_sha256": reg.sha256(),
        "by_file": by_file,
        "harness_stamp": harness.stamp(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return EXIT_DONE if len(reg) >= 100 else EXIT_ERROR


def _cmd_status(args: argparse.Namespace) -> int:
    board = TaskBoard(Path(args.ws).resolve() / "coord")
    if not board.exists():
        print(f"No initialized task board in {args.ws}", file=sys.stderr)
        return EXIT_ERROR
    for task_id, info in board.tasks().items():
        variant = (info.get("spec") or {}).get("variant") or "-"
        print(f"{task_id:20} variant={variant:4} status={info['status']}")
    return EXIT_DONE


def _cmd_resolve(args: argparse.Namespace) -> int:
    ws = Path(args.ws).resolve()
    coord = ws / "coord"
    board, events = TaskBoard(coord), EventLog(coord / "events.jsonl")
    if board.status(args.task) != "needs_human":
        print(f"{args.task} is {board.status(args.task)}, not needs_human", file=sys.stderr)
        return EXIT_ERROR
    if args.accept:
        board.close(args.task, comment=f"human: {args.comment}")
        events.append("human_accept", task=args.task, comment=args.comment)
    else:
        mode = "recheck" if getattr(args, "recheck", False) else "rerun"
        board.set_status(args.task, "open", comment=f"human: {args.comment}")
        events.append("round_start", task=args.task, cause="human", mode=mode)
        if args.feedback:
            events.append("feedback", task=args.task, source="human", text=args.feedback)
        events.append("human_reopen", task=args.task, comment=args.comment, mode=mode)

    journal = Casebook(coord, events).journal
    if not journal.exists():
        journal.write_text("# 异常处理记录\n\n", encoding="utf-8")
    decision_label = "接受" if args.accept else "重做"
    with journal.open("a", encoding="utf-8") as fh:
        fh.write(f"## 人的决定（任务 {args.task}，{time.strftime('%Y-%m-%d %H:%M')}）\n\n- 决定：{decision_label}\n- 说明：{args.comment}\n\n")
    print(f"{args.task}: {'accepted' if args.accept else 'reopened'}")
    return EXIT_DONE


def _cmd_rework(args: argparse.Namespace) -> int:
    ws = Path(args.ws).resolve()
    dispatcher = Dispatcher(ws, template=args.template)
    if dispatcher.board.status(args.task) != "closed":
        print(f"{args.task} is not closed", file=sys.stderr)
        return EXIT_ERROR
    mode = "recheck" if args.recheck else "rerun"
    dispatcher.request_rework(args.task, args.feedback or args.comment, reason="human", by="human", mode=mode)
    dispatcher.events.append("human_rework", task=args.task, comment=args.comment, mode=mode)
    return EXIT_DONE


def _cmd_o6_review(args: argparse.Namespace) -> int:
    ledger = O6Ledger(Path(args.ledger_dir).resolve())
    if args.list_only:
        proposals = ledger.detect_promotion_candidates()
        print(json.dumps([p.to_dict() for p in proposals], ensure_ascii=False, indent=2))
        return EXIT_DONE
    if not args.proposal_id:
        print("--proposal-id is required unless --list is set", file=sys.stderr)
        return EXIT_ERROR
    reg = SeedRegistry.load()
    res = ledger.review_proposal(args.proposal_id, approve=args.approve, registry=reg, comment=args.comment)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _cmd_generate_baseline_cdk(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
    from rsi_mono2esls.schemas import BaselineSpec

    ws = Path(args.ws).resolve()
    spec_path = ws / "storage" / "baseline_spec.json"
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else BaselineSpec()
    tables = json.loads(Path(args.tables_json).read_text(encoding="utf-8")) if args.tables_json else []
    sys_pkgs = [p.strip() for p in (args.system_packages or "").split(",") if p.strip()]
    res = generate_baseline_cdk_project(
        ws / "baseline_infra",
        spec,
        run_tag=ws.name,
        app_id=args.app_id or ws.name,
        app_port=args.app_port,
        health_path=args.health_path,
        start_cmd=args.start_cmd,
        runtime=args.runtime,
        runtime_version=args.runtime_version,
        use_venv=args.use_venv,
        system_packages=sys_pkgs,
        pre_start_cmd=args.pre_start_cmd,
        postgres_mode=args.postgres_mode,
        db_name=args.db_name,
        db_username=args.db_user,
        db_engine_version=args.db_engine_version,
        monolith_dir=args.monolith_dir,
        cw_namespace=args.cw_namespace,
        dynamodb_tables=tables,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _cmd_generate_migration_cdk(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.migration_cdk_template import generate_migration_cdk_project
    from rsi_mono2esls.schemas import BaselineSpec, MigrationPlan

    ws = Path(args.ws).resolve()
    plan_path = ws / "storage" / "migration_plan.json"
    if not plan_path.is_file():
        print(f"missing {plan_path}", file=sys.stderr)
        return EXIT_ERROR
    plan = MigrationPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    spec_path = ws / "storage" / "baseline_spec.json"
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else BaselineSpec()
    out_dir = Path(args.out_dir) if args.out_dir else (ws / "output" / "repo" / "infra")
    if not out_dir.is_absolute():
        out_dir = ws / out_dir
    res = generate_migration_cdk_project(
        out_dir,
        plan,
        spec,
        run_tag=ws.name,
        variant=args.variant,
        db_replacement=args.db_replacement,
        app_port=args.app_port,
        health_path=args.health_path,
        db_name=args.db_name,
        force=args.force,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _resolve_sweep_protocol(args: argparse.Namespace) -> dict[str, Any]:
    """V10.2: Resolve bench-sweep protocol with adaptive default and hard RSI_EVAL_PROFILE lock."""
    import os

    env_profile = (os.environ.get("RSI_EVAL_PROFILE") or "").strip().lower()
    locked = env_profile in ("adaptive", "paper", "fast")
    profile = env_profile if locked else "adaptive"

    adaptive = not bool(getattr(args, "no_adaptive", False))
    skip_warmup = int(getattr(args, "skip_warmup_slices", 1))
    min_healthy_l6 = int(getattr(args, "min_healthy_l6", 2))
    min_samples = int(getattr(args, "min_samples", 30))

    if locked and profile in ("adaptive", "paper"):
        if not adaptive:
            raise SystemExit(f"Cannot pass --no-adaptive: evaluation protocol is locked to RSI_EVAL_PROFILE={profile}.")
        skip_warmup = max(1, skip_warmup)
        min_healthy_l6 = max(2, min_healthy_l6)
        if profile == "paper":
            min_samples = max(200, min_samples)
    elif locked and profile == "fast":
        adaptive = bool(getattr(args, "adaptive", False))
        skip_warmup = max(0, int(getattr(args, "skip_warmup_slices", 0)))
        min_healthy_l6 = max(0, int(getattr(args, "min_healthy_l6", 0)))

    return {
        "profile": profile,
        "locked": locked,
        "adaptive": adaptive,
        "skip_warmup_slices": skip_warmup,
        "min_healthy_l6": min_healthy_l6,
        "min_samples": min_samples,
    }


def _cmd_freeze_eval_suite(args: argparse.Namespace) -> int:
    from rsi_mono2esls.eval_suite import export_eval_suite

    manifest = export_eval_suite(
        ws=Path(args.ws),
        out_dir=Path(args.out),
        suite_id=args.suite_id or None,
        skip_checks=args.skip_checks,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _resolve_point_file(path_template: str, label: str, ws: Path) -> Path:
    """V10.8: Resolve a scenario/canary path with optional ``{label}`` placeholder."""
    rendered = path_template.replace("{label}", label)
    p = Path(rendered)
    return p if p.is_absolute() else (ws / p)


def _load_canary_specs_file(path: Path) -> list[dict[str, Any]]:
    raw_c = json.loads(path.read_text(encoding="utf-8"))
    return raw_c["async_canary_specs"] if isinstance(raw_c, dict) and "async_canary_specs" in raw_c else raw_c


def _discover_baseline_cdk_outputs(ws: Path) -> dict[str, Any]:
    """V11: Auto-discover AlbUrl, AsgName, RdsInstanceId, DynamodbTables, CwNamespace from baseline_infra outputs."""
    out: dict[str, Any] = {}
    for rel in ("baseline_infra/cdk_outputs.json", "baseline_infra/stack_outputs.json", "baseline_infra/cdk-outputs.json"):
        fp = ws / rel
        if not fp.is_file():
            continue
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        blocks = [v for v in raw.values() if isinstance(v, dict)] or [raw]
        for blk in blocks:
            for k, v in blk.items():
                kl = str(k).lower()
                if "alburl" in kl or kl == "baseurl":
                    out.setdefault("base_url", str(v))
                elif "asgname" in kl:
                    out.setdefault("asg_name", str(v))
                elif "rdsinstanceid" in kl or "dbinstanceid" in kl:
                    out.setdefault("rds_instance_id", str(v))
                elif "cwnamespace" in kl:
                    out.setdefault("cw_namespace", str(v))
                elif "tablesjson" in kl:
                    try:
                        tmap = json.loads(v) if isinstance(v, str) else v
                        if isinstance(tmap, dict):
                            out.setdefault("dynamodb_tables", list(tmap.values()))
                    except Exception:
                        pass
    return out


def _cmd_bench_sweep(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.bench_driver import run_bench_sweep
    from rsi_mono2esls.schemas import CalibrationReport

    ws = Path(args.ws).resolve()
    discovered = _discover_baseline_cdk_outputs(ws)
    cal_path = ws / "storage" / "calibration_report.json"
    cal = CalibrationReport.model_validate_json(cal_path.read_text(encoding="utf-8")) if cal_path.is_file() else None
    scenarios_tpl = str(args.scenarios)
    has_label_sc = "{label}" in scenarios_tpl
    scenarios = [] if has_label_sc else json.loads(_resolve_point_file(scenarios_tpl, "", ws).read_text(encoding="utf-8"))
    if args.points:
        points: list[tuple[str, float]] = []
        for item in args.points.split(","):
            lbl, rps = item.split(":", 1)
            points.append((lbl.strip(), float(rps)))
    elif cal is not None:
        points = [(k, float(v)) for k, v in cal.load_points_rps.items() if k not in ("L6_20x", "BURST")]
        points.append(("BURST", float(cal.load_points_rps.get("L6_15x", cal.r_max_rps * 1.5))))
    else:
        print("Provide --points or ensure storage/calibration_report.json exists", file=sys.stderr)
        return EXIT_ERROR

    canary_tpl = str(getattr(args, "canary_specs", "") or "")
    has_label_ca = "{label}" in canary_tpl
    canary_specs = None
    if canary_tpl and not has_label_ca:
        canary_specs = _load_canary_specs_file(_resolve_point_file(canary_tpl, "", ws))

    # V10.8: Reload per-point scenarios & canary_specs AFTER reset_cmd runs when {label} is used
    # or when --reset-cmd regenerates fixtures/pools on disk (prevents stale static P40 pools!).
    render_hook = None
    if has_label_sc or bool(args.reset_cmd):
        def _reload_scenarios(lbl: str, _rps: float, _dur: float) -> list[dict[str, Any]]:
            p = _resolve_point_file(scenarios_tpl, lbl, ws)
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
            if scenarios:
                return scenarios
            raise FileNotFoundError(f"Per-point scenarios file not found after reset for {lbl}: {p}")
        render_hook = _reload_scenarios

    canary_render_hook = None
    if canary_tpl and (has_label_ca or bool(args.reset_cmd)):
        def _reload_canaries(lbl: str, _rps: float, _dur: float) -> list[dict[str, Any]]:
            p = _resolve_point_file(canary_tpl, lbl, ws)
            if p.is_file():
                return _load_canary_specs_file(p)
            if canary_specs is not None:
                return canary_specs
            raise FileNotFoundError(f"Per-point canary specs file not found after reset for {lbl}: {p}")
        canary_render_hook = _reload_canaries

    proto = _resolve_sweep_protocol(args)
    print(
        f"[eval_protocol] profile={proto['profile']} locked={proto['locked']} "
        f"adaptive={proto['adaptive']} skip_warmup_slices={proto['skip_warmup_slices']} "
        f"min_healthy_l6={proto['min_healthy_l6']} min_samples={proto['min_samples']}",
        flush=True,
    )
    min_healthy_l6 = proto["min_healthy_l6"]
    min_healthy_map = {"L6_15x": min_healthy_l6, "L6_20x": min_healthy_l6} if min_healthy_l6 > 0 else None

    eff_base_url = args.base_url or discovered.get("base_url") or ""
    if not eff_base_url:
        print("Provide --base-url or ensure baseline_infra/cdk_outputs.json contains AlbUrl", file=sys.stderr)
        return EXIT_ERROR
    eff_asg = args.asg_name or discovered.get("asg_name") or None
    eff_cw_ns = args.cw_namespace or discovered.get("cw_namespace") or ("RSI/Baseline" if eff_asg else None)
    eff_rds = getattr(args, "rds_instance_id", "") or discovered.get("rds_instance_id") or None
    cli_ddb = [t.strip() for t in str(getattr(args, "dynamodb_tables", "") or "").split(",") if t.strip()]
    eff_ddb = cli_ddb or discovered.get("dynamodb_tables") or None

    res = run_bench_sweep(
        run_tag=ws.name,
        base_url=eff_base_url,
        points=points,
        scenarios=scenarios,
        out_dir=Path(args.out_dir).resolve(),
        calibration=cal,
        region=args.region,
        duration_s=args.duration_s,
        adaptive=proto["adaptive"],
        adaptive_max_duration_s=(
            max(120.0, float(args.adaptive_max_duration_s))
            if (getattr(args, "adaptive_max_duration_s", None) and proto["profile"] in ("adaptive", "paper"))
            else (float(args.adaptive_max_duration_s) if getattr(args, "adaptive_max_duration_s", None) else None)
        ),
        convergence_rel_tol=(float(args.convergence_rel_tol) if getattr(args, "convergence_rel_tol", None) else None),
        skip_warmup_slices=proto["skip_warmup_slices"],
        warmup_slice_s=(float(args.warmup_slice_s) if getattr(args, "warmup_slice_s", None) else (30.0 if proto["adaptive"] else None)),
        min_healthy_by_point=min_healthy_map,
        scale_wait_timeout_s=float(getattr(args, "scale_wait_timeout_s", 420.0)),
        burst_baseline_rps=(float(args.burst_baseline_rps) if getattr(args, "burst_baseline_rps", None) else None),
        burst_canary_duration_s=(float(args.burst_canary_duration_s) if getattr(args, "burst_canary_duration_s", None) else None),
        min_samples_per_category=proto["min_samples"] if proto["min_samples"] > 0 else None,
        canary_specs=canary_specs,
        canary_render_hook=canary_render_hook,
        render_hook=render_hook,
        in_region_canary=not bool(getattr(args, "local_canary", False)),
        reset_cmd=args.reset_cmd or None,
        reset_cwd=ws,
        reset_timeout_s=float(getattr(args, "reset_timeout_s", 900.0)),
        resume_existing=not bool(getattr(args, "no_resume", False)),
        overlap_cw_collection=bool(getattr(args, "overlap_cw", False)),
        asg_name=eff_asg,
        cw_namespace=eff_cw_ns,
        rds_instance_id=eff_rds,
        dynamodb_tables=eff_ddb,
    )
    print(json.dumps({"executed": res["executed_points"], "reused": res["reused_points"]}, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _cmd_stage_a1_scan(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.stage_a_accel import scan_monolith_codebase

    res = scan_monolith_codebase(Path(args.monolith))
    rendered = json.dumps(res, ensure_ascii=False, indent=2)
    if getattr(args, "out", ""):
        out_p = Path(args.out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered, encoding="utf-8")
    print(rendered)
    return EXIT_DONE


def _cmd_verify_a3_all(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.stage_a_accel import verify_a3_baseline_all

    res = verify_a3_baseline_all(
        Path(args.ws),
        region=args.region,
        alb_url=args.alb_url,
        asg_name=args.asg_name,
        health_path=args.health_path,
        cw_namespace=args.cw_namespace,
        run_functional_smoke=not bool(args.skip_smoke),
        smoke_timeout_s=float(getattr(args, "smoke_timeout_s", 600.0)),
        install_cdk_deps_if_missing=bool(args.install_cdk_deps),
        health_timeout_s=float(args.health_timeout_s),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE if res.get("ok") else EXIT_ERROR


def _cmd_stage_a4_auto(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.stage_a_accel import run_stage_a4_auto, start_stage_a4_auto_background

    if bool(getattr(args, "detach", False)):
        fwd: list[str] = ["--ws", str(Path(args.ws).resolve())]
        for flag, attr in (
            ("--base-url", "base_url"),
            ("--asg-name", "asg_name"),
            ("--rds-instance-id", "rds_instance_id"),
            ("--cw-namespace", "cw_namespace"),
            ("--dynamodb-tables", "dynamodb_tables"),
            ("--scenarios", "scenarios"),
            ("--canary-specs", "canary_specs"),
            ("--reset-cmd", "reset_cmd"),
            ("--region", "region"),
        ):
            val = getattr(args, attr, "")
            if val:
                fwd.extend([flag, str(val)])
        fwd.extend([
            "--start-rps", str(float(args.start_rps)),
            "--max-probe-steps", str(int(args.max_probe_steps)),
            "--probe-duration-s", str(float(args.probe_duration_s)),
            "--confirm-duration-s", str(float(args.confirm_duration_s)),
            "--reset-timeout-s", str(max(600.0, float(getattr(args, "reset_timeout_s", 900.0)))),
        ])
        if bool(args.skip_golden):
            fwd.append("--skip-golden")
        if bool(args.destroy_on_success):
            fwd.append("--destroy-on-success")
        if bool(args.no_overlap_cw):
            fwd.append("--no-overlap-cw")
        res = start_stage_a4_auto_background(Path(args.ws), fwd)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return EXIT_DONE

    ddb_list = [t.strip() for t in str(args.dynamodb_tables or "").split(",") if t.strip()] or None
    res = run_stage_a4_auto(
        Path(args.ws),
        reset_cmd=args.reset_cmd,
        scenarios_tpl=args.scenarios,
        canary_tpl=args.canary_specs,
        base_url=args.base_url,
        asg_name=args.asg_name,
        rds_instance_id=args.rds_instance_id,
        cw_namespace=args.cw_namespace,
        dynamodb_tables=ddb_list,
        region=args.region,
        start_rps=float(args.start_rps),
        max_probe_steps=int(args.max_probe_steps),
        probe_duration_s=float(args.probe_duration_s),
        confirm_duration_s=float(args.confirm_duration_s),
        reset_timeout_s=max(600.0, float(getattr(args, "reset_timeout_s", 900.0))),
        skip_golden=bool(args.skip_golden),
        destroy_on_success=bool(args.destroy_on_success),
        overlap_cw=not bool(args.no_overlap_cw),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE if res.get("ok") else EXIT_ERROR


def _cmd_stage_a4_status(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.stage_a_accel import poll_stage_a4_auto_status

    res = poll_stage_a4_auto_status(Path(args.ws), tail_lines=int(args.tail_lines))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE


def _cmd_purge_ddb_tables(args: argparse.Namespace) -> int:
    from rsi_mono2esls.aws_ops.snapshot_reset import fast_purge_dynamodb_tables

    tables = [t.strip() for t in str(args.tables or "").split(",") if t.strip()]
    res = fast_purge_dynamodb_tables(
        tables,
        run_tag=str(args.run_tag or ""),
        region=str(args.region or "us-east-1"),
        prefer_in_region_lambda=not bool(args.local),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE if res.get("ok") else EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rsi-mono2esls")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate-seeds", help="Verify the 100-entry Seed Library and print harness stamp")

    p_run = sub.add_parser("run", help="Start or resume an A-E hybrid migration pipeline run")
    p_run.add_argument("--ws", required=True)
    p_run.add_argument("--monolith")
    p_run.add_argument("--template", default="hybrid_ae")
    p_run.add_argument("--mode", choices=("benchmark", "user"), default="benchmark")
    p_run.add_argument("--scenario", choices=("steady", "bursty"), default=None)
    p_run.add_argument("--max-workers", type=int, default=1)
    p_run.add_argument("--poll", type=float, default=2.0)
    p_run.add_argument("--no-handler", action="store_true")
    p_run.add_argument("--stop-after", default=None)
    p_run.add_argument(
        "--fast-eval",
        action="store_true",
        help="Shortcut for --eval-profile fast (45-60s fixed live AWS open-loop windows per load point)",
    )
    p_run.add_argument(
        "--eval-profile",
        choices=("adaptive", "fast", "paper"),
        default=None,
        help="V10.2: Lock evaluation protocol externally (default: 'adaptive', or 'fast' when --fast-eval is passed)",
    )
    p_run.add_argument(
        "--parallel-c1",
        action="store_true",
        help="C-OPT-1: Expand C1_v0 into shared + parallel per-unit workers after B4 closes",
    )
    p_run.add_argument(
        "--no-official-tests",
        action="store_true",
        help="Physically block Mono2Sls-artifacts/tests so A2 independently synthesizes E2E contract tests from monolith source (Track B)",
    )
    p_run.add_argument(
        "--max-arch-variants",
        type=int,
        default=None,
        help="V5-OPT-7: Maximum number of D-arch architecture variants to test (0=skip D-arch, 1=top-1 variant, default from defaults.yaml)",
    )
    p_run.add_argument(
        "--allow-h5-db-replacement",
        action="store_true",
        help="V7-OPT-2: Enable target-optimal track allowing scale-to-zero DB replacement evaluation in Stage B/C",
    )
    p_run.add_argument(
        "--eval-suite",
        default="",
        help="V9-OPT-1: Import a frozen Stage A evaluation suite directory and skip A1..A4",
    )
    p_run.add_argument(
        "--no-warm-resume",
        action="store_true",
        help="V9-OPT-2: Disable scoped warm session resume (force cold session for every attempt)",
    )
    p_run.add_argument(
        "--sync-only",
        action="store_true",
        help="V10.2: Explicitly opt into sync-only HTTP parity (relaxes full_async A2/A3/A4 gates and tags frozen suite manifest)",
    )

    p_freeze = sub.add_parser("freeze-eval-suite", help="V9-OPT-1: Export a validated Stage A workspace as a frozen reusable eval suite")
    p_freeze.add_argument("--ws", required=True)
    p_freeze.add_argument("--out", required=True)
    p_freeze.add_argument("--suite-id", default="")
    p_freeze.add_argument("--skip-checks", action="store_true")

    p_status = sub.add_parser("status", help="Show task board status")
    p_status.add_argument("--ws", required=True)

    p_resolve = sub.add_parser("resolve", help="Resolve a needs_human gate")
    p_resolve.add_argument("--ws", required=True)
    p_resolve.add_argument("--task", required=True)
    grp = p_resolve.add_mutually_exclusive_group(required=True)
    grp.add_argument("--accept", action="store_true")
    grp.add_argument("--reopen", action="store_true")
    p_resolve.add_argument("--comment", required=True)
    p_resolve.add_argument("--feedback", default="")
    p_resolve.add_argument("--recheck", action="store_true", help="Re-run deterministic checks without re-spawning worker")

    p_rework = sub.add_parser("rework", help="Send a closed task back for rework")
    p_rework.add_argument("--ws", required=True)
    p_rework.add_argument("--task", required=True)
    p_rework.add_argument("--template", default="hybrid_ae")
    p_rework.add_argument("--comment", required=True)
    p_rework.add_argument("--feedback", default="")
    p_rework.add_argument("--recheck", action="store_true")

    p_o6 = sub.add_parser("o6-review", help="List or approve/reject cross-app O6 Seed update proposals")
    p_o6.add_argument("--ledger-dir", required=True)
    p_o6.add_argument("--list", dest="list_only", action="store_true")
    p_o6.add_argument("--proposal-id", default="")
    p_o6.add_argument("--approve", action="store_true")
    p_o6.add_argument("--comment", default="")

    p_bcdk = sub.add_parser("generate-baseline-cdk", help="A-OPT-2 / V3-OPT-4: Generate parameterized A3 baseline CDK v2 project")
    p_bcdk.add_argument("--ws", required=True)
    p_bcdk.add_argument("--app-id", default="")
    p_bcdk.add_argument("--app-port", type=int, default=5000)
    p_bcdk.add_argument("--health-path", default="/health")
    p_bcdk.add_argument("--start-cmd", default="python3 run.py")
    p_bcdk.add_argument("--runtime", default="python", choices=("python", "nodejs"))
    p_bcdk.add_argument("--runtime-version", default="", help="Optional AL2023 runtime version (e.g. 22 for Node.js, 3.12 or 3.13 for Python)")
    p_bcdk.add_argument("--use-venv", action="store_true", help="Create /opt/monolith/.venv for Python baselines")
    p_bcdk.add_argument("--system-packages", default="", help="Comma-separated extra dnf packages (e.g. libcurl-devel,gcc)")
    p_bcdk.add_argument("--pre-start-cmd", default="", help="Optional command executed after deps install & DB env load (e.g. migrations)")
    p_bcdk.add_argument("--postgres-mode", default="none", choices=("none", "rds", "aurora"), help="Provision single-AZ managed PostgreSQL (Q1.7/H1)")
    p_bcdk.add_argument("--db-name", default="appdb")
    p_bcdk.add_argument("--db-user", default="appadmin")
    p_bcdk.add_argument("--db-engine-version", default="16")
    p_bcdk.add_argument("--monolith-dir", default="")
    p_bcdk.add_argument("--cw-namespace", default="RSI/Baseline")
    p_bcdk.add_argument("--tables-json", default="")

    p_mcdk = sub.add_parser("generate-migration-cdk", help="V12: Generate parameterized Stage C2 hybrid/serverless CDK v2 project")
    p_mcdk.add_argument("--ws", required=True)
    p_mcdk.add_argument("--variant", default="v0")
    p_mcdk.add_argument("--out-dir", default="")
    p_mcdk.add_argument("--db-replacement", default="", choices=("", "rds_postgresql", "aurora_serverless_v2", "dynamodb", "none"))
    p_mcdk.add_argument("--app-port", type=int, default=8000)
    p_mcdk.add_argument("--health-path", default="/health")
    p_mcdk.add_argument("--db-name", default="appdb")
    p_mcdk.add_argument("--force", action="store_true")

    p_sweep = sub.add_parser("bench-sweep", help="A-OPT-3 / E-OPT-1 / V3-OPT-5: Batch-run multi-point open-loop load sweep")
    p_sweep.add_argument("--ws", required=True)
    p_sweep.add_argument("--base-url", default="", help="Target ALB/APIGW URL (auto-discovered from baseline_infra/cdk_outputs.json if omitted)")
    p_sweep.add_argument("--scenarios", required=True, help="Scenarios JSON path (supports {label} placeholder, reloaded after --reset-cmd)")
    p_sweep.add_argument("--out-dir", required=True)
    p_sweep.add_argument("--points", default="", help="Comma-separated label:rps pairs (defaults to calibration L0..BURST)")
    p_sweep.add_argument("--duration-s", type=float, default=60.0)
    p_sweep.add_argument("--adaptive", action="store_true", default=True, help="Default enabled (V10.2): adaptive p99 convergence + warmup")
    p_sweep.add_argument("--no-adaptive", action="store_true", help="Opt out of adaptive mode (rejected when RSI_EVAL_PROFILE locks adaptive/paper)")
    p_sweep.add_argument("--adaptive-max-duration-s", type=float, default=None, help="V10.6: Optional cap for adaptive steady-state window duration")
    p_sweep.add_argument("--convergence-rel-tol", type=float, default=None, help="V10.6: Optional relative p99 convergence tolerance for adaptive early stop")
    p_sweep.add_argument("--warmup-slice-s", type=float, default=None, help="V11: Warmup slice duration in seconds (default 30s in adaptive mode)")
    p_sweep.add_argument("--resume", action="store_true", default=True, help="V10.6: Skip completed point.json checkpoints matching (label, target_rps) (default enabled)")
    p_sweep.add_argument("--no-resume", action="store_true", help="Force re-running all points even when matching point.json exists")
    p_sweep.add_argument("--skip-warmup-slices", type=int, default=1, help="V10.2: Discard N initial warmup slices in adaptive mode (default: 1)")
    p_sweep.add_argument("--min-healthy-l6", type=int, default=2, help="V10.2: Wait until ASG/ALB has >= N healthy instances before measuring L6_15x/L6_20x (default: 2)")
    p_sweep.add_argument("--scale-wait-timeout-s", type=float, default=420.0, help="Max seconds to wait for under-load ASG scale-out readiness")
    p_sweep.add_argument("--burst-baseline-rps", type=float, default=None, help="V11: Explicit BURST pre/cooldown baseline RPS (defaults to calibration L2 = 0.40*R_max)")
    p_sweep.add_argument("--burst-canary-duration-s", type=float, default=None, help="V11: Async canary window duration during BURST (defaults to 240s covering peak)")
    p_sweep.add_argument("--min-samples", type=int, default=30, help="V4-OPT-4: Minimum samples per category before marking inconclusive (0 disables)")
    p_sweep.add_argument("--canary-specs", default="", help="V2-OPT-2/V10.8: AsyncCanarySpec JSON path or workload_profile.json (supports {label} placeholder, reloaded after --reset-cmd)")
    p_sweep.add_argument("--local-canary", action="store_true", help="V10.7: Run async canaries locally instead of in-region Lambda (not recommended)")
    p_sweep.add_argument("--dynamodb-tables", default="", help="V10.7: Comma-separated DynamoDB table names to collect RRU/WRU variable cost")
    p_sweep.add_argument("--rds-instance-id", default="", help="V11: RDS DBInstanceIdentifier to auto-collect 1m AWS/RDS CPUUtilization")
    p_sweep.add_argument("--reset-cmd", default="", help="V3-OPT-5: Shell command executed before each load point ({label}, {rps}, {duration} supported)")
    p_sweep.add_argument("--reset-timeout-s", type=float, default=900.0, help="V11.1: Subprocess timeout in seconds for --reset-cmd (default: 900s)")
    p_sweep.add_argument("--asg-name", default="", help="V3-OPT-5: Auto-collect 1m ASG CPUUtilization for each load point window")
    p_sweep.add_argument("--cw-namespace", default="", help="V3-OPT-5: CloudWatch Agent namespace for auto-collecting mem_used_percent/mem_free")
    p_sweep.add_argument("--overlap-cw", action="store_true", help="V11: Pipeline 1-min CloudWatch/DynamoDB metric collection across consecutive load points")
    p_sweep.add_argument("--region", default="us-east-1")

    p_a1 = sub.add_parser("stage-a1-scan", help="V11-A1-ACCEL: Fast (<2s) deterministic static scanner for Python & Node.js monoliths")
    p_a1.add_argument("--monolith", required=True, help="Path to monolith source directory")
    p_a1.add_argument("--out", default="", help="Optional JSON output path")

    p_a3v = sub.add_parser("verify-a3-all", help="V11-A3-ACCEL: All-in-one A3 spec + CDK compliance + live ALB/CWAgent health + isolated smoke verifier")
    p_a3v.add_argument("--ws", required=True)
    p_a3v.add_argument("--alb-url", default="")
    p_a3v.add_argument("--asg-name", default="")
    p_a3v.add_argument("--health-path", default="")
    p_a3v.add_argument("--cw-namespace", default="")
    p_a3v.add_argument("--health-timeout-s", type=float, default=90.0)
    p_a3v.add_argument("--smoke-timeout-s", type=float, default=600.0)
    p_a3v.add_argument("--skip-smoke", action="store_true")
    p_a3v.add_argument("--install-cdk-deps", action="store_true", help="Populate shared CDK node_modules cache if cold")
    p_a3v.add_argument("--region", default="us-east-1")

    p_a4 = sub.add_parser("stage-a4-auto", help="V11-A4-ACCEL: Deterministic end-to-end Stage A4 calibration & 8-point M-asg sweep orchestrator")
    p_a4.add_argument("--ws", required=True)
    p_a4.add_argument("--base-url", default="")
    p_a4.add_argument("--asg-name", default="")
    p_a4.add_argument("--rds-instance-id", default="")
    p_a4.add_argument("--cw-namespace", default="")
    p_a4.add_argument("--dynamodb-tables", default="")
    p_a4.add_argument("--scenarios", default="", help="Optional scenarios JSON template (auto-inferred from loadtest/prepare_point.py if omitted)")
    p_a4.add_argument("--canary-specs", default="", help="Optional canary specs JSON template (auto-inferred if omitted)")
    p_a4.add_argument("--reset-cmd", default="", help="Optional pre-point reset+render command (auto-inferred from loadtest/prepare_point.py if omitted)")
    p_a4.add_argument("--start-rps", type=float, default=20.0)
    p_a4.add_argument("--max-probe-steps", type=int, default=12)
    p_a4.add_argument("--probe-duration-s", type=float, default=30.0)
    p_a4.add_argument("--confirm-duration-s", type=float, default=90.0)
    p_a4.add_argument("--reset-timeout-s", type=float, default=900.0)
    p_a4.add_argument("--skip-golden", action="store_true")
    p_a4.add_argument("--destroy-on-success", action="store_true")
    p_a4.add_argument("--no-overlap-cw", action="store_true")
    p_a4.add_argument("--detach", action="store_true", help="V11.2: Launch in background and return immediately (poll with stage-a4-status)")
    p_a4.add_argument("--region", default="us-east-1")

    p_a4s = sub.add_parser("stage-a4-status", help="V11.2: Poll live status of a detached stage-a4-auto run")
    p_a4s.add_argument("--ws", required=True)
    p_a4s.add_argument("--tail-lines", type=int, default=30)

    p_purge = sub.add_parser("purge-ddb-tables", help="V11.2: Fast in-region Lambda DynamoDB table purge (<2ms RTT)")
    p_purge.add_argument("--run-tag", default="", help="Run tag for rsi-loadprobe-<run-tag> (defaults to RSI_RUN_TAG)")
    p_purge.add_argument("--tables", required=True, help="Comma-separated DynamoDB table names to purge")
    p_purge.add_argument("--local", action="store_true", help="Force local multi-threaded purge instead of in-region Lambda")
    p_purge.add_argument("--region", default="us-east-1")

    args = parser.parse_args(argv)
    if args.cmd == "validate-seeds":
        return _cmd_validate_seeds(args)
    if args.cmd == "status":
        return _cmd_status(args)
    if args.cmd == "resolve":
        return _cmd_resolve(args)
    if args.cmd == "rework":
        return _cmd_rework(args)
    if args.cmd == "o6-review":
        return _cmd_o6_review(args)
    if args.cmd == "generate-baseline-cdk":
        return _cmd_generate_baseline_cdk(args)
    if args.cmd == "generate-migration-cdk":
        return _cmd_generate_migration_cdk(args)
    if args.cmd == "bench-sweep":
        return _cmd_bench_sweep(args)
    if args.cmd == "stage-a1-scan":
        return _cmd_stage_a1_scan(args)
    if args.cmd == "verify-a3-all":
        return _cmd_verify_a3_all(args)
    if args.cmd == "stage-a4-auto":
        return _cmd_stage_a4_auto(args)
    if args.cmd == "stage-a4-status":
        return _cmd_stage_a4_status(args)
    if args.cmd == "purge-ddb-tables":
        return _cmd_purge_ddb_tables(args)
    if args.cmd == "freeze-eval-suite":
        return _cmd_freeze_eval_suite(args)

    resolved_profile = args.eval_profile or ("fast" if args.fast_eval else "adaptive")
    flow = HybridMigrationFlow(
        mode=args.mode,
        target_scenario=args.scenario,
        fast_eval=bool(args.fast_eval or resolved_profile == "fast"),
        eval_profile=resolved_profile,
        parallel_c1_units=args.parallel_c1,
        max_arch_variants=args.max_arch_variants,
        allow_h5_db_replacement=args.allow_h5_db_replacement,
    )
    dispatcher = Dispatcher(
        ws=args.ws,
        monolith=args.monolith,
        template=args.template,
        flow=flow,
        max_workers=args.max_workers,
        poll_s=args.poll,
        handler=not args.no_handler,
        stop_after=args.stop_after,
        no_official_tests=args.no_official_tests,
        eval_suite_dir=args.eval_suite or None,
        warm_resume=not args.no_warm_resume,
        async_eval_mode="sync_only" if args.sync_only else None,
    )
    return dispatcher.run()


if __name__ == "__main__":
    sys.exit(main())
