"""Pluggable FlowPolicy & HybridMigrationFlow implementing A-E loops and symmetric D-arch + D-local."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.coord.checks import CheckResult, _read_json, make_variant_diag_check
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.coord.tools import write_json_atomic
from rsi_mono2esls.cost.inflection import resolve_diagnostic_point_key, select_fair_winner_and_ablation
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
        parallel_c1_units: bool = False,
        max_arch_variants: int | None = None,
        defaults: dict[str, Any] | None = None,
        hooks: dict[str, Callable[..., Any]] | None = None,
    ):
        self.mode = mode  # "benchmark" | "user"
        self.target_scenario = target_scenario
        self.fast_eval = fast_eval
        self.parallel_c1_units = parallel_c1_units
        self.max_arch_variants = max_arch_variants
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
        failed_stacks: dict[str, str] = {}
        if "teardown_variant" in self.hooks:
            self.hooks["teardown_variant"](dispatcher.ws, variant, spec)
        elif not self.hooks:
            destroyed_stacks, failed_stacks = self._destroy_aws_stacks_matching(
                run_tag=dispatcher.ws.name,
                variant_suffix=f"-{variant}",
            )
        rec_path = dispatcher.ws / "eval" / "variants" / f"{variant}-teardown.json"
        ok = len(failed_stacks) == 0
        write_json_atomic(
            rec_path,
            {
                "variant_id": variant,
                "stack_destroyed": ok,
                "stacks": destroyed_stacks,
                "failed_stacks": failed_stacks,
            },
        )
        if not ok:
            return CheckResult(
                "teardown_variant",
                False,
                f"[E-OPT-2] {variant} stack teardown failed: {failed_stacks}",
            )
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
            from rsi_mono2esls.aws_ops.cleanup_guard import (
                cleanup_orphan_run_lambdas,
                cleanup_run_s3_buckets,
                verify_zero_residual_resources,
            )
            from rsi_mono2esls.aws_ops.in_region_loadgen import destroy_in_region_probe

            probe_del = destroy_in_region_probe(dispatcher.ws.name, region="us-east-1")
            orphan_lam_del = cleanup_orphan_run_lambdas(run_tag=dispatcher.ws.name, region="us-east-1")
            stacks_del, stacks_failed = self._destroy_aws_stacks_matching(run_tag=dispatcher.ws.name, variant_suffix=None)
            ddb_del = self._destroy_tagged_dynamodb_tables(run_tag=dispatcher.ws.name)
            s3_del = cleanup_run_s3_buckets(run_tag=dispatcher.ws.name, region="us-east-1", dry_run=False)
            audit = verify_zero_residual_resources(run_tag=dispatcher.ws.name, region="us-east-1", dry_run=False)
            audit["destroyed_probe"] = probe_del
            audit["destroyed_orphan_lambdas"] = orphan_lam_del
            audit["destroyed_stacks"] = stacks_del
            audit["failed_stacks"] = stacks_failed
            audit["destroyed_dynamodb_tables"] = ddb_del
            audit["destroyed_s3_buckets"] = s3_del
            if stacks_failed:
                audit["clean"] = False
            write_json_atomic(audit_path, audit)
        elif not audit_path.is_file():
            from rsi_mono2esls.aws_ops.cleanup_guard import verify_zero_residual_resources

            audit = verify_zero_residual_resources(run_tag=dispatcher.ws.name, dry_run=True)
            write_json_atomic(audit_path, audit)
        return dispatcher.checks["check_e5_final"](dispatcher.ws)

    @staticmethod
    def _destroy_aws_stacks_matching(
        run_tag: str,
        variant_suffix: str | None = None,
        region: str = "us-east-1",
        max_wait_s: int = 2400,
    ) -> tuple[list[str], dict[str, str]]:
        """Destroy matching CloudFormation stacks with V5-OPT-1 pre-cleanup (orphan VPC Lambdas + S3 buckets),
        fast DELETE_FAILED abort, and 40-min ceiling for DocumentDB / VPC ENI teardown."""
        import boto3
        from rsi_mono2esls.aws_ops.cleanup_guard import cleanup_orphan_run_lambdas, empty_s3_bucket

        sess = boto3.Session(region_name=region)
        cf = sess.client("cloudformation")
        s3_client = sess.client("s3")
        s3_res = sess.resource("s3")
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

        destroyed: list[str] = []
        failed: dict[str, str] = {}
        # V5-OPT-1 pre-delete: release VPC ENIs held by out-of-stack helper Lambdas and empty stack S3 buckets
        for sname in targets:
            vpc_ids: set[str] = set()
            bucket_names: list[str] = []
            try:
                res_pag = cf.get_paginator("list_stack_resources")
                for rpage in res_pag.paginate(StackName=sname):
                    for res in rpage.get("StackResourceSummaries") or []:
                        rtype = res.get("ResourceType")
                        phys = str(res.get("PhysicalResourceId") or "")
                        if not phys:
                            continue
                        if rtype == "AWS::EC2::VPC":
                            vpc_ids.add(phys)
                        elif rtype == "AWS::S3::Bucket":
                            bucket_names.append(phys)
            except Exception:
                pass
            try:
                cleanup_orphan_run_lambdas(run_tag, region=region, vpc_ids=vpc_ids, boto_session=sess)
            except Exception:
                pass
            for bname in bucket_names:
                try:
                    empty_s3_bucket(s3_client, s3_res, bname, delete_bucket=False)
                except Exception:
                    pass
            try:
                cf.delete_stack(StackName=sname)
            except Exception as exc:
                failed[sname] = f"delete_stack error: {exc}"

        pending = [s for s in targets if s not in failed]
        deadline = time.time() + max_wait_s
        while pending and time.time() < deadline:
            next_pending: list[str] = []
            for sname in pending:
                try:
                    desc = cf.describe_stacks(StackName=sname).get("Stacks") or []
                except Exception:
                    destroyed.append(sname)  # CloudFormation raises ValidationError once stack is gone
                    continue
                if not desc:
                    destroyed.append(sname)
                    continue
                st = desc[0]
                status = str(st.get("StackStatus") or "")
                if status == "DELETE_COMPLETE":
                    destroyed.append(sname)
                elif status == "DELETE_FAILED":
                    reason = str(st.get("StackStatusReason") or "DELETE_FAILED")
                    try:
                        evs = cf.describe_stack_events(StackName=sname).get("StackEvents") or []
                        fail_evs = [
                            f"{e.get('LogicalResourceId')}({e.get('ResourceType')}): {e.get('ResourceStatusReason')}"
                            for e in evs[:20]
                            if e.get("ResourceStatus") == "DELETE_FAILED" and e.get("ResourceStatusReason")
                        ]
                        if fail_evs:
                            reason = f"{reason} | {'; '.join(fail_evs[:3])}"
                    except Exception:
                        pass
                    failed[sname] = f"DELETE_FAILED: {reason}"
                else:
                    next_pending.append(sname)
            pending = next_pending
            if pending:
                time.sleep(15)

        for sname in pending:
            failed[sname] = f"wait stack_delete_complete timed out after {max_wait_s}s (still DELETE_IN_PROGRESS)"
        return destroyed, failed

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

    @staticmethod
    def _reconcile_d_arch_against_manifest(
        candidates: list[Any],
        manifest: dict[str, Any] | None,
    ) -> tuple[list[Any], list[dict[str, Any]]]:
        """V5-OPT-5: Filter out zero-isolation D-arch candidates whose target compute form is already deployed in v0."""
        if not candidates or not isinstance(manifest, dict):
            return list(candidates), []

        # Collect deployed compute form per unit from flexible manifest shapes
        deployed_compute: dict[str, str] = {}
        for section_key in ("units", "services", "selected_units"):
            sec = manifest.get(section_key)
            if isinstance(sec, dict):
                for uid, meta in sec.items():
                    if isinstance(meta, dict):
                        cval = meta.get("compute") or meta.get("deployed_compute") or meta.get("runtime_kind")
                        if isinstance(cval, str) and cval.strip():
                            deployed_compute[str(uid)] = cval.strip().lower()
            elif isinstance(sec, list):
                for meta in sec:
                    if isinstance(meta, dict):
                        uid = meta.get("unit_id") or meta.get("id") or meta.get("name")
                        cval = meta.get("compute") or meta.get("deployed_compute") or meta.get("runtime_kind")
                        if uid and isinstance(cval, str) and cval.strip():
                            deployed_compute[str(uid)] = cval.strip().lower()

        if not deployed_compute:
            return list(candidates), []

        def _norm_compute(val: str) -> str:
            v = val.strip().lower()
            if "lambda" in v:
                return "lambda"
            if "fargate" in v or "ecs" in v:
                return "ecs"
            if "ec2" in v:
                return "ec2"
            return v

        kept: list[Any] = []
        skipped: list[dict[str, Any]] = []
        for cand in candidates:
            if getattr(cand, "axis", "") != "compute_interaction_entry":
                kept.append(cand)
                continue
            targets = list(getattr(cand, "target_units", None) or [])
            rs = cand.replacement_summary if isinstance(getattr(cand, "replacement_summary", None), dict) else {}
            target_compute = rs.get("to_compute") or rs.get("target_compute") or rs.get("compute")
            if not targets or not isinstance(target_compute, str) or not target_compute.strip():
                kept.append(cand)
                continue
            want_norm = _norm_compute(target_compute)
            matched = [u for u in targets if u in deployed_compute]
            if matched and len(matched) == len(targets) and all(_norm_compute(deployed_compute[u]) == want_norm for u in matched):
                skipped.append(
                    {
                        "variant_id": cand.variant_id,
                        "reason": (
                            f"zero_isolation: target_units {targets} 在 v0 实际 deployment_manifest 中已按 "
                            f"{ {u: deployed_compute[u] for u in matched} } 部署，与候选目标 {target_compute} 无架构隔离差"
                        ),
                    }
                )
            else:
                kept.append(cand)
        return kept, skipped

    @staticmethod
    def _select_d_arch_candidates(
        candidates: list[Any],
        v0_tuned: DiagnosticEvalReport,
        *,
        cost_above_masg: bool,
        max_vars: int,
    ) -> list[Any]:
        """Rank and pick up to `max_vars` D-arch candidates using B4 priority + v0-tuned bottleneck + dependency order (B-OPT-1)."""
        if not candidates or max_vars <= 0:
            return []

        by_id = {c.variant_id: c for c in candidates}
        bn_cat = (v0_tuned.bottleneck_category or "").lower()

        def _f_n_delta(cand: Any) -> float:
            if getattr(cand, "expected_f_n_delta_hourly_usd", None) is not None:
                return float(cand.expected_f_n_delta_hourly_usd)
            rs = cand.replacement_summary if isinstance(cand.replacement_summary, dict) else {}
            if "f_n_delta_hourly_usd" in rs:
                try:
                    return float(rs["f_n_delta_hourly_usd"])
                except (TypeError, ValueError):
                    pass
            return 0.0 if cand.axis == "h5_data_layer" else 0.04

        def _score(idx_cand: tuple[int, Any]) -> tuple[int, int, float, int]:
            idx, cand = idx_cand
            explicit_prio = int(getattr(cand, "priority", 99) or 99)
            f_delta = _f_n_delta(cand)
            # Bottleneck-aware bonus: when cost is above M-asg, prefer zero-fixed-cost (no-regret) data/interaction variants;
            # when SLO is unmet on a specific category, also prefer variants targeting units whose name overlaps the bottleneck.
            bottleneck_bonus = 0
            if cost_above_masg and f_delta <= 0.0:
                bottleneck_bonus -= 2
            if not v0_tuned.all_slo_passed and bn_cat:
                tokens = [t for t in bn_cat.replace("_", "-").split("-") if len(t) >= 4]
                if any(any(tok in u.lower() for tok in tokens) for u in (cand.target_units or [])):
                    bottleneck_bonus -= 1
            return (explicit_prio, bottleneck_bonus, f_delta, idx)

        ranked = [c for _, c in sorted(enumerate(candidates), key=_score)]
        picked: list[Any] = []
        picked_ids: set[str] = set()
        for cand in ranked:
            if len(picked) >= max_vars:
                break
            dep_id = getattr(cand, "depends_on_variant", None)
            if dep_id and dep_id in by_id and dep_id not in picked_ids:
                if len(picked) + 1 <= max_vars:
                    picked.append(by_id[dep_id])
                    picked_ids.add(dep_id)
                if len(picked) >= max_vars:
                    break
            if cand.variant_id not in picked_ids:
                picked.append(cand)
                picked_ids.add(cand.variant_id)
        return picked[:max_vars]

    @staticmethod
    def _compute_masg_reference_at_l4(ws: Path, cal: CalibrationReport) -> tuple[float, str, bool | None]:
        """Compute M-asg unit outcome cost on the SAME business-result denominator & achieved rate as variants (E-BUG-3)."""
        wl_raw = _read_json(ws / "storage" / "workload_profile.json") or {}
        flows = wl_raw.get("business_flows") or []
        outcome_unit = "completed_and_settled_order"
        outcomes_per_req = 1.0
        if flows and isinstance(flows[0], dict):
            outcome_unit = str(flows[0].get("outcome_unit") or outcome_unit)
            outcomes_per_req = max(float(flows[0].get("outcomes_per_request_mix") or 1.0), 1e-9)

        # Prefer archived M-asg achieved rate & real SLO status at L4 if present
        l4_rps = max(cal.load_points_rps.get("L4", 10.0), 0.1)
        masg_slo_passed: bool | None = None
        masg_raw = _read_json(ws / "eval" / "masg_baseline" / "masg_representative_points.json")
        if isinstance(masg_raw, dict):
            for pt in (masg_raw.get("points") or []):
                if isinstance(pt, dict) and str(pt.get("label")) == "L4":
                    ach = float(pt.get("achieved_rps") or 0.0)
                    if ach > 0:
                        l4_rps = ach
                    err = float(pt.get("error_rate_overall") or 0.0)
                    tp_ratio = float(pt.get("throughput_ratio") or 1.0)
                    if err > 0.001 or tp_ratio < 0.95:
                        masg_slo_passed = False
                    elif "slo_passed" in pt:
                        masg_slo_passed = bool(pt["slo_passed"])
                    break

        outcomes_per_hour = 3600.0 * l4_rps * outcomes_per_req
        hourly_cost = cal.monolith_hourly_fixed_cost_usd + cal.monolith_per_request_var_cost_usd * (3600.0 * l4_rps)
        unit_outcome_cost = hourly_cost / max(outcomes_per_hour, 1e-12)
        return unit_outcome_cost, outcome_unit, masg_slo_passed

    def _act_d_arch_decide(self, spec: TaskSpec, dispatcher: "Dispatcher") -> CheckResult:
        plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json")
        cal_raw = _read_json(dispatcher.ws / "storage" / "calibration_report.json")
        v0_raw = _read_json(dispatcher.ws / "eval" / "variants" / "v0-tuned.json")
        if not (plan_raw and cal_raw and v0_raw):
            return CheckResult("d_arch_decide", False, "missing migration_plan / calibration_report / v0-tuned")

        plan = MigrationPlan.model_validate(plan_raw)
        cal = CalibrationReport.model_validate(cal_raw)
        v0_tuned = DiagnosticEvalReport.model_validate(v0_raw)

        # Estimate reference M-asg unit outcome cost at L4 on the SAME business-result denominator (E-BUG-3)
        masg_unit_cost, _, _ = self._compute_masg_reference_at_l4(dispatcher.ws, cal)

        cond_slo = not v0_tuned.all_slo_passed
        cond_cost = v0_tuned.target_unit_outcome_cost_usd > masg_unit_cost
        cond_bench = self.mode == "benchmark" and len(plan.d_arch_candidates) > 0

        if not (cond_slo or cond_cost or cond_bench) or not plan.d_arch_candidates:
            write_json_atomic(
                dispatcher.ws / "eval" / "d_arch_decision.json",
                {"triggered": False, "variants_mounted": [], "reasons": []},
            )
            return CheckResult("d_arch_decide", True, "D-arch not triggered; proceeding with v0-tuned")

        # V5-OPT-5: Reconcile D-arch candidates against live v0 deployment_manifest before mounting
        manifest_raw = (
            _read_json(dispatcher.ws / "output" / "repo" / "infra" / "deployment_manifest.json")
            or _read_json(dispatcher.ws / "output" / "repo" / "infra" / "stack_outputs_v0.json")
        )
        reconciled_cands, skipped_zero_iso = self._reconcile_d_arch_against_manifest(
            plan.d_arch_candidates, manifest_raw
        )

        max_vars = (
            int(self.max_arch_variants)
            if self.max_arch_variants is not None
            else int(self.defaults["stage_d_controls"]["d_arch_max_variants"])
        )
        if max_vars <= 0:
            write_json_atomic(
                dispatcher.ws / "eval" / "d_arch_decision.json",
                {
                    "triggered": False,
                    "variants_mounted": [],
                    "reasons": ["max_arch_variants_zero"],
                    "max_arch_variants": max_vars,
                    "skipped_zero_isolation": skipped_zero_iso,
                },
            )
            return CheckResult("d_arch_decide", True, "D-arch skipped by --max-arch-variants 0; proceeding with v0-tuned")

        chosen = self._select_d_arch_candidates(
            reconciled_cands, v0_tuned, cost_above_masg=cond_cost, max_vars=max_vars
        )
        if not chosen:
            write_json_atomic(
                dispatcher.ws / "eval" / "d_arch_decision.json",
                {
                    "triggered": False,
                    "variants_mounted": [],
                    "reasons": [],
                    "skipped_zero_isolation": skipped_zero_iso,
                },
            )
            return CheckResult("d_arch_decide", True, f"all D-arch candidates skipped as zero-isolation: {skipped_zero_iso}")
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
                    scope=(
                        "output/repo/**",
                        "storage/cdk_compliance.json",
                        f"storage/variants/{vid}/**",
                        f"storage/stage_reports/C2_{vid}.json",
                    ),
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
                    scope=(
                        "storage/c3_functional_gate.json",
                        f"storage/variants/{vid}/**",
                        "tests/functional/**",
                        f"storage/stage_reports/C3_{vid}.json",
                    ),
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
                        f"storage/variants/{vid}/**",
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
            {
                "triggered": True,
                "variants_mounted": mounted,
                "reasons": reasons,
                "skipped_zero_isolation": skipped_zero_iso,
            },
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
        masg_denom: str | None = None
        masg_slo_passed: bool | None = None
        if cal_raw:
            cal = CalibrationReport.model_validate(cal_raw)
            masg_cost, masg_denom, masg_slo_passed = self._compute_masg_reference_at_l4(dispatcher.ws, cal)

        wl_raw = _read_json(dispatcher.ws / "storage" / "workload_profile.json") or {}
        cat_weights = {
            str(c["category_id"]): float(c["weight"])
            for c in (wl_raw.get("categories") or [])
            if isinstance(c, dict) and "category_id" in c and "weight" in c
        } or None

        d_cfg = self.defaults["stage_d_controls"]
        tie_band = float(d_cfg["winner_cost_tie_band"])
        slo_tier_band = float(d_cfg.get("winner_slo_tier_band", 0.15))
        pareto_pref = str(d_cfg.get("winner_pareto_preference", "cost_first"))

        # Align denominator symbol when variants kept default placeholder while workload defines explicit outcome_unit
        if masg_denom and all(r.outcome_denominator == "completed_and_settled_order" for r in tuned_reports.values()):
            masg_denom = tuned_reports[next(iter(tuned_reports))].outcome_denominator

        d_local_rounds: dict[str, int] = {}
        retained_rounds: dict[str, int] = {}
        for vid in tuned_reports:
            # V5-OPT-6: Prefer synchronized best.json if tuned.json drifted out of sync with retained best
            best_p = var_dir / f"{vid}-best.json"
            if best_p.is_file():
                best_obj = _read_json(best_p)
                if isinstance(best_obj, dict):
                    best_rep = DiagnosticEvalReport.model_validate(best_obj)
                    if best_rep.c3_passed and best_rep.stage_tag == "tuned":
                        tuned_reports[vid] = best_rep
            st = _read_json(self._d_local_state_path(dispatcher.coord, vid)) or {}
            if "round" in st:
                d_local_rounds[vid] = int(st["round"])
            if "retained_round" in st and st["retained_round"] is not None:
                retained_rounds[vid] = int(st["retained_round"])

        summary = select_fair_winner_and_ablation(
            tuned_reports,
            init_reports,
            masg_cost,
            tie_band,
            masg_slo_passed=masg_slo_passed,
            masg_outcome_denominator=masg_denom,
            category_weights=cat_weights,
            slo_tier_band=slo_tier_band,
            pareto_preference=pareto_pref,
            d_local_rounds_by_variant=d_local_rounds,
            retained_rounds_by_variant=retained_rounds,
        )
        write_json_atomic(dispatcher.ws / "eval" / "winner_selection.json", summary)

        if self.mode == "user" and summary.get("pareto_tradeoff"):
            dispatcher.human_gate(
                "HUMAN_WINNER_PARETO",
                (
                    f"检测到 Pareto 权衡前沿 {summary.get('pareto_frontier_variants')}（一高加权 SLO 达标、一低单位成本），"
                    "请确认最终进入 E_FULL 的胜出架构（见 eval/winner_selection.json）。"
                ),
                ["E_FULL"],
            )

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
        # 1. B4 user-mode scenario confirmation gate & C-OPT-1 optional per-unit parallel C1 expansion
        if spec.id == "B4":
            plan = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
            if self.mode == "user" and not self.target_scenario:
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

            if self.parallel_c1_units:
                selected_units = plan.get("selected_units") or {}
                extracted_uids = [
                    uid for uid, opt in selected_units.items() if isinstance(opt, dict) and opt.get("extract", True)
                ]
                existing = set(dispatcher.board.tasks().keys())
                if extracted_uids and "C1_v0_shared" not in existing:
                    shared_spec = TaskSpec(
                        id="C1_v0_shared",
                        runner="agent",
                        role="rsi-developer",
                        stage="C1_SHARED",
                        variant="v0",
                        deps=("B4",),
                        scope=(
                            "output/repo/shared/**",
                            "output/repo/tools/**",
                            "output/repo/infra/README.md",
                            "output/repo/pytest.ini",
                            "output/repo/tests/conftest.py",
                            "storage/stage_reports/C1_v0_shared.json",
                        ),
                        check=(),
                        max_turns=120,
                        timeout_min=60,
                    )
                    dispatcher.board.add_task(shared_spec.to_json(), shared_spec.deps)
                    unit_task_ids: list[str] = []
                    for uid in sorted(extracted_uids):
                        safe_uid = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in uid)
                        tid = f"C1_v0_u_{safe_uid}"
                        u_spec = TaskSpec(
                            id=tid,
                            runner="agent",
                            role="rsi-developer",
                            stage="C1_UNIT",
                            variant="v0",
                            deps=("C1_v0_shared",),
                            scope=(
                                f"output/repo/services/{uid}/**",
                                f"output/repo/tests/test_{safe_uid}*",
                                f"storage/stage_reports/{tid}.json",
                            ),
                            check=(),
                            max_turns=100,
                            timeout_min=60,
                        )
                        dispatcher.board.add_task(u_spec.to_json(), u_spec.deps)
                        dispatcher.board.add_dep("C1_v0", tid)
                        unit_task_ids.append(tid)
                    dispatcher.events.append("c1_parallel_expanded", shared="C1_v0_shared", units=unit_task_ids)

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
        if "run_d_local_verify" in self.hooks:
            # D-OPT-1: Deterministic deploy + Env readback + C3 + 1-window diag hook
            verify_res = self.hooks["run_d_local_verify"](dispatcher.ws, variant, r_num, spec)
            if isinstance(verify_res, dict) and not verify_res.get("ok", True):
                dispatcher.shadow.restore_all(state["best_snapshot"], prefixes=("output/",))
                state["no_gain_streak"] = int(state["no_gain_streak"]) + 1
                state["round"] = r_num
                write_json_atomic(state_path, state)
                return CheckResult(
                    "d_local_verify_failed",
                    False,
                    str(verify_res.get("summary") or "deterministic D-local verify failed"),
                    detail={"d_local_next_round": True, "round": r_num},
                    relay=f"第 {r_num} 轮确定性发运/校验失败并已自动回滚：{verify_res.get('summary')}",
                )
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
        opt_mode = str(cfg.get("d_local_optimization_mode", "cost_and_inflection_first"))
        min_cost_gain = float(cfg["d_local_cost_gain_min"])
        min_p99_gain = float(cfg["d_local_p99_gain_min"])
        min_roi_ratio = float(cfg.get("d_local_min_roi_ratio", 3.0))
        f_n_max_share = float(cfg.get("d_local_f_n_max_share_of_f_m", 0.12))
        f_n_hard_cap = float(cfg.get("d_local_f_n_hard_cap_share_of_f_m", 1.0))
        allow_f_n_cold_only = bool(cfg.get("d_local_allow_f_n_increase_for_cold_only", False))
        max_rounds = int(cfg["d_local_max_rounds_per_variant"])
        early_stop = int(cfg["d_local_early_stop_rounds"])

        cost_gain = (best_rep.target_unit_outcome_cost_usd - cand_rep.target_unit_outcome_cost_usd) / max(
            best_rep.target_unit_outcome_cost_usd, 1e-12
        )
        cost_increase = max(0.0, -cost_gain)

        # D-OPT-5 + Zero-PC First: Dynamic worst-SLO-ratio & Warm-vs-Cold targeting when per-point metrics exist
        cal_raw = _read_json(dispatcher.ws / "storage" / "calibration_report.json") or {}
        wl_raw = _read_json(dispatcher.ws / "storage" / "workload_profile.json") or {}
        crit_cats = {
            str(c["category_id"])
            for c in (wl_raw.get("categories") or [])
            if isinstance(c, dict) and c.get("critical_path")
        }
        cat_weights = {
            str(c["category_id"]): float(c["weight"])
            for c in (wl_raw.get("categories") or [])
            if isinstance(c, dict) and "category_id" in c and "weight" in c
        }

        def _point_stats(rep: DiagnosticEvalReport) -> tuple[int, int, float, float, int, bool, bool]:
            """Return (passed_cnt, crit_passed_cnt, weighted_pass_ratio, worst_slo_ratio,
            warm_passed_cnt, warm_all_passed, cold_only_breaches)."""
            pt = resolve_diagnostic_point_key(rep.points, rep.diagnostic_point)
            rows = [r for r in (rep.points.get(pt, []) if pt else []) if not r.insufficient_samples]
            if not rows:
                ok_int = 1 if rep.all_slo_passed else 0
                return ok_int, ok_int, float(ok_int), 0.0, ok_int, rep.all_slo_passed, False
            budgets: dict[str, float] = {}
            for e in ((cal_raw.get("steady_slos_by_point") or {}).get(pt) or []):
                if isinstance(e, dict) and "category_id" in e:
                    budgets[str(e["category_id"])] = float(e.get("max_allowed_p99_ms") or 1.0)
            p_cnt = sum(1 for r in rows if r.slo_passed)
            cp_cnt = sum(1 for r in rows if r.slo_passed and r.category_id in crit_cats)
            tot_w = sum(cat_weights.get(r.category_id, 1.0) for r in rows)
            pass_w = sum(cat_weights.get(r.category_id, 1.0) for r in rows if r.slo_passed)
            ratios = []
            warm_pass_cnt = 0
            failing_rows = []
            for r in rows:
                if r.slo_ratio is not None:
                    ratios.append(float(r.slo_ratio))
                elif r.category_id in budgets and budgets[r.category_id] > 0:
                    ratios.append(r.p99_ms / budgets[r.category_id])
                if not r.slo_passed:
                    failing_rows.append(r)
                # Warm feasibility: error-free AND (warm p99 within budget when measured, else overall slo_passed)
                err_ok = r.error_rate <= 0.001
                if r.p99_warm_ms is not None and r.category_id in budgets and budgets[r.category_id] > 0:
                    if err_ok and r.p99_warm_ms <= budgets[r.category_id]:
                        warm_pass_cnt += 1
                elif r.dominant_tail_cause == "cold_start" and err_ok:
                    warm_pass_cnt += 1
                elif r.slo_passed:
                    warm_pass_cnt += 1
            worst_r = max(ratios) if ratios else 0.0
            warm_all_ok = warm_pass_cnt == len(rows)
            cold_only = bool(failing_rows) and all(
                (r.dominant_tail_cause == "cold_start") and (r.error_rate <= 0.001) for r in failing_rows
            )
            return p_cnt, cp_cnt, (pass_w / max(tot_w, 1e-12)), worst_r, warm_pass_cnt, warm_all_ok, cold_only

        best_pcnt, best_cpcnt, best_wpass, best_worst_r, best_wcnt, best_warm_ok, best_cold_only = _point_stats(best_rep)
        cand_pcnt, cand_cpcnt, cand_wpass, cand_worst_r, cand_wcnt, cand_warm_ok, _cand_cold_only = _point_stats(cand_rep)

        p99_gain = (best_rep.bottleneck_p99_ms - cand_rep.bottleneck_p99_ms) / max(best_rep.bottleneck_p99_ms, 1e-12)
        if best_worst_r > 1.0 and cand_worst_r > 0.0:
            ratio_gain = (best_worst_r - cand_worst_r) / max(best_worst_r, 1e-12)
            # Use dynamic worst-SLO-ratio gain whenever the legacy bottleneck already passed or worst_ratio improved more
            latency_gain = max(p99_gain, ratio_gain)
        else:
            latency_gain = p99_gain

        # Two-stage constrained optimization (Zero-PC First / Cost & Inflection First):
        slo_newly_fixed = (not best_rep.all_slo_passed) and cand_rep.all_slo_passed
        net_pass_improved = (cand_pcnt > best_pcnt) and (cand_cpcnt >= best_cpcnt)
        has_point_rows = bool(best_rep.points and cand_rep.points)
        warm_non_degraded = (not has_point_rows) or (cand_wcnt >= best_wcnt)
        slo_non_degraded = (cand_rep.all_slo_passed or (not best_rep.all_slo_passed)) and warm_non_degraded and (
            (not has_point_rows) or (cand_pcnt >= best_pcnt and cand_cpcnt >= best_cpcnt)
        )

        # Zero-PC First F_n guards: duty-cycle redline (12% F_m), physical hard cap (F_n >= F_m), and cold-only block
        f_m = float(cal_raw.get("monolith_hourly_fixed_cost_usd") or 0.0)
        f_n_breach = False
        f_n_duty_breach = False
        f_n_cold_only_blocked = False
        f_n_drift_hourly = 0.0
        f_n_reduced = False
        f_n_drift_warning = ""
        if cand_rep.fixed_hourly_cost_usd is not None:
            prev_f_n = best_rep.fixed_hourly_cost_usd if best_rep.fixed_hourly_cost_usd is not None else 0.0
            f_n_drift_hourly = round(cand_rep.fixed_hourly_cost_usd - prev_f_n, 6)
            f_n_increased = f_n_drift_hourly > 1e-6
            f_n_reduced = f_n_drift_hourly < -1e-6
            if f_n_increased:
                if f_m > 0 and cand_rep.fixed_hourly_cost_usd >= f_n_hard_cap * f_m:
                    f_n_breach = True
                if f_m > 0 and cand_rep.fixed_hourly_cost_usd > f_n_max_share * f_m:
                    f_n_duty_breach = True
                if (not allow_f_n_cold_only) and (best_cold_only or best_warm_ok):
                    f_n_cold_only_blocked = True
                if f_m > 0:
                    h_day = 24.0 * cand_rep.fixed_hourly_cost_usd / f_m
                    f_n_drift_warning = (
                        f" [F_n漂移警告: +${f_n_drift_hourly:.4f}/h -> ${cand_rep.fixed_hourly_cost_usd:.4f}/h, "
                        f"占空比门槛 h*={h_day:.2f}h/天]"
                    )
            elif f_n_reduced and f_m > 0:
                h_day = 24.0 * cand_rep.fixed_hourly_cost_usd / f_m
                f_n_drift_warning = (
                    f" [F_n减负收益: ${f_n_drift_hourly:.4f}/h -> ${cand_rep.fixed_hourly_cost_usd:.4f}/h, "
                    f"占空比门槛降至 h*={h_day:.2f}h/天]"
                )

        # In cost_and_inflection_first mode, once Warm SLO is already met (or Overall SLO is met), enter Stage 2 (Cost & Inflection Optimization)
        stage2_cost_mode = best_rep.all_slo_passed or (
            opt_mode == "cost_and_inflection_first" and has_point_rows and best_warm_ok
        )
        if stage2_cost_mode:
            # Stage 2 (Zero-PC First): disallow cost increases and any F_n creep; reward cost cuts, F_n reduction, or free latency wins
            f_n_blocked = (f_n_drift_hourly > 1e-6)
            effective_gain = (not f_n_blocked) and (
                (cost_gain >= min_cost_gain)
                or (f_n_reduced and cost_increase <= 1e-9)
                or (latency_gain >= min_p99_gain and cost_increase <= 1e-9)
                or (slo_newly_fixed and cost_increase <= 1e-9)
            )
            if f_n_blocked:
                f_n_breach = True
        else:
            # Stage 1 (Warm/Overall feasibility): prioritize zero-F_n cost/latency levers; strictly block F_n >= F_m and cold-only PC
            roi_ok = (cost_increase <= 1e-9) or ((latency_gain / cost_increase) >= min_roi_ratio)
            effective_gain = (
                (cost_gain >= min_cost_gain)
                or (f_n_reduced and cost_increase <= 1e-9)
                or slo_newly_fixed
                or net_pass_improved
                or (latency_gain >= min_p99_gain and roi_ok)
            )
            if f_n_breach or f_n_cold_only_blocked:
                effective_gain = False
                f_n_breach = True
            elif f_n_duty_breach and opt_mode == "cost_and_inflection_first":
                # Only allow crossing the 12% burst duty-cycle redline if Warm SLO was broken AND overall SLO is newly fixed cleanly
                if not (slo_newly_fixed and (not best_warm_ok)):
                    effective_gain = False
                    f_n_breach = True

        # V5-OPT-4: Flag marginal compliance when worst_slo_ratio sits in [0.90, 1.10]
        marginal_compliance = bool(cand_worst_r > 0.0 and 0.90 <= cand_worst_r <= 1.10)
        marginal_note = (
            f" [边际合规警告: worst_ratio={cand_worst_r:.4f}∈[0.90,1.10]，建议下轮或选主前复测第2独立窗确认]"
            if marginal_compliance and cand_rep.all_slo_passed
            else ""
        )

        kept = bool(cand_rep.c3_passed and slo_non_degraded and effective_gain)
        if kept:
            attr = dict(cand_rep.component_attribution or {})
            attr["retained_round"] = r_num
            attr["marginal_compliance"] = marginal_compliance
            if f_n_drift_hourly != 0.0:
                attr["f_n_drift_hourly_usd"] = f_n_drift_hourly
            finalized = cand_rep.model_copy(update={"stage_tag": "tuned", "component_attribution": attr})
            write_json_atomic(best_path, finalized.model_dump())
            write_json_atomic(tuned_path, finalized.model_dump())
            state["no_gain_streak"] = 0
            state["retained_round"] = r_num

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
            verdict_msg = (
                f"第 {r_num} 轮有效改进已保留 (cost_gain={cost_gain:.1%}, p99_gain={p99_gain:.1%})"
                f"{f_n_drift_warning}{marginal_note}"
            )
        else:
            dispatcher.shadow.restore_all(state["best_snapshot"], prefixes=("output/",))
            shutil.copyfile(best_path, tuned_path)
            state["no_gain_streak"] = int(state["no_gain_streak"]) + 1
            verdict_msg = (
                f"第 {r_num} 轮未达保留门槛，已回滚至上一最优快照 "
                f"(c3={cand_rep.c3_passed}, slo_ok={slo_non_degraded}, f_n_breach={f_n_breach}, "
                f"cost_gain={cost_gain:.1%}, p99_gain={p99_gain:.1%}){f_n_drift_warning}"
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
            f_n_drift_hourly_usd=f_n_drift_hourly,
            f_n_breach=f_n_breach,
            marginal_compliance=marginal_compliance,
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
