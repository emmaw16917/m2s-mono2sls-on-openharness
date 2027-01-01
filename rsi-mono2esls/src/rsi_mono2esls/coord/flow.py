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
from rsi_mono2esls.schemas import (
    CalibrationReport,
    DArchCandidateSpec,
    DiagnosticEvalReport,
    MigrationPlan,
    O6CaseNote,
)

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
        eval_profile: str | None = None,
        parallel_c1_units: bool = False,
        max_arch_variants: int | None = None,
        allow_h5_db_replacement: bool = False,
        defaults: dict[str, Any] | None = None,
        hooks: dict[str, Callable[..., Any]] | None = None,
    ):
        self.mode = mode  # "benchmark" | "user"
        self.target_scenario = target_scenario
        self.eval_profile = eval_profile or ("fast" if fast_eval else "adaptive")
        if self.eval_profile not in ("adaptive", "fast", "paper"):
            raise ValueError(f"Unsupported eval_profile={self.eval_profile!r}")
        self.fast_eval = bool(fast_eval or self.eval_profile == "fast")
        self.parallel_c1_units = parallel_c1_units
        self.max_arch_variants = max_arch_variants
        self.allow_h5_db_replacement = allow_h5_db_replacement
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
    def _extract_v0_measured_attribution(
        v0_tuned: DiagnosticEvalReport,
        cal: CalibrationReport | None = None,
    ) -> dict[str, Any]:
        """V6-OPT-2: Extract measured cost & performance attribution signals from v0-tuned for D-arch ranking."""
        from rsi_mono2esls.cost.inflection import resolve_diagnostic_point_key

        ca = v0_tuned.component_attribution if isinstance(v0_tuned.component_attribution, dict) else {}
        pt_key = resolve_diagnostic_point_key(v0_tuned.points, v0_tuned.diagnostic_point)

        # --- 1. Measured hourly cost breakdown -> canonical domain shares ---
        raw_components: dict[str, float] = {}
        cost_block = ca.get("cost") if isinstance(ca.get("cost"), dict) else {}
        ppcu = ca.get("per_point_cost_and_usage") if isinstance(ca.get("per_point_cost_and_usage"), dict) else {}
        ppcu_pt = ppcu.get(pt_key) if (pt_key and isinstance(ppcu.get(pt_key), dict)) else {}
        ppcu_cost = ppcu_pt.get("cost") if isinstance(ppcu_pt.get("cost"), dict) else {}
        fixed_cost_block = ca.get("fixed_hourly_cost") if isinstance(ca.get("fixed_hourly_cost"), dict) else {}
        cand_dicts: list[Any] = [
            (cost_block.get("fully_measured_this_round") or {}).get("component_hourly_usd")
            if isinstance(cost_block.get("fully_measured_this_round"), dict)
            else None,
            cost_block.get("component_hourly_usd"),
            (cost_block.get("method_identical_primary") or {}).get("component_hourly_usd")
            if isinstance(cost_block.get("method_identical_primary"), dict)
            else None,
            ppcu_cost.get("component_hourly_usd"),
            ppcu_pt.get("component_hourly_usd"),
            ca.get("component_hourly_usd"),
            fixed_cost_block.get("component_hourly_usd"),
        ]
        for d in cand_dicts:
            if isinstance(d, dict) and d:
                for k, v in d.items():
                    try:
                        fv = float(v)
                        if fv >= 0.0:
                            raw_components[str(k).lower()] = fv
                    except (TypeError, ValueError):
                        pass
                if raw_components:
                    break

        if not raw_components:
            # Fallback for flat *_hourly_usd attribution blocks (e.g. cost_and_capacity_attribution)
            flat_block = (
                ca.get("cost_and_capacity_attribution")
                if isinstance(ca.get("cost_and_capacity_attribution"), dict)
                else cost_block
            )
            skip_prefixes = ("total_", "included_", "excluded_", "fixed_", "managed_db_", "compute_and_api_", "window_")
            if isinstance(flat_block, dict):
                for k, v in flat_block.items():
                    kl = str(k).lower()
                    if kl.endswith("_hourly_usd") and not any(kl.startswith(p) for p in skip_prefixes):
                        try:
                            fv = float(v)
                            if fv >= 0.0:
                                raw_components[kl] = fv
                        except (TypeError, ValueError):
                            pass

        bucket_usd = {"entry": 0.0, "database": 0.0, "messaging": 0.0, "compute": 0.0}
        for k, fv in raw_components.items():
            if any(tok in k for tok in ("api_gateway", "apigw", "alb", "nlb", "entry", "gateway")):
                bucket_usd["entry"] += fv
            elif any(tok in k for tok in ("database", "dynamodb", "docdb", "rds", "aurora", "mongo", "postgres", "mysql", "db")):
                bucket_usd["database"] += fv
            elif any(tok in k for tok in ("messaging", "sqs", "sns", "eventbridge", "step_function", "queue", "bus")):
                bucket_usd["messaging"] += fv
            elif any(tok in k for tok in ("lambda", "ecs", "fargate", "ec2", "compute")):
                bucket_usd["compute"] += fv

        total_bucket_usd = sum(bucket_usd.values())
        cost_shares = {
            k: round(v / total_bucket_usd, 4) if total_bucket_usd > 0 else 0.0 for k, v in bucket_usd.items()
        }

        measured_f_n: float | None = v0_tuned.fixed_hourly_cost_usd
        if measured_f_n is None:
            for src in (cost_block, ca.get("cost_and_capacity_attribution")):
                if isinstance(src, dict) and src.get("fixed_hourly_cost_usd") is not None:
                    try:
                        measured_f_n = float(src["fixed_hourly_cost_usd"])
                        break
                    except (TypeError, ValueError):
                        pass

        f_m_hourly = float(cal.monolith_hourly_fixed_cost_usd) if cal is not None else None

        # --- 2. Measured performance attribution (failing/marginal categories, tail causes, error/async breaches) ---
        cat_rows = list(v0_tuned.points.get(pt_key, [])) if pt_key else []
        failing_cats: list[dict[str, Any]] = []
        marginal_cats: list[dict[str, Any]] = []
        worst_slo_ratio = 0.0
        has_warm_breach = False
        has_cold_breach = False
        has_error_breach = False
        has_async_breach = False
        warm_breach_severity = 0.0

        for row in cat_rows:
            ratio = float(row.slo_ratio) if row.slo_ratio is not None else 0.0
            worst_slo_ratio = max(worst_slo_ratio, ratio)
            cause = row.dominant_tail_cause or ""
            modes: list[str] = []
            if cause in ("warm_execution", "mixed") or (ratio > 1.0 and cause != "cold_start"):
                modes.append("warm_latency")
            if cause in ("cold_start", "mixed"):
                modes.append("cold_start")
            if float(row.error_rate or 0.0) >= 0.001:
                modes.append("error_rate")
            if row.async_completion_rate is not None and float(row.async_completion_rate) < 0.95:
                modes.append("async_completion")

            entry = {
                "category_id": row.category_id,
                "slo_ratio": ratio,
                "dominant_tail_cause": cause or None,
                "error_rate": float(row.error_rate or 0.0),
                "async_completion_rate": row.async_completion_rate,
                "modes": modes,
            }
            if not row.slo_passed:
                failing_cats.append(entry)
                if "warm_latency" in modes:
                    has_warm_breach = True
                    warm_breach_severity = max(warm_breach_severity, max(0.0, ratio - 1.0))
                if "cold_start" in modes:
                    has_cold_breach = True
                if "error_rate" in modes:
                    has_error_breach = True
                if "async_completion" in modes:
                    has_async_breach = True
            elif ratio >= 0.90:
                marginal_cats.append(entry)
                if cause in ("warm_execution", "mixed") or (row.p99_warm_ms is not None and row.p99_warm_ms >= 0.85 * row.p99_ms):
                    has_warm_breach = True

        # --- 3. Per-function Lambda hotspots (GB-s share & billed p99 duration) ---
        fn_map: dict[str, dict[str, Any]] = {}
        for k, v in ca.items():
            if str(k).startswith("lambda_reports_by_function") and isinstance(v, dict):
                fn_map = v
                break
        if not fn_map and isinstance(ca.get("lambda_report"), dict) and isinstance(ca["lambda_report"].get("by_function"), dict):
            fn_map = ca["lambda_report"]["by_function"]

        unit_hotspots: dict[str, dict[str, float]] = {}
        total_gb_s = 0.0
        for fname, meta in fn_map.items():
            if not isinstance(meta, dict):
                continue
            gb_s = float(meta.get("gb_s") or meta.get("billed_gb_seconds") or 0.0)
            p99_dur = float(meta.get("p99") or meta.get("p99_duration_ms") or 0.0)
            cold_cnt = float(meta.get("cold") or meta.get("cold_starts") or 0.0)
            total_gb_s += max(0.0, gb_s)
            unit_hotspots[str(fname).lower()] = {"gb_s": gb_s, "p99_ms": p99_dur, "cold_starts": cold_cnt}
        if total_gb_s > 0:
            for meta in unit_hotspots.values():
                meta["gb_s_share"] = round(meta["gb_s"] / total_gb_s, 4)

        return {
            "has_cost_breakdown": total_bucket_usd > 0,
            "cost_bucket_hourly_usd": {k: round(v, 6) for k, v in bucket_usd.items()},
            "cost_shares": cost_shares,
            "measured_f_n_hourly_usd": measured_f_n,
            "f_m_hourly_usd": f_m_hourly,
            "diagnostic_point": pt_key,
            "failing_categories": failing_cats,
            "marginal_categories": marginal_cats,
            "worst_slo_ratio": round(worst_slo_ratio, 4),
            "has_warm_breach": has_warm_breach,
            "warm_breach_severity": round(warm_breach_severity, 4),
            "has_cold_breach": has_cold_breach,
            "has_error_breach": has_error_breach,
            "has_async_breach": has_async_breach,
            "unit_hotspots": unit_hotspots,
        }

    @staticmethod
    def _classify_d_arch_domains(cand: Any) -> set[str]:
        """Infer architectural domains targeted by a DArchCandidateSpec using structured signals (avoiding prose false positives)."""
        axis = str(getattr(cand, "axis", "") or "").lower()
        vid = str(getattr(cand, "variant_id", "") or "").lower()
        desc = str(getattr(cand, "description", "") or "").lower()
        seeds = [str(s).lower() for s in (getattr(cand, "seed_ids", None) or [])]
        rs = cand.replacement_summary if isinstance(getattr(cand, "replacement_summary", None), dict) else {}
        rs_str = json.dumps(rs, ensure_ascii=False).lower()
        struct_blob = f"{vid} {' '.join(seeds)} {rs_str}"

        domains: set[str] = set()
        # 1. Entry topology (only on compute_interaction_entry axis, verified by structured entry tokens/seeds)
        if axis == "compute_interaction_entry" and (
            any(s.startswith("seed-entry-") for s in seeds)
            or any(k in rs for k in ("from_entry", "to_entry", "entry_kind", "target_entry"))
            or any(tok in vid for tok in ("entry", "http", "apigw", "alb", "jwt", "auth"))
            or any(tok in rs_str for tok in ("apigw_http", "apigw_rest", "alb_front", "http_api", "http api"))
        ):
            domains.add("entry")

        # 2. Data layer (H5 axis, SEED-DATA-*, or explicit DB/index/cache structured tokens)
        if (
            axis == "h5_data_layer"
            or any(s.startswith("seed-data-") for s in seeds)
            or any(k in rs for k in ("to_db", "from_db", "target_db", "database"))
            or any(tok in struct_blob for tok in ("dynamodb", "docdb", "aurora", "rds", "dsql", "gsi", "scanelim", "dax"))
        ):
            domains.add("database")

        # 3. Messaging / async interaction (compute_interaction_entry axis + SEED-INT-* or messaging tokens)
        if axis == "compute_interaction_entry" and (
            any(s.startswith("seed-int-") for s in seeds)
            or any(tok in vid for tok in ("int-", "sqs", "eb", "sns", "nofloor", "async", "queue"))
            or any(tok in rs_str for tok in ("sqs", "eventbridge", "sns", "esm", "polling", "event_bus"))
        ):
            domains.add("messaging")

        # 4. Idempotency / transaction contention
        if any(tok in struct_blob for tok in ("idem", "idempot", "txn", "transact", "conflict", "lock")) or (
            axis == "h5_data_layer" and any(tok in desc for tok in ("idempot", "transact", "contention"))
        ):
            domains.add("idempotency_txn")

        # 5. Compute form (compute_interaction_entry axis + explicit compute flip or SEED-COMP-*, excluding pure entry/messaging)
        if axis == "compute_interaction_entry" and (
            any(k in rs for k in ("to_compute", "from_compute", "target_compute"))
            or any(s.startswith("seed-comp-") for s in seeds)
            or any(tok in vid for tok in ("comp", "fargate", "ecs", "ec2", "lambda-web", "lambda_web"))
            or any(tok in rs_str for tok in ("ecs_fargate", "ecs_express", "lambda_web", "fargate", "ec2"))
        ):
            domains.add("compute")

        # Fallback if a minimal test candidate has only free-text description without structured fields
        if not domains:
            if any(tok in desc for tok in ("http api", "apigw", "alb", "jwt")):
                domains.add("entry")
            elif any(tok in desc for tok in ("fargate", "ecs", "ec2", "lambda")):
                domains.add("compute")
            elif any(tok in desc for tok in ("sqs", "eventbridge", "sns")):
                domains.add("messaging")
        return domains

    @classmethod
    def _rank_d_arch_candidates_with_details(
        cls,
        candidates: list[Any],
        v0_tuned: DiagnosticEvalReport,
        *,
        cost_above_masg: bool,
        max_vars: int,
        cal: CalibrationReport | None = None,
        prefer_orthogonal_axis: bool = True,
    ) -> tuple[list[Any], list[dict[str, Any]], dict[str, Any]]:
        """V6-OPT-2: Rank D-arch candidates using BOTH measured cost attribution and measured performance attribution."""
        attr = cls._extract_v0_measured_attribution(v0_tuned, cal=cal)
        if not candidates or max_vars <= 0:
            return [], [], attr

        by_id = {c.variant_id: c for c in candidates}
        bn_cat = (v0_tuned.bottleneck_category or "").lower()
        cost_shares: dict[str, float] = attr["cost_shares"]
        measured_f_n: float | None = attr["measured_f_n_hourly_usd"]
        f_m_hourly: float | None = attr["f_m_hourly_usd"]
        failing_cats: list[dict[str, Any]] = attr["failing_categories"]
        marginal_cats: list[dict[str, Any]] = attr["marginal_categories"]
        unit_hotspots: dict[str, dict[str, float]] = attr["unit_hotspots"]

        # Regime weights: emphasize whichever axis (cost vs perf) is currently failing; balanced when both fail
        if cost_above_masg and v0_tuned.all_slo_passed:
            cost_w, perf_w = 1.4, 0.5
        elif (not v0_tuned.all_slo_passed) and (not cost_above_masg):
            cost_w, perf_w = 0.5, 1.4
        else:
            cost_w, perf_w = 1.0, 1.0

        def _f_n_delta(cand: Any) -> float:
            if getattr(cand, "expected_f_n_delta_hourly_usd", None) is not None:
                return float(cand.expected_f_n_delta_hourly_usd)
            rs = cand.replacement_summary if isinstance(getattr(cand, "replacement_summary", None), dict) else {}
            if "f_n_delta_hourly_usd" in rs:
                try:
                    return float(rs["f_n_delta_hourly_usd"])
                except (TypeError, ValueError):
                    pass
            return 0.0 if cand.axis == "h5_data_layer" else 0.04

        def _tokens(label: str) -> list[str]:
            return [t for t in label.lower().replace("_", "-").split("-") if len(t) >= 4]

        def _units_match_category(target_units: list[str], cat_id: str) -> bool:
            toks = _tokens(cat_id)
            if not toks or not target_units:
                return False
            return any(any(tok in u.lower() for tok in toks) for u in target_units)

        scored_entries: list[tuple[tuple[float, int, float, int], Any, dict[str, Any]]] = []
        for idx, cand in enumerate(candidates):
            explicit_prio = int(getattr(cand, "priority", 99) or 99)
            f_delta = _f_n_delta(cand)
            domains = cls._classify_d_arch_domains(cand)
            targets = list(getattr(cand, "target_units", None) or [])
            desc_l = (str(getattr(cand, "description", "") or "") + " " + str(getattr(cand, "variant_id", "") or "")).lower()

            cost_score = 0.0
            perf_score = 0.0
            f_n_guard = 0.0
            cost_reasons: list[str] = []
            perf_reasons: list[str] = []

            # --- A. Measured Cost Attribution ---
            if attr["has_cost_breakdown"]:
                if "entry" in domains and cost_shares["entry"] >= 0.25:
                    add = min(6.5, 9.0 * cost_shares["entry"])
                    cost_score += add
                    cost_reasons.append(f"entry_cost_share={cost_shares['entry']:.1%}(+{add:.2f})")
                    if any(k in desc_l for k in ("http", "jwt", "rest")) or f_delta < 0:
                        cost_score += 1.0
                        cost_reasons.append("entry_cost_cut_lever(+1.00)")

                if "database" in domains and cost_shares["database"] >= 0.20:
                    add = min(5.0, 7.0 * cost_shares["database"])
                    cost_score += add
                    cost_reasons.append(f"database_cost_share={cost_shares['database']:.1%}(+{add:.2f})")

                if "messaging" in domains and cost_shares["messaging"] >= 0.15:
                    add = min(4.0, 6.0 * cost_shares["messaging"])
                    cost_score += add
                    cost_reasons.append(f"messaging_cost_share={cost_shares['messaging']:.1%}(+{add:.2f})")

                if "compute" in domains and cost_shares["compute"] >= 0.30 and f_delta <= 0.0:
                    add = min(3.0, 4.0 * cost_shares["compute"])
                    cost_score += add
                    cost_reasons.append(f"compute_cost_share={cost_shares['compute']:.1%}(+{add:.2f})")

            # Real F_n floor elimination check (discount when measured F_n is already 0!)
            if f_delta < 0.0:
                if measured_f_n is not None and measured_f_n > 0.001:
                    frac = min(1.0, abs(f_delta) / max(measured_f_n, 1e-6))
                    add = round(min(4.5, 4.5 * frac), 3)
                    cost_score += add
                    cost_reasons.append(f"cuts_measured_F_n={measured_f_n:.4f}(+{add:.2f})")
                elif measured_f_n is not None and measured_f_n <= 0.001:
                    cost_score += 0.2
                    cost_reasons.append("measured_F_n_already_zero(+0.20)")
                else:
                    cost_score += 1.0
                    cost_reasons.append("expected_F_n_reduction(+1.00)")

            # --- B. Measured Performance Attribution ---
            matched_failing_warm = False
            matched_failing_cold = False
            matched_failing_any = False

            if not v0_tuned.all_slo_passed and bn_cat and _units_match_category(targets, bn_cat):
                sev = 1.0 + min(0.8, float(attr["warm_breach_severity"]) * 2.0)
                add = round(1.5 * sev, 3)
                perf_score += add
                matched_failing_any = True
                perf_reasons.append(f"matches_bottleneck={bn_cat}(+{add:.2f})")

            extra_fail_add = 0.0
            for fc in failing_cats:
                cid = fc["category_id"]
                if _units_match_category(targets, cid):
                    matched_failing_any = True
                    if "warm_latency" in fc["modes"]:
                        matched_failing_warm = True
                    if "cold_start" in fc["modes"]:
                        matched_failing_cold = True
                    if cid.lower() != bn_cat:
                        sev = 1.0 + min(0.6, max(0.0, float(fc["slo_ratio"]) - 1.0))
                        extra_fail_add = min(2.5, extra_fail_add + round(0.9 * sev, 3))
            if extra_fail_add > 0.0:
                perf_score += extra_fail_add
                perf_reasons.append(f"matches_failing_categories(+{extra_fail_add:.2f})")

            # Marginal SLO categories (when all_slo_passed or near 0.90-1.00)
            for mc in marginal_cats:
                if _units_match_category(targets, mc["category_id"]):
                    perf_score += 0.7
                    perf_reasons.append(f"matches_marginal={mc['category_id']}(+0.70)")
                    break

            # Dominant tail cause & failure mode alignment
            if attr["has_warm_breach"]:
                sev_scale = 0.7 + min(0.8, float(attr["warm_breach_severity"]) * 3.0)
                if "database" in domains:
                    is_pure_idem = "idempotency_txn" in domains and not any(
                        tok in desc_l for tok in ("gsi", "scan", "index", "cache", "dax", "query", "read", "aurora")
                    )
                    base_db_warm = 0.5 if is_pure_idem else (1.8 if (matched_failing_warm or matched_failing_any) else 0.8)
                    add = round(base_db_warm * sev_scale, 3)
                    perf_score += add
                    perf_reasons.append(f"warm_tail_db_lever(+{add:.2f})")
                if "entry" in domains and any(k in desc_l for k in ("http", "jwt", "authorizer")):
                    perf_score += 1.2
                    perf_reasons.append("warm_tail_entry_hop_cut(+1.20)")
                if "compute" in domains and matched_failing_warm:
                    add = round(1.6 * sev_scale, 3)
                    perf_score += add
                    perf_reasons.append(f"warm_tail_compute_lever(+{add:.2f})")

            if attr["has_cold_breach"]:
                if "compute" in domains and matched_failing_cold:
                    perf_score += 1.8
                    perf_reasons.append("cold_tail_compute_lever(+1.80)")
                elif "entry" in domains and any(k in desc_l for k in ("jwt", "authorizer", "http")):
                    perf_score += 1.0
                    perf_reasons.append("cold_tail_remove_authorizer_hop(+1.00)")

            if attr["has_error_breach"] and ("idempotency_txn" in domains or "database" in domains):
                perf_score += 2.5
                perf_reasons.append("error_rate_txn_data_lever(+2.50)")

            if attr["has_async_breach"] and ("messaging" in domains or "idempotency_txn" in domains):
                perf_score += 0.9
                perf_reasons.append("async_completion_lever(+0.90)")

            # Per-function Lambda measured hotspot (GB-s share & p99 duration)
            best_hs_add = 0.0
            best_hs_unit = ""
            for u in targets:
                ul = u.lower()
                for fname, hmeta in unit_hotspots.items():
                    if ul in fname or fname in ul:
                        gb_share = float(hmeta.get("gb_s_share", 0.0))
                        p99_d = float(hmeta.get("p99_ms", 0.0))
                        if gb_share >= 0.20 or p99_d >= 80.0:
                            hs_add = min(1.8, round(2.5 * gb_share + (0.4 if p99_d >= 80.0 else 0.0), 3))
                            if hs_add > best_hs_add:
                                best_hs_add = hs_add
                                best_hs_unit = fname
            if best_hs_add > 0.0:
                perf_score += best_hs_add
                perf_reasons.append(f"lambda_hotspot={best_hs_unit}(+{best_hs_add:.2f})")

            # --- C. Zero-PC / Zero-Floor F_n guard ---
            if cost_above_masg:
                if f_delta <= 0.0:
                    f_n_guard = 1.0
                else:
                    redline_hit = f_m_hourly is not None and f_m_hourly > 0 and f_delta > 0.12 * f_m_hourly
                    if redline_hit:
                        f_n_guard = -1.2 if perf_score >= 2.0 else -2.5
                    else:
                        f_n_guard = -0.5 if perf_score >= 2.0 else -1.2
            elif f_delta <= 0.0:
                f_n_guard = 0.4

            # --- D. Bounded B4 static priority prior (tie-breaker & fallback when v0 lacks attribution) ---
            static_prior = max(0.0, 2.5 - 0.5 * (explicit_prio - 1)) if explicit_prio <= 6 else 0.0

            total_score = round(cost_score * cost_w + perf_score * perf_w + f_n_guard + static_prior, 4)
            detail_row = {
                "variant_id": cand.variant_id,
                "b4_priority": explicit_prio,
                "domains": sorted(domains),
                "expected_f_n_delta_hourly_usd": f_delta,
                "total_score": total_score,
                "cost_attr_score": round(cost_score, 4),
                "perf_attr_score": round(perf_score, 4),
                "cost_weight": cost_w,
                "perf_weight": perf_w,
                "f_n_guard_score": round(f_n_guard, 4),
                "static_prior_score": round(static_prior, 4),
                "cost_reasons": cost_reasons,
                "perf_reasons": perf_reasons,
            }
            sort_key = (-total_score, explicit_prio, f_delta, idx)
            scored_entries.append((sort_key, cand, detail_row))

        scored_entries.sort(key=lambda item: item[0])
        picked: list[Any] = []
        picked_ids: set[str] = set()
        orthogonal_promoted_ids: set[str] = set()

        def _add_with_dep(cand: Any) -> bool:
            if len(picked) >= max_vars or cand.variant_id in picked_ids:
                return False
            dep_id = getattr(cand, "depends_on_variant", None)
            if dep_id and dep_id in by_id and dep_id not in picked_ids:
                if len(picked) + 1 <= max_vars:
                    picked.append(by_id[dep_id])
                    picked_ids.add(dep_id)
                if len(picked) >= max_vars:
                    return False
            if cand.variant_id not in picked_ids:
                picked.append(cand)
                picked_ids.add(cand.variant_id)
                return True
            return False

        # V12.1: Pick #1 strictly by highest score, then for slot #2 prefer an orthogonal axis
        # (enabling V10.3 D_ARCH_COMPOSE to compose orthogonal levers like ASV2 + COALESCE instead of
        # spending both Round 1 slots on mutually exclusive same-axis DB variants).
        if scored_entries:
            _add_with_dep(scored_entries[0][1])

        if prefer_orthogonal_axis and len(picked) < max_vars and picked:
            picked_axes = {str(getattr(c, "axis", "") or "").lower() for c in picked}
            for _, cand, row in scored_entries:
                if len(picked) >= max_vars:
                    break
                if cand.variant_id in picked_ids:
                    continue
                cand_axis = str(getattr(cand, "axis", "") or "").lower()
                if cand_axis and cand_axis not in picked_axes and float(row.get("total_score", 0.0)) > 0.0:
                    if _add_with_dep(cand):
                        picked_axes.add(cand_axis)
                        orthogonal_promoted_ids.add(cand.variant_id)

        for _, cand, _ in scored_entries:
            if len(picked) >= max_vars:
                break
            _add_with_dep(cand)

        final_picked = picked[:max_vars]
        final_ids = {c.variant_id for c in final_picked}
        ranking_details = [
            {
                **row,
                "selected": row["variant_id"] in final_ids,
                "orthogonal_promoted": row["variant_id"] in orthogonal_promoted_ids,
            }
            for _, _, row in scored_entries
        ]
        return final_picked, ranking_details, attr

    @classmethod
    def _select_d_arch_candidates(
        cls,
        candidates: list[Any],
        v0_tuned: DiagnosticEvalReport,
        *,
        cost_above_masg: bool,
        max_vars: int,
        cal: CalibrationReport | None = None,
    ) -> list[Any]:
        """Rank and pick up to `max_vars` D-arch candidates using measured cost & perf attribution + B4 prior."""
        picked, _, _ = cls._rank_d_arch_candidates_with_details(
            candidates,
            v0_tuned,
            cost_above_masg=cost_above_masg,
            max_vars=max_vars,
            cal=cal,
        )
        return picked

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

    def _mount_variant_chain(
        self,
        dispatcher: "Dispatcher",
        cand: Any,
        *,
        dep_id: str,
        parallel_isolated: bool,
    ) -> str:
        """Mount C1 -> C2 -> C3 -> E_INIT -> D_LOCAL -> TEARDOWN chain for one D-arch variant."""
        vid = cand.variant_id
        write_json_atomic(dispatcher.ws / "storage" / "variants" / f"{vid}_spec.json", cand.model_dump())
        repo_glob = f"output/repo-{vid}/**" if parallel_isolated else "output/repo/**"
        chain = [
            TaskSpec(
                id=f"C1_{vid}",
                runner="agent",
                role="rsi-developer",
                stage="C1",
                variant=vid,
                deps=(dep_id,),
                scope=(repo_glob, f"storage/stage_reports/C1_{vid}.json"),
                check=(f"check_c1_{vid}" if parallel_isolated else "check_c1_monorepo",),
                on_stale="rerun",
                max_turns=220,
                timeout_min=90,
            ),
            TaskSpec(
                id=f"C2_{vid}",
                runner="agent",
                role="rsi-cdk-engineer",
                stage="C2",
                variant=vid,
                deps=(f"C1_{vid}",),
                scope=(
                    repo_glob,
                    f"storage/variants/{vid}/**",
                    f"storage/stage_reports/C2_{vid}.json",
                ) if parallel_isolated else (
                    repo_glob,
                    "storage/cdk_compliance.json",
                    f"storage/variants/{vid}/**",
                    f"storage/stage_reports/C2_{vid}.json",
                ),
                check=(f"check_c2_{vid}" if parallel_isolated else "check_c2_cdk",),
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
                    f"storage/variants/{vid}/**",
                    "ledger/**",
                    f"storage/stage_reports/C3_{vid}.json",
                ) if parallel_isolated else (
                    "storage/c3_functional_gate.json",
                    f"storage/variants/{vid}/**",
                    "tests/functional/**",
                    "ledger/**",
                    f"storage/stage_reports/C3_{vid}.json",
                ),
                check=(f"check_c3_{vid}" if parallel_isolated else "check_c3_functional",),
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
                scope=(f"eval/variants/{vid}-init.json", "loadtest/rendered/**", f"storage/stage_reports/E_INIT_{vid}.json"),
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
                    repo_glob,
                    f"storage/variants/{vid}/**",
                    f"eval/variants/{vid}-*.json",
                    "loadtest/rendered/**",
                    "ledger/**",
                    f"storage/stage_reports/D_LOCAL_{vid}.json",
                ) if parallel_isolated else (
                    repo_glob,
                    "storage/cdk_compliance.json",
                    "storage/c3_functional_gate.json",
                    f"storage/variants/{vid}/**",
                    f"eval/variants/{vid}-*.json",
                    "loadtest/rendered/**",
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
        return vid

    @staticmethod
    def _are_variants_orthogonal(c1: DArchCandidateSpec, c2: DArchCandidateSpec) -> bool:
        """V10.3: Return True if two atomic D-arch candidates can be cleanly composed without conflict."""
        if c1.variant_id == c2.variant_id:
            return False
        if c2.variant_id in (c1.conflicts_with or []) or c1.variant_id in (c2.conflicts_with or []):
            return False
        if c1.axis != c2.axis:
            return True
        t1 = set(c1.target_units or [])
        t2 = set(c2.target_units or [])
        return bool(t1 and t2 and t1.isdisjoint(t2))

    @staticmethod
    def _variant_positive_gain_vs_v0(
        v0: DiagnosticEvalReport, cand: DiagnosticEvalReport
    ) -> tuple[bool, float, list[str]]:
        """V10.3: Evaluate whether a Round 1 tuned variant delivered measured gain over v0."""
        reasons: list[str] = []
        score = 0.0
        if not cand.c3_passed:
            return False, 0.0, ["c3_failed"]
        if cand.all_slo_passed and not v0.all_slo_passed:
            reasons.append("slo_newly_passed")
            score += 3.0
        cost_gain = (v0.target_unit_outcome_cost_usd - cand.target_unit_outcome_cost_usd) / max(
            v0.target_unit_outcome_cost_usd, 1e-12
        )
        if cost_gain >= 0.01:
            reasons.append(f"unit_cost_cut={cost_gain:.1%}")
            score += cost_gain * 10.0
        if (
            cand.fixed_hourly_cost_usd is not None
            and v0.fixed_hourly_cost_usd is not None
            and cand.fixed_hourly_cost_usd < v0.fixed_hourly_cost_usd - 1e-4
        ):
            fn_cut = v0.fixed_hourly_cost_usd - cand.fixed_hourly_cost_usd
            reasons.append(f"f_n_cut=${fn_cut:.4f}/h")
            score += (fn_cut / max(v0.fixed_hourly_cost_usd, 1e-6)) * 10.0
        p99_gain = (v0.bottleneck_p99_ms - cand.bottleneck_p99_ms) / max(v0.bottleneck_p99_ms, 1e-12)
        if p99_gain >= 0.10 and cost_gain >= -0.01:
            reasons.append(f"p99_cut={p99_gain:.1%}")
            score += p99_gain * 2.0
        return (len(reasons) > 0), round(score, 4), reasons

    def _maybe_mount_d_arch_compose(self, closed_spec: TaskSpec, dispatcher: "Dispatcher") -> str | None:
        """V10.3: After all Round 1 D-arch teardowns finish, compose top-2 orthogonal positive winners once."""
        enabled = bool((self.defaults.get("stage_d_controls") or {}).get("d_arch_enable_compose", True))
        if not enabled:
            return None
        compose_decision_path = dispatcher.ws / "eval" / "d_arch_compose_decision.json"
        if compose_decision_path.is_file():
            return None
        d_arch_dec = _read_json(dispatcher.ws / "eval" / "d_arch_decision.json") or {}
        r1_variants: list[str] = list(d_arch_dec.get("variants_mounted") or [])
        if len(r1_variants) < 2:
            return None

        tasks_map = dispatcher.board.tasks()
        if any(tid.startswith("C1_DA-COMPOSE-") for tid in tasks_map):
            return None
        # Wait until ALL Round 1 TEARDOWN_* tasks have closed (or skipped/closed)
        for vid in r1_variants:
            td_id = f"TEARDOWN_{vid}"
            if td_id not in tasks_map:
                return None
            if td_id != closed_spec.id and dispatcher.board.status(td_id) != "closed":
                return None

        var_dir = dispatcher.ws / "eval" / "variants"
        v0_raw = _read_json(var_dir / "v0-tuned.json")
        if not v0_raw:
            return None
        v0_rep = DiagnosticEvalReport.model_validate(v0_raw)

        winners: list[tuple[float, DArchCandidateSpec, list[str]]] = []
        for vid in r1_variants:
            if (var_dir / f"{vid}-infeasible.json").is_file():
                continue
            cand_raw = _read_json(dispatcher.ws / "storage" / "variants" / f"{vid}_spec.json")
            rep_raw = _read_json(var_dir / f"{vid}-best.json") or _read_json(var_dir / f"{vid}-tuned.json")
            if not (cand_raw and rep_raw):
                continue
            cand_spec = DArchCandidateSpec.model_validate(cand_raw)
            cand_rep = DiagnosticEvalReport.model_validate(rep_raw)
            ok, sc, reasons = self._variant_positive_gain_vs_v0(v0_rep, cand_rep)
            if ok:
                winners.append((sc, cand_spec, reasons))

        winners.sort(key=lambda item: item[0], reverse=True)
        chosen_pair: tuple[DArchCandidateSpec, DArchCandidateSpec, list[str], list[str]] | None = None
        for i in range(len(winners)):
            for j in range(i + 1, len(winners)):
                if self._are_variants_orthogonal(winners[i][1], winners[j][1]):
                    chosen_pair = (winners[i][1], winners[j][1], winners[i][2], winners[j][2])
                    break
            if chosen_pair is not None:
                break

        if chosen_pair is None:
            write_json_atomic(
                compose_decision_path,
                {
                    "triggered": False,
                    "round1_variants": r1_variants,
                    "positive_winners": [w[1].variant_id for w in winners],
                    "reason": "no orthogonal pair of C3-passing positive-gain Round 1 variants",
                },
            )
            return None

        c1, c2, r1, r2 = chosen_pair
        def _short_tag(v: str) -> str:
            t = v.removeprefix("DA-").replace("_", "-")
            return t[:16].rstrip("-")

        compose_vid = f"DA-COMPOSE-{_short_tag(c1.variant_id)}-{_short_tag(c2.variant_id)}"
        merged_summary: dict[str, Any] = {
            "composed_from": [c1.variant_id, c2.variant_id],
            "axes": sorted({c1.axis, c2.axis}),
            "components": {
                c1.variant_id: dict(c1.replacement_summary or {}),
                c2.variant_id: dict(c2.replacement_summary or {}),
            },
        }
        compose_spec = DArchCandidateSpec(
            variant_id=compose_vid,
            axis=c1.axis,
            description=(
                f"V10.3 Round 2 正交叠加变体：组合 Round 1 两个实测正收益且互不冲突的原子变体 "
                f"`{c1.variant_id}`（{', '.join(r1)}）与 `{c2.variant_id}`（{', '.join(r2)}），验证协同叠加效应。"
            ),
            target_units=sorted(set(c1.target_units or []) | set(c2.target_units or [])),
            replacement_summary=merged_summary,
            source_reason="d_arch_compose",
            seed_ids=list(dict.fromkeys((c1.seed_ids or []) + (c2.seed_ids or []))),
            priority=1,
            expected_f_n_delta_hourly_usd=round(
                float(c1.expected_f_n_delta_hourly_usd or 0.0) + float(c2.expected_f_n_delta_hourly_usd or 0.0),
                4,
            ),
            conflicts_with=sorted(set(c1.conflicts_with or []) | set(c2.conflicts_with or [])),
        )
        parallel_isolated = bool((self.defaults.get("stage_d_controls") or {}).get("parallel_d_arch_isolated_repo", True))
        self._mount_variant_chain(dispatcher, compose_spec, dep_id=closed_spec.id, parallel_isolated=parallel_isolated)
        write_json_atomic(
            compose_decision_path,
            {
                "triggered": True,
                "composed_variant_id": compose_vid,
                "composed_from": [c1.variant_id, c2.variant_id],
                "winner_reasons": {c1.variant_id: r1, c2.variant_id: r2},
                "round1_variants": r1_variants,
            },
        )
        dispatcher.events.append("d_arch_composed", variant=compose_vid, composed_from=[c1.variant_id, c2.variant_id])
        return compose_vid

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

        # V13: If Stage B emitted a factorized 5-axis design_space.json, recompose regime-specific
        # full vectors (DA-DSE-BURST / DA-DSE-STEADY) from measured v0 telemetry and run exact Stage B
        # hard gates on every composed plan before mounting.
        dse_raw = _read_json(dispatcher.ws / "storage" / "design_space.json")
        dse_audit: dict[str, Any] | None = None
        dse_primary_candidates: list[Any] = []
        if isinstance(dse_raw, dict) and dse_raw.get("options"):
            from rsi_mono2esls.engine.dse import recompose_optimal_vectors
            from rsi_mono2esls.engine.seeds import SeedRegistry
            from rsi_mono2esls.schemas import (
                BaselineSpec,
                DecompositionPlan,
                DesignSpaceTable,
                MonolithProfile,
                WorkloadProfile,
            )

            mono_raw = _read_json(dispatcher.ws / "storage" / "monolith_profile.json")
            wl_raw = _read_json(dispatcher.ws / "storage" / "workload_profile.json")
            base_raw = _read_json(dispatcher.ws / "storage" / "baseline_spec.json")
            dec_raw = _read_json(dispatcher.ws / "storage" / "b1_units.json")
            if mono_raw and wl_raw and base_raw and dec_raw:
                dse_res = recompose_optimal_vectors(
                    DesignSpaceTable.model_validate(dse_raw),
                    v0_tuned,
                    plan,
                    MonolithProfile.model_validate(mono_raw),
                    WorkloadProfile.model_validate(wl_raw),
                    BaselineSpec.model_validate(base_raw),
                    cal,
                    DecompositionPlan.model_validate(dec_raw),
                    SeedRegistry.load(),
                    target_scenario=self.target_scenario or plan.selected_scenario,
                )
                dse_audit = dse_res.to_dict()
                write_json_atomic(dispatcher.ws / "eval" / "dse_recompose_decision.json", dse_audit)
                if dse_res.composed_candidates:
                    dse_primary_candidates = list(dse_res.composed_candidates)
                    plan.d_arch_candidates = list(dse_primary_candidates) + list(plan.d_arch_candidates)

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

        # V13.2: Close dual-track redundancy — when DSE produced valid full-axis vectors,
        # use them directly instead of re-ranking against flat legacy single-axis candidates.
        if dse_primary_candidates:
            dse_ids = {c.variant_id for c in dse_primary_candidates}
            chosen = [c for c in reconciled_cands if c.variant_id in dse_ids][:max_vars]
            ranking_details = [
                {
                    "variant_id": c.variant_id,
                    "source": "v13_2_dse_primary",
                    "expected_f_n_delta_hourly_usd": c.expected_f_n_delta_hourly_usd,
                }
                for c in chosen
            ]
            attr_summary = {"dse_primary_used": True, "dse_variants_selected": [c.variant_id for c in chosen]}
        else:
            prefer_orth = bool((self.defaults.get("stage_d_controls") or {}).get("d_arch_enable_compose", True))
            chosen, ranking_details, attr_summary = self._rank_d_arch_candidates_with_details(
                reconciled_cands,
                v0_tuned,
                cost_above_masg=cond_cost,
                max_vars=max_vars,
                cal=cal,
                prefer_orthogonal_axis=prefer_orth,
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
        parallel_isolated = bool((self.defaults.get("stage_d_controls") or {}).get("parallel_d_arch_isolated_repo", True))
        prev_dep = spec.id
        chosen_ids = {c.variant_id for c in chosen}

        for cand in chosen:
            vid = cand.variant_id
            if f"C1_{vid}" in existing:
                mounted.append(vid)
                if not parallel_isolated:
                    prev_dep = f"TEARDOWN_{vid}"
                continue

            # V10-OPT-3: Independent variants run in parallel inside isolated output/repo-<vid>/
            if parallel_isolated:
                dep_id = (
                    f"TEARDOWN_{cand.depends_on_variant}"
                    if cand.depends_on_variant and cand.depends_on_variant in chosen_ids
                    else spec.id
                )
            else:
                dep_id = prev_dep

            self._mount_variant_chain(dispatcher, cand, dep_id=dep_id, parallel_isolated=parallel_isolated)
            if not parallel_isolated:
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
                "measured_attribution": attr_summary,
                "ranking_details": ranking_details,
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

        plan_raw_for_scen = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
        eff_target_scenario = self.target_scenario or plan_raw_for_scen.get("selected_scenario")
        cal_obj = CalibrationReport.model_validate(cal_raw) if cal_raw else None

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
            target_scenario=eff_target_scenario,
            calibration=cal_obj,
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
        # 0. V11: Deterministic post-A4 baseline stack teardown safeguard on live AWS runs (zero leaked EC2/RDS cost)
        if spec.id == "A4" and dispatcher.launcher.__class__.__name__ == "OhLauncher":
            try:
                destroyed, _failed = self._destroy_aws_stacks_matching(
                    run_tag=dispatcher.ws.name, variant_suffix="baseline", max_wait_s=900
                )
                if destroyed:
                    dispatcher.log(f"A4_CLEANUP: deterministically destroyed baseline stack(s): {destroyed}")
            except Exception as exc:
                dispatcher.log(f"A4_CLEANUP warning: {type(exc).__name__}: {exc}")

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
                        max_turns=180,
                        timeout_min=90,
                    )
                    dispatcher.board.add_task(shared_spec.to_json(), shared_spec.deps)
                    # V10-OPT-1: Coalesce C1 parallel unit tasks by service_group when assigned
                    grouped: dict[str, list[str]] = {}
                    for uid in sorted(extracted_uids):
                        opt = selected_units.get(uid) or {}
                        grp = str(opt.get("service_group") or "").strip() if isinstance(opt, dict) else ""
                        gkey = grp or uid
                        grouped.setdefault(gkey, []).append(uid)
                    unit_task_ids: list[str] = []
                    for gkey in sorted(grouped):
                        uids = grouped[gkey]
                        safe_key = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in gkey)
                        tid = f"C1_v0_u_{safe_key}"
                        scope_items: list[str] = []
                        for uid in uids:
                            safe_uid = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in uid)
                            scope_items.append(f"output/repo/services/{uid}/**")
                            scope_items.append(f"output/repo/tests/test_{safe_uid}*")
                        if gkey != uids[0] or len(uids) > 1:
                            scope_items.append(f"output/repo/services/{gkey}/**")
                            scope_items.append(f"output/repo/tests/test_{safe_key}*")
                        scope_items.append(f"storage/stage_reports/{tid}.json")
                        u_spec = TaskSpec(
                            id=tid,
                            runner="agent",
                            role="rsi-developer",
                            stage="C1_UNIT",
                            variant="v0",
                            deps=("C1_v0_shared",),
                            scope=tuple(dict.fromkeys(scope_items)),
                            check=(),
                            max_turns=220,
                            timeout_min=90,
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
                # V10-OPT-2: Structural Early Branching — skip wasteful D_LOCAL_v0 when F_n >= F_m
                early_enabled = bool((self.defaults.get("stage_d_controls") or {}).get("early_d_arch_on_structural_floor", True))
                if variant == "v0" and early_enabled and "D_LOCAL_v0" in dispatcher.board.tasks():
                    cal_raw = _read_json(dispatcher.ws / "storage" / "calibration_report.json") or {}
                    init_raw = _read_json(init_file) or {}
                    plan_raw = _read_json(dispatcher.ws / "storage" / "migration_plan.json") or {}
                    f_m = float(cal_raw.get("monolith_hourly_fixed_cost_usd") or 0.0)
                    f_n_init = float(init_raw.get("fixed_hourly_cost_usd") or init_raw.get("fixed_cost_hourly_usd") or 0.0)
                    f_n_prev = float(((plan_raw.get("cost_preview") or {}).get("f_n_hourly_usd")) or 0.0)
                    has_d_arch = bool(plan_raw.get("d_arch_candidates"))
                    if has_d_arch and f_m > 0 and max(f_n_init, f_n_prev) >= f_m:
                        if dispatcher.board.status("D_LOCAL_v0") == "open":
                            if isinstance(init_raw, dict):
                                tuned_obj = dict(init_raw)
                                tuned_obj["stage_tag"] = "tuned"
                                write_json_atomic(tuned_file, tuned_obj)
                            write_json_atomic(
                                dispatcher.ws / "storage" / "stage_reports" / "D_LOCAL_v0.json",
                                {
                                    "task_id": "D_LOCAL_v0",
                                    "stage": "D_LOCAL",
                                    "variant": "v0",
                                    "status": "skipped_early_branch",
                                    "reason": f"V10-OPT-2 structural fixed floor F_n ({max(f_n_init, f_n_prev):.4f}/h) >= F_m ({f_m:.4f}/h); D_LOCAL cannot remove structural DB/Fargate/NAT floors -> jumping straight to D_ARCH_DECIDE",
                                },
                            )
                            write_json_atomic(
                                self._d_local_state_path(dispatcher.coord, variant),
                                {"variant": variant, "round": 0, "no_gain_streak": 0, "best_snapshot": snap, "converged": True, "skipped_early_branch": True},
                            )
                            from rsi_mono2esls.coord.policy import DISPATCHER_ACTOR

                            dispatcher.board.claim("D_LOCAL_v0", DISPATCHER_ACTOR)
                            dispatcher.board.set_status("D_LOCAL_v0", "checking")
                            dispatcher.board.report_gate("D_LOCAL_v0", True)
                            dispatcher.board.close("D_LOCAL_v0", comment="V10-OPT-2 structural early branch to D_ARCH_DECIDE")
                            dispatcher.events.append(
                                "structural_early_branch",
                                variant="v0",
                                f_n_hourly_usd=round(max(f_n_init, f_n_prev), 4),
                                f_m_hourly_usd=round(f_m, 4),
                                skipped_task="D_LOCAL_v0",
                            )

        # 3. V10.3: Legacy Round 2 A+B compose (fallback ONLY when V13 DSE did not already emit full vectors)
        if spec.stage == "TEARDOWN" and not (spec.variant or "").startswith(("DA-COMPOSE-", "DA-DSE-")):
            existing_dse = any(tid.startswith("C1_DA-DSE-") for tid in dispatcher.board.tasks())
            if not existing_dse:
                self._maybe_mount_d_arch_compose(spec, dispatcher)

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
                rollback_prefix = (
                    f"output/repo-{variant}/"
                    if variant != "v0" and bool((self.defaults.get("stage_d_controls") or {}).get("parallel_d_arch_isolated_repo", True))
                    else "output/"
                )
                dispatcher.shadow.restore_all(state["best_snapshot"], prefixes=(rollback_prefix,))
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
            rollback_prefix = (
                f"output/repo-{variant}/"
                if variant != "v0" and bool((self.defaults.get("stage_d_controls") or {}).get("parallel_d_arch_isolated_repo", True))
                else "output/"
            )
            dispatcher.shadow.restore_all(state["best_snapshot"], prefixes=(rollback_prefix,))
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

        # 3. V6-OPT-3: C3 rollback to C1 -> C2 -> C3 ONLY when check_c3_functional itself failed
        #    (write_scope / finished_in_time / missing submit_task retry C3 in place without wasting upstream C1/C2!)
        if spec.stage == "C3":
            if any(not r.ok and r.name == "check_c3_functional" for r in results):
                return self._handle_c3_failure(spec, results, dispatcher)
            return False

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
        if spec.stage in ("C1", "C2", "C3") and sub.get("architectural_blocker"):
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
        raw_l = raw.lower().replace("\\", "/")
        # V11: Map Stage A file/module paths reported by A3/A4 (e.g. 'seed_data/snapshot_ctl.py', 'loadtest/prepare_point.py')
        if not target and spec.stage in ("A3", "A4"):
            if any(tok in raw_l for tok in ("seed_data", "loadtest", "tests/functional", "workload_profile", "a2")):
                target = all_ids.get("A2")
            elif spec.stage == "A4" and any(tok in raw_l for tok in ("baseline_infra", "baseline_spec", "a3")):
                target = all_ids.get("A3")
        # V10.1c: Map file/module paths reported by C3 (e.g. 'services/core-api/http_model.py') back to C1_<v>/C2_<v>
        if not target and spec.stage == "C3":
            variant = spec.variant or "v0"
            if any(tok in raw_l for tok in ("services/", "shared/", "output/repo", ".py", ".js", ".ts", ".cjs")):
                target = all_ids.get(f"C1_{variant}".upper())
            elif any(tok in raw_l for tok in ("infra/", "cdk", "dockerfile")):
                target = all_ids.get(f"C2_{variant}".upper())
        if not target or target == spec.id or spec.id not in dispatcher.board.downstream_of(target):
            return False
        if not dispatcher.rework_budget_ok(target):
            return False
        text = f"{spec.id} 报告受阻，定位上游任务 {target}：\n{sub.get('reason', '')}\n证据：\n{sub.get('evidence', '')}"
        # V11: When A4 reroutes to A2 for a test/seed/loadtest script fix and A3's baseline_spec already exists,
        # keep A3's live deployed AWS stack via 'recheck' instead of tearing down & re-running A3 for 2 hours!
        ds_override = (
            {"A3": "recheck"}
            if (spec.id == "A4" and target == "A2" and (dispatcher.ws / "storage" / "baseline_spec.json").is_file())
            else None
        )
        dispatcher.request_rework(target, text, reason="blocked", by=spec.id, downstream_mode_override=ds_override)
        dispatcher.wait_for_upstream(spec.id, "blocked")
        return True
