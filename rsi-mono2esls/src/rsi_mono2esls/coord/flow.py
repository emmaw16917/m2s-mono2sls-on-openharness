"""Pluggable FlowPolicy & HybridMigrationFlow implementing A-E loops and symmetric D-arch + D-local."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.coord.checks import CheckResult, _read_json, make_variant_diag_check
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.coord.tools import write_json_atomic
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.o6_ledger import O6Ledger
from rsi_mono2esls.schemas import CalibrationReport, DiagnosticEvalReport, MigrationPlan, O6CaseNote

if TYPE_CHECKING:
    from rsi_mono2esls.coord.dispatcher import Dispatcher


class FlowPolicy(Protocol):
    fast_eval: bool
    def has_hook(self, action: str | None) -> bool: ...
    def register_actions(self, dispatcher: "Dispatcher") -> dict[str, Callable[[TaskSpec], CheckResult]]: ...
    def extra_checks(self, spec: TaskSpec, dispatcher: "Dispatcher") -> list[CheckResult]: ...
    def on_task_closed(self, spec: TaskSpec, dispatcher: "Dispatcher") -> None: ...
    def on_task_failed(self, spec: TaskSpec, results: list[CheckResult], dispatcher: "Dispatcher") -> bool: ...
    def on_task_blocked(self, spec: TaskSpec, sub: dict[str, Any], dispatcher: "Dispatcher") -> bool: ...


class HybridMigrationFlow:
    """Implements all closed-loop transitions of docs-workspace/hybrid-migration-pipeline-design.md:
    - A4 -> A3 automatic instance resize rollback when memory headroom < 20% (Q1.3)
    - B4 scenario gate (HUMAN_B4_SCENARIO in user mode; O8 Method B in benchmark mode)
    - C3_v0 -> C1_v0 (<=3 local fixes) or -> B4 rollback + O6 Case Note
    - C3_v{k} -> C1_v{k} (<=3 local fixes) or -> isolate infeasible variant + O6 Case Note + jump to TEARDOWN_v{k}
    - D_LOCAL_v* symmetric bounded tuning loop (<=5 rounds, 2-round non-improving early stop, Shadow rollback)
    - D_ARCH_DECIDE dynamic TaskBoard mounting of symmetric C1_v{k}..D_LOCAL_v{k}..TEARDOWN_v{k} chains
    - SELECT_WINNER fair `tuned vs tuned` comparison + 2x2 ablation + O7 L3 + O6 architectural Case Note
    """

    def __init__(
        self,
        mode: str = "benchmark",
        target_scenario: str | None = None,
        fast_eval: bool = False,
        defaults: dict[str, Any] | None = None,
        hooks: dict[str, Callable[..., Any]] | None = None,
    ):
        self.mode = mode  # "benchmark" | "user"
        self.target_scenario = target_scenario
        self.fast_eval = fast_eval
        self.defaults = defaults or load_defaults()
        # Optional driver hooks for offline unit/integration tests
        self.hooks = hooks or {}

    def has_hook(self, action: str | None) -> bool:
        return bool(action and action in self.hooks)

    def register_actions(self, dispatcher: "Dispatcher") -> dict[str, Callable[[TaskSpec], CheckResult]]:
        return {
            "run_a4_calibration": lambda spec: self._act_a4_calibration(spec, dispatcher),
            "run_c3_gate": lambda spec: self._act_c3_gate(spec, dispatcher),
            "run_e_init": lambda spec: self._act_e_init(spec, dispatcher),
            "d_arch_decide": lambda spec: self._act_d_arch_decide(spec, dispatcher),
            "teardown_variant": lambda spec: self._act_teardown_variant(spec, dispatcher),
            "select_winner": lambda spec: self._act_select_winner(spec, dispatcher),
            "run_e_full": lambda spec: self._act_e_full(spec, dispatcher),
            "cleanup_and_audit": lambda spec: self._act_cleanup_audit(spec, dispatcher),
        }

    # ------------------------------------------------------------------ deterministic dispatcher actions

    def _act_a4_calibration(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        if "run_a4_calibration" in self.hooks:
            self.hooks["run_a4_calibration"](dispatcher.ws, spec)
        return dispatcher.checks["check_a4_calibration"](dispatcher.ws)

    def _act_c3_gate(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        variant = spec.variant or "v0"
        if "run_c3_gate" in self.hooks:
            self.hooks["run_c3_gate"](dispatcher.ws, variant, spec)
        return dispatcher.checks["check_c3_functional"](dispatcher.ws)

    def _act_e_init(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        variant = spec.variant or "v0"
        if "run_e_init" in self.hooks:
            self.hooks["run_e_init"](dispatcher.ws, variant, spec)
        chk = make_variant_diag_check(variant, "init")
        return chk(dispatcher.ws)

    def _act_teardown_variant(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        variant = spec.variant or "v1"
        destroyed_stacks: list[str] = []
        if "teardown_variant" in self.hooks:
            self.hooks["teardown_variant"](dispatcher.ws, variant, spec)
        elif not self.hooks:
            destroyed_stacks = self._destroy_aws_stacks_matching(
                run_tag=dispatcher.ws.name,
                variant_suffix=f"-{variant}",
            )
        rec_path = dispatcher.ws / "eval" / "variants" / f"{variant}-teardown.json"
        write_json_atomic(rec_path, {"variant_id": variant, "stack_destroyed": True, "stacks": destroyed_stacks})
        return CheckResult("teardown_variant", True, f"{variant} stack destroyed ({destroyed_stacks}) and diagnostic artifacts archived")

    def _act_e_full(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        if "run_e_full" in self.hooks:
            self.hooks["run_e_full"](dispatcher.ws, spec)
        return dispatcher.checks["check_e_full"](dispatcher.ws)

    def _act_cleanup_audit(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        if "cleanup_and_audit" in self.hooks:
            self.hooks["cleanup_and_audit"](dispatcher.ws, spec)
        audit_path = dispatcher.ws / "eval" / "cleanup_audit.json"
        if not self.hooks:
            from rsi_mono2esls.aws_ops.cleanup_guard import verify_zero_residual_resources
            from rsi_mono2esls.aws_ops.in_region_loadgen import destroy_in_region_probe

            probe_del = destroy_in_region_probe(dispatcher.ws.name, region="us-east-1")
            stacks_del = self._destroy_aws_stacks_matching(run_tag=dispatcher.ws.name, variant_suffix=None)
            ddb_del = self._destroy_tagged_dynamodb_tables(run_tag=dispatcher.ws.name)
            audit = verify_zero_residual_resources(run_tag=dispatcher.ws.name, region="us-east-1", dry_run=False)
            audit["destroyed_probe"] = probe_del
            audit["destroyed_stacks"] = stacks_del
            audit["destroyed_dynamodb_tables"] = ddb_del
            write_json_atomic(audit_path, audit)
        elif not audit_path.is_file():
            from rsi_mono2esls.aws_ops.cleanup_guard import verify_zero_residual_resources

            audit = verify_zero_residual_resources(run_tag=dispatcher.ws.name, dry_run=True)
            write_json_atomic(audit_path, audit)
        return dispatcher.checks["check_e5_final"](dispatcher.ws)

    @staticmethod
    def _destroy_aws_stacks_matching(run_tag: str, variant_suffix: str | None = None, region: str = "us-east-1") -> list[str]:
        import boto3

        cf = boto3.client("cloudformation", region_name=region)
        paginator = cf.get_paginator("describe_stacks")
        targets: list[str] = []
        for page in paginator.paginate():
            for st in page.get("Stacks") or []:
                status = st.get("StackStatus", "")
                if status == "DELETE_COMPLETE":
                    continue
                sname = st["StackName"]
                tags = {t["Key"]: t["Value"] for t in (st.get("Tags") or [])}
                if tags.get("rsi:run") != run_tag and run_tag.lower() not in sname.lower():
                    continue
                if variant_suffix and not sname.lower().endswith(variant_suffix.lower()):
                    continue
                targets.append(sname)
        for sname in targets:
            try:
                cf.delete_stack(StackName=sname)
            except Exception:
                pass
        waiter = cf.get_waiter("stack_delete_complete")
        for sname in targets:
            try:
                waiter.wait(StackName=sname, WaiterConfig={"Delay": 10, "MaxAttempts": 90})
            except Exception:
                pass
        return targets

    @staticmethod
    def _destroy_tagged_dynamodb_tables(run_tag: str, region: str = "us-east-1") -> list[str]:
        import boto3

        tagging = boto3.client("resourcegroupstaggingapi", region_name=region)
        ddb = boto3.client("dynamodb", region_name=region)
        resp = tagging.get_resources(
            TagFilters=[{"Key": "rsi:run", "Values": [run_tag]}],
            ResourceTypeFilters=["dynamodb:table"],
        )
        deleted: list[str] = []
        for item in resp.get("ResourceTagMappingList") or []:
            arn = str(item.get("ResourceARN") or "")
            if ":table/" in arn:
                tname = arn.rsplit(":table/", 1)[-1]
                try:
                    ddb.delete_table(TableName=tname)
                    deleted.append(tname)
                except Exception:
                    pass
        return deleted

    # ------------------------------------------------------------------ D_ARCH_DECIDE & SELECT_WINNER

    def _act_d_arch_decide(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json")
        cal_raw = _read_json(dispatcher.ws / "storage" / "calibration_report.json")
        v0_raw = _read_json(dispatcher.ws / "eval" / "variants" / "v0-tuned.json")
        if not (plan_raw and cal_raw and v0_raw):
            return CheckResult("d_arch_decide", False, "missing migration_plan / calibration_report / v0-tuned")

        plan = MigrationPlan.model_validate(plan_raw)
        cal = CalibrationReport.model_validate(cal_raw)
        v0_tuned = DiagnosticEvalReport.model_validate(v0_raw)

        # Estimate reference M-asg unit cost at L4 for trigger condition 2
        l4_rps = max(cal.load_points_rps.get("L4", 10.0), 0.1)
        masg_unit_cost = (cal.monolith_hourly_fixed_cost_usd / (3600.0 * l4_rps)) + cal.monolith_per_request_var_cost_usd

        cond_slo = not v0_tuned.all_slo_passed
        cond_cost = v0_tuned.target_unit_outcome_cost_usd > masg_unit_cost
        cond_bench = self.mode == "benchmark" and len(plan.d_arch_candidates) > 0

        if not (cond_slo or cond_cost or cond_bench) or not plan.d_arch_candidates:
            write_json_atomic(
                dispatcher.ws / "eval" / "d_arch_decision.json",
                {"triggered": False, "variants_mounted": [], "reasons": []},
            )
            return CheckResult("d_arch_decide", True, "D-arch not triggered; proceeding with v0-tuned")

        max_vars = int(self.defaults["stage_d_controls"]["d_arch_max_variants"])
        chosen = plan.d_arch_candidates[:max_vars]
        existing = set(dispatcher.board.tasks().keys())
        mounted: list[str] = []
        prev_dep = spec.id

        for cand in chosen:
            vid = cand.variant_id
            if f"C1_{vid}" in existing:
                mounted.append(vid)
                prev_dep = f"TEARDOWN_{vid}"
                continue

            write_json_atomic(dispatcher.ws / "storage" / "variants" / f"{vid}_spec.json", cand.model_dump())

            chain = [
                TaskSpec(
                    id=f"C1_{vid}",
                    runner="agent",
                    role="rsi-developer",
                    stage="C1",
                    variant=vid,
                    deps=(prev_dep,),
                    scope=("output/repo/**", f"storage/stage_reports/C1_{vid}.json"),
                    check=("check_c1_monorepo",),
                    on_stale="rerun",
                ),
                TaskSpec(
                    id=f"C2_{vid}",
                    runner="agent",
                    role="rsi-cdk-engineer",
                    stage="C2",
                    variant=vid,
                    deps=(f"C1_{vid}",),
                    scope=("output/repo/**", "storage/cdk_compliance.json", f"storage/stage_reports/C2_{vid}.json"),
                    check=("check_c2_cdk",),
                    on_stale="rerun",
                ),
                TaskSpec(
                    id=f"C3_{vid}",
                    runner="agent",
                    role="rsi-benchmarker",
                    action="run_c3_gate",
                    stage="C3",
                    variant=vid,
                    deps=(f"C2_{vid}",),
                    scope=("storage/c3_functional_gate.json", "tests/functional/**", f"storage/stage_reports/C3_{vid}.json"),
                    check=("check_c3_functional",),
                    on_stale="rerun",
                ),
                TaskSpec(
                    id=f"E_INIT_{vid}",
                    runner="agent",
                    role="rsi-benchmarker",
                    action="run_e_init",
                    stage="E_INIT",
                    variant=vid,
                    deps=(f"C3_{vid}",),
                    scope=(f"eval/variants/{vid}-init.json", f"storage/stage_reports/E_INIT_{vid}.json"),
                    check=(f"check_{vid}_init",),
                    on_stale="rerun",
                ),
                TaskSpec(
                    id=f"D_LOCAL_{vid}",
                    runner="agent",
                    role="rsi-tuner",
                    stage="D_LOCAL",
                    variant=vid,
                    deps=(f"E_INIT_{vid}",),
                    scope=(
                        "output/repo/**",
                        "storage/cdk_compliance.json",
                        "storage/c3_functional_gate.json",
                        f"eval/variants/{vid}-*.json",
                        "ledger/**",
                        f"storage/stage_reports/D_LOCAL_{vid}.json",
                    ),
                    check=(),
                    on_stale="rerun",
                ),
                TaskSpec(
                    id=f"TEARDOWN_{vid}",
                    runner="dispatcher",
                    action="teardown_variant",
                    stage="TEARDOWN",
                    variant=vid,
                    deps=(f"D_LOCAL_{vid}",),
                    scope=(f"eval/variants/{vid}-teardown.json",),
                    check=(),
                ),
            ]
            for t_spec in chain:
                dispatcher.board.add_task(t_spec.to_json(), t_spec.deps)
            dispatcher.board.add_dep("SELECT_WINNER", f"TEARDOWN_{vid}")
            prev_dep = f"TEARDOWN_{vid}"
            mounted.append(vid)

        reasons = [
            name
            for name, active in (("slo_unmet", cond_slo), ("cost_above_masg", cond_cost), ("benchmark_ab", cond_bench))
            if active
        ]
        write_json_atomic(
            dispatcher.ws / "eval" / "d_arch_decision.json",
            {"triggered": True, "variants_mounted": mounted, "reasons": reasons},
        )
        dispatcher.events.append("d_arch_mounted", variants=mounted, reasons=reasons)
        return CheckResult("d_arch_decide", True, f"mounted symmetric D-arch + D-local pipelines for {mounted}")

    def _act_select_winner(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        var_dir = dispatcher.ws / "eval" / "variants"
        tuned_reports: dict[str, DiagnosticEvalReport] = {}
        init_reports: dict[str, DiagnosticEvalReport] = {}

        if var_dir.is_dir():
            for p in sorted(var_dir.glob("*-tuned.json")):
                rep = DiagnosticEvalReport.model_validate(_read_json(p))
                infeasible_marker = var_dir / f"{rep.variant_id}-infeasible.json"
                if not infeasible_marker.is_file() and rep.c3_passed:
                    tuned_reports[rep.variant_id] = rep
            for p in sorted(var_dir.glob("*-init.json")):
                rep = DiagnosticEvalReport.model_validate(_read_json(p))
                init_reports[rep.variant_id] = rep

        if not tuned_reports:
            return CheckResult("select_winner", False, "no feasible *-tuned.json variant reports found")

        cal_raw = _read_json(dispatcher.ws / "storage" / "calibration_report.json")
        masg_cost: float | None = None
        if cal_raw:
            cal = CalibrationReport.model_validate(cal_raw)
            l4_rps = max(cal.load_points_rps.get("L4", 10.0), 0.1)
            masg_cost = (cal.monolith_hourly_fixed_cost_usd / (3600.0 * l4_rps)) + cal.monolith_per_request_var_cost_usd

        tie_band = float(self.defaults["stage_d_controls"]["winner_cost_tie_band"])
        summary = select_fair_winner_and_ablation(tuned_reports, init_reports, masg_cost, tie_band)
        write_json_atomic(dispatcher.ws / "eval" / "winner_selection.json", summary)

        # Write O6 counterfactual Case Note if D-arch evaluated >= 2 tuned variants
        plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
        app_id = str(plan_raw.get("app_id") or dispatcher.ws.name)
        if len(tuned_reports) >= 2 and "v0" in tuned_reports:
            ledger = O6Ledger(dispatcher.ws / "ledger")
            v0_rep = tuned_reports["v0"]
            cand_by_id = {c["variant_id"]: c for c in (plan_raw.get("d_arch_candidates") or []) if isinstance(c, dict)}
            for vid, v_rep in sorted(tuned_reports.items()):
                if vid == "v0":
                    continue
                delta_pct = 100.0 * (v_rep.target_unit_outcome_cost_usd - v0_rep.target_unit_outcome_cost_usd) / max(
                    v0_rep.target_unit_outcome_cost_usd, 1e-12
                )
                better = (v_rep.all_slo_passed and not v0_rep.all_slo_passed) or (
                    v_rep.all_slo_passed == v0_rep.all_slo_passed and delta_pct < -tie_band * 100.0
                )
                c_meta = cand_by_id.get(vid) or {}
                seeds = list(c_meta.get("seed_ids") or (plan_raw.get("entry") or {}).get("seed_ids") or ["SEED-COMP-01"])
                ledger.record_case_note(
                    O6CaseNote(
                        note_id=f"CN-{app_id}-darch-{vid}",
                        app_id=app_id,
                        source_stage="D_arch_comparison",
                        baseline_variant="v0-tuned",
                        compared_variant=f"{vid}-tuned",
                        related_seed_ids=seeds,
                        direction="contradicts_seed" if better else "confirms_seed",
                        slo_delta_summary=f"v0_slo={v0_rep.all_slo_passed} vs {vid}_slo={v_rep.all_slo_passed}",
                        unit_cost_delta_pct=round(delta_pct, 2),
                        q36_root_cause=f"Fair tuned-vs-tuned comparison ({vid} bottleneck={v_rep.bottleneck_category})",
                        proposed_note=(
                            f"替代架构 {vid}-tuned 在调优后优于主方案 v0-tuned (成本变化 {delta_pct:.1f}%)"
                            if better
                            else f"主方案 v0-tuned 在双方完成 D-local 调优后仍保持最优 (对比 {vid}-tuned)"
                        ),
                    )
                )

        winner = summary["winner_variant_id"]
        return CheckResult("select_winner", True, f"winner={winner} (basis=tuned_vs_tuned, variants={sorted(tuned_reports)})")

    # ------------------------------------------------------------------ lifecycle callbacks

    def _d_local_state_path(self, coord_dir: Path, variant: str) -> Path:
        return coord_dir / f"d_local_{variant}_state.json"

    def on_task_closed(self, spec: TaskSpec, dispatcher: "Dispatcher") -> None:
        # 1. B4 user-mode scenario confirmation gate
        if spec.id == "B4" and self.mode == "user" and not self.target_scenario:
            plan = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
            diverged = any(
                isinstance(c, dict) and c.get("source_reason") == "o8_secondary_scenario"
                for c in (plan.get("d_arch_candidates") or [])
            )
            if diverged:
                dispatcher.human_gate(
                    "HUMAN_B4_SCENARIO",
                    "稳态与突发流量形态推导出不同架构方案，请确认进入 C 阶段的主方案（见 storage/migration_plan.json）。",
                    ["C1_v0"],
                )

        # 2. Initialize symmetric D_LOCAL state right when E_INIT_v* closes
        if spec.stage == "E_INIT":
            variant = spec.variant or "v0"
            init_file = dispatcher.ws / "eval" / "variants" / f"{variant}-init.json"
            best_file = dispatcher.ws / "eval" / "variants" / f"{variant}-best.json"
            tuned_file = dispatcher.ws / "eval" / "variants" / f"{variant}-tuned.json"
            if init_file.is_file():
                shutil.copyfile(init_file, best_file)
                shutil.copyfile(init_file, tuned_file)
                snap = dispatcher.shadow.snapshot(f"{variant}-init golden anchor")
                write_json_atomic(
                    self._d_local_state_path(dispatcher.coord, variant),
                    {"variant": variant, "round": 0, "no_gain_streak": 0, "best_snapshot": snap, "converged": False},
                )

    def extra_checks(self, spec: TaskSpec, dispatcher: "Dispatcher") -> list[CheckResult]:
        if spec.stage != "D_LOCAL":
            return []
        return [self._evaluate_d_local_round(spec, dispatcher)]

    def _evaluate_d_local_round(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        """Evaluate one D-local round against the 3 retention criteria, roll back on non-improvement,
        and either converge or schedule the next tuning round (identically for v0 and D-arch v1/v2)."""
        variant = spec.variant or "v0"
        state_path = self._d_local_state_path(dispatcher.coord, variant)
        state = _read_json(state_path) or {
            "variant": variant,
            "round": 0,
            "no_gain_streak": 0,
            "best_snapshot": dispatcher.shadow.snapshot(f"{variant}-fallback-anchor"),
            "converged": False,
        }
        if state.get("converged"):
            return make_variant_diag_check(variant, "tuned")(dispatcher.ws)

        r_num = int(state["round"]) + 1
        if "run_d_local_quick_eval" in self.hooks:
            self.hooks["run_d_local_quick_eval"](dispatcher.ws, variant, r_num, spec)

        best_path = dispatcher.ws / "eval" / "variants" / f"{variant}-best.json"
        tuned_path = dispatcher.ws / "eval" / "variants" / f"{variant}-tuned.json"
        cand_path = dispatcher.ws / "eval" / "variants" / f"{variant}-round-{r_num}.json"
        if not cand_path.is_file():
            cand_path = tuned_path

        best_rep = DiagnosticEvalReport.model_validate(_read_json(best_path))
        cand_raw = _read_json(cand_path)
        if cand_raw is None:
            return CheckResult(
                "d_local_round",
                False,
                f"missing diagnostic output {cand_path.name}",
                relay=f"本轮调优未产出快速回归指标文件 eval/variants/{variant}-round-{r_num}.json。",
            )
        cand_rep = DiagnosticEvalReport.model_validate(cand_raw)

        cfg = self.defaults["stage_d_controls"]
        min_cost_gain = float(cfg["d_local_cost_gain_min"])
        min_p99_gain = float(cfg["d_local_p99_gain_min"])
        max_rounds = int(cfg["d_local_max_rounds_per_variant"])
        early_stop = int(cfg["d_local_early_stop_rounds"])

        cost_gain = (best_rep.target_unit_outcome_cost_usd - cand_rep.target_unit_outcome_cost_usd) / max(
            best_rep.target_unit_outcome_cost_usd, 1e-12
        )
        p99_gain = (best_rep.bottleneck_p99_ms - cand_rep.bottleneck_p99_ms) / max(best_rep.bottleneck_p99_ms, 1e-12)

        slo_non_degraded = cand_rep.all_slo_passed or (not best_rep.all_slo_passed)
        slo_newly_fixed = (not best_rep.all_slo_passed) and cand_rep.all_slo_passed
        effective_gain = slo_newly_fixed or (cost_gain >= min_cost_gain) or (p99_gain >= min_p99_gain)

        kept = bool(cand_rep.c3_passed and slo_non_degraded and effective_gain)
        if kept:
            finalized = cand_rep.model_copy(update={"stage_tag": "tuned"})
            write_json_atomic(best_path, finalized.model_dump())
            write_json_atomic(tuned_path, finalized.model_dump())
            state["no_gain_streak"] = 0

            plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
            app_id = str(plan_raw.get("app_id") or dispatcher.ws.name)
            O6Ledger(dispatcher.ws / "ledger").record_case_note(
                O6CaseNote(
                    note_id=f"CN-{app_id}-dlocal-{variant}-r{r_num}",
                    app_id=app_id,
                    source_stage="D_local",
                    baseline_variant=f"{variant}-prev",
                    compared_variant=f"{variant}-r{r_num}",
                    related_seed_ids=["SEED-TUNE-01"],
                    direction="confirms_seed",
                    slo_delta_summary=f"slo_passed={cand_rep.all_slo_passed}",
                    unit_cost_delta_pct=round(-100.0 * cost_gain, 2),
                    q36_root_cause=f"bottleneck={cand_rep.bottleneck_category}, p99_gain={100.0 * p99_gain:.1f}%",
                    proposed_note=f"{variant} 第 {r_num} 轮局部调优有效保留",
                )
            )
            state["best_snapshot"] = dispatcher.shadow.snapshot(f"{variant} d_local r{r_num} kept")
            verdict_msg = f"第 {r_num} 轮有效改进已保留 (cost_gain={cost_gain:.1%}, p99_gain={p99_gain:.1%})"
        else:
            dispatcher.shadow.restore_all(state["best_snapshot"], prefixes=("output/",))
            shutil.copyfile(best_path, tuned_path)
            state["no_gain_streak"] = int(state["no_gain_streak"]) + 1
            verdict_msg = (
                f"第 {r_num} 轮未达保留门槛，已回滚至上一最优快照 "
                f"(c3={cand_rep.c3_passed}, slo_ok={slo_non_degraded}, cost_gain={cost_gain:.1%}, p99_gain={p99_gain:.1%})"
            )

        state["round"] = r_num
        converged = (r_num >= max_rounds) or (int(state["no_gain_streak"]) >= early_stop)
        state["converged"] = converged
        write_json_atomic(state_path, state)
        dispatcher.events.append(
            "d_local_round",
            task=spec.id,
            variant=variant,
            round=r_num,
            kept=kept,
            no_gain_streak=state["no_gain_streak"],
            converged=converged,
        )

        if converged:
            return CheckResult(
                "d_local_converged",
                True,
                f"{variant} D-local converged at round {r_num} (streak={state['no_gain_streak']})",
            )

        return CheckResult(
            "d_local_continue",
            False,
            f"{variant} D-local round {r_num}/{max_rounds} done; continuing",
            detail={"d_local_next_round": True, "round": r_num},
            relay=f"{verdict_msg}。当前连续无增益轮次={state['no_gain_streak']}/{early_stop}，请基于最新瓶颈继续下一轮调优。",
        )

    def on_task_failed(self, spec: TaskSpec, results: list[CheckResult], dispatcher: "Dispatcher") -> bool:
        # 1. D-local intentional next-round continuation (not an error attempt!)
        if spec.stage == "D_LOCAL":
            cont = next((r for r in results if r.detail.get("d_local_next_round")), None)
            if cont is not None:
                dispatcher.board.report_gate(spec.id, False)
                dispatcher.events.append("round_start", task=spec.id, cause="d_local_next_round", mode="rerun")
                dispatcher.add_feedback(spec.id, f"D_LOCAL r{cont.detail['round']}", cont.relay)
                dispatcher.board.set_status(spec.id, "rework")
                return True

        # 2. A4 memory headroom < 20% -> automatic rollback to A3 (Q1.3)
        if spec.id == "A4" and any(r.detail.get("memory_headroom_violated") for r in results):
            relay = "\n".join(r.relay for r in results if r.relay)
            dispatcher.request_rework("A3", relay, reason="a4_memory_headroom", by="A4")
            dispatcher.wait_for_upstream("A4", "a4_memory_headroom")
            return True

        # 3. C3 functional gate failure -> <= 3 local fixes to C1_v*, else B4 rollback (v0) or isolate variant (vk)
        if spec.stage == "C3":
            return self._handle_c3_failure(spec, results, dispatcher)

        return False

    def _handle_c3_failure(self, spec: TaskSpec, results: list[CheckResult], dispatcher: "Dispatcher") -> bool:
        variant = spec.variant or "v0"
        c1_id = f"C1_{variant}"
        max_fixes = int(self.defaults["stage_c_defaults"]["c3_max_local_fix_rounds"])
        arch_blocker = any(r.detail.get("architectural_blocker") for r in results)
        relay = "\n".join(r.relay for r in results if not r.ok and r.relay) or "C3 功能门槛未通过"

        # Count local fixes since last B4 rework (for v0) or total for variant
        b4_reworks = len(dispatcher.events.of_task("B4", "round_start"))
        fix_key = f"c3_fix_{variant}_b4r{b4_reworks}"
        used_fixes = sum(
            1 for e in dispatcher.events.of_task(c1_id, "round_start") if e.get("reason") == fix_key
        )

        if not arch_blocker and used_fixes < max_fixes:
            dispatcher.request_rework(
                c1_id,
                f"C3 功能门槛第 {used_fixes + 1}/{max_fixes} 次局部修复反馈：\n{relay}",
                reason=fix_key,
                by=spec.id,
            )
            dispatcher.wait_for_upstream(spec.id, fix_key)
            return True

        # Exceeded local fix budget or exposed architectural blocker -> record O6 Case Note
        plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
        app_id = str(plan_raw.get("app_id") or dispatcher.ws.name)
        seeds = list((plan_raw.get("entry") or {}).get("seed_ids") or ["SEED-ENTRY-01"])
        O6Ledger(dispatcher.ws / "ledger").record_case_note(
            O6CaseNote(
                note_id=f"CN-{app_id}-c3fail-{variant}-{b4_reworks}",
                app_id=app_id,
                source_stage="C3_rollback",
                baseline_variant="monolith",
                compared_variant=variant,
                related_seed_ids=seeds,
                direction="exposes_hidden_constraint",
                slo_delta_summary="C3 functional gate failed",
                unit_cost_delta_pct=0.0,
                q36_root_cause=relay[:400],
                proposed_note=f"{variant} 在 C3 暴露阻塞性约束（arch_blocker={arch_blocker}, fixes={used_fixes}）",
            )
        )

        if variant == "v0":
            if dispatcher.rework_budget_ok("B4"):
                dispatcher.request_rework(
                    "B4",
                    f"主方案 v0 在 C3 经 {used_fixes} 轮修复仍失败（arch_blocker={arch_blocker}），请回退替换次优候选或调整边界：\n{relay}",
                    reason="c3_arch_rollback",
                    by=spec.id,
                )
                dispatcher.wait_for_upstream(spec.id, "c3_arch_rollback")
                return True
            return False

        # Exploratory D-arch variant v1/v2: isolate failure, do NOT disturb B4 or v0-tuned!
        write_json_atomic(
            dispatcher.ws / "eval" / "variants" / f"{variant}-infeasible.json",
            {"variant_id": variant, "c3_passed": False, "architectural_blocker": arch_blocker, "reason": relay},
        )
        dispatcher.events.append("d_arch_variant_infeasible", variant=variant, task=spec.id, reason=relay[:300])
        dispatcher.pass_task(spec.id)  # closes C3_vk so we can skip-close E_INIT_vk & D_LOCAL_vk cleanly
        dispatcher.board.force_skip_close(f"E_INIT_{variant}", reason=f"{variant} infeasible at C3")
        dispatcher.board.force_skip_close(f"D_LOCAL_{variant}", reason=f"{variant} infeasible at C3")
        return True

    def on_task_blocked(self, spec: TaskSpec, sub: dict[str, Any], dispatcher: "Dispatcher") -> bool:
        if spec.stage in ("C1", "C2") and sub.get("architectural_blocker"):
            fake_res = [
                CheckResult(
                    "worker_arch_blocker",
                    False,
                    str(sub.get("reason") or "worker reported architectural blocker"),
                    detail={"architectural_blocker": True},
                    relay=f"{sub.get('reason', '')}\n证据：{sub.get('evidence', '')}",
                )
            ]
            return self._handle_c3_failure(spec, fake_res, dispatcher)

        raw = str(sub.get("suspected_module") or "").strip()
        all_ids = {tid.upper(): tid for tid in dispatcher.board.tasks()}
        target = all_ids.get(raw.upper())
        if not target or target == spec.id or spec.id not in dispatcher.board.downstream_of(target):
            return False
        if not dispatcher.rework_budget_ok(target):
            return False
        text = f"{spec.id} 报告受阻，定位上游任务 {target}：\n{sub.get('reason', '')}\n证据：\n{sub.get('evidence', '')}"
        dispatcher.request_rework(target, text, reason="blocked", by=spec.id)
        dispatcher.wait_for_upstream(spec.id, "blocked")
        return True
