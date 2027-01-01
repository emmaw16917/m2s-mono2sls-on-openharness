"""Deterministic done checks for Stages A-E and the ToolGuard protecting rsi-mono2esls."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import ValidationError

from rsi_mono2esls.config_loader import AGENTS_DIR, PACKAGE_ROOT, WORKSPACE_ROOT
from rsi_mono2esls.engine.b4_validator import validate_b4_global_consistency
from rsi_mono2esls.engine.hard_gate import evaluate_entry_topology, evaluate_unit_candidate, verify_seed_citations
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    DecompositionPlan,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    UnitRecommendations,
    WorkloadProfile,
)

RELAY_LIMIT = 6000


@dataclass
class CheckResult:
    name: str
    ok: bool
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    relay: str = ""

    def to_event(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "summary": self.summary}


def _clip(text: str, limit: int = RELAY_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n…（截断，原文 {len(text)} 字符）"


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _validate_model(path: Path, model_cls: Any, check_name: str) -> tuple[Any | None, CheckResult]:
    raw = _read_json(path)
    if raw is None:
        return None, CheckResult(
            check_name,
            False,
            f"{path.name} missing or invalid JSON",
            relay=f"缺少文件或不是合法 JSON：{path}",
        )
    try:
        obj = model_cls.model_validate(raw)
        return obj, CheckResult(check_name, True, f"{path.name} schema valid")
    except ValidationError as exc:
        return None, CheckResult(
            check_name,
            False,
            f"{path.name} schema error",
            relay=f"{path.name} 字段校验未通过：\n{_clip(str(exc))}",
        )


# --------------------------------------------------------------------------- Stage A checks

def check_a1_profile(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "monolith_profile.json", MonolithProfile, "check_a1_profile")
    if not res.ok:
        return res
    if not obj.endpoints:
        return CheckResult("check_a1_profile", False, "endpoints empty", relay="monolith_profile.json 的 endpoints 不能为空。")
    return CheckResult("check_a1_profile", True, f"monolith_profile ok ({len(obj.endpoints)} endpoints)")


def _effective_async_eval_mode(ws: Path) -> str:
    """V10.2: Read externally locked async_eval_mode from coord/run_config.json or suite_manifest.json."""
    for rel in ("coord/run_config.json", "suite_manifest.json"):
        raw = _read_json(ws / rel)
        if isinstance(raw, dict):
            mode = str(raw.get("async_eval_mode") or "").strip().lower()
            if mode in ("full_async", "sync_only"):
                return mode
    return "full_async"


def check_a2_workload(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "workload_profile.json", WorkloadProfile, "check_a2_workload")
    if not res.ok:
        return res
    if not obj.frozen:
        return CheckResult("check_a2_workload", False, "workload mix not frozen", relay="A2 完成后必须将 workload_profile.frozen 设为 true。")
    # V10.2: Under full_async, any workload with is_async categories must include at least one internal deterministic canary
    async_mode = _effective_async_eval_mode(ws)
    has_async_cats = any(c.is_async for c in obj.categories)
    if async_mode == "full_async" and has_async_cats:
        internal_canaries = [c for c in obj.async_canary_specs if not c.requires_external_network]
        if not internal_canaries:
            return CheckResult(
                "check_a2_workload",
                False,
                "[V10.2-ASYNC] full_async requires >=1 internal deterministic canary (requires_external_network=False)",
                relay=(
                    "当前运行处于 full_async 契约（仅用户可通过 CLI --sync-only 降级），存在 is_async=True 类别，"
                    "但缺少不依赖外网的内部异步 Canary（requires_external_network=false）。"
                    "请瞄准确定性的内部异步副作用（入队 -> worker -> DB/状态更新）设计探针；若确无内部异步路径，请调 report_blocked 升级人工裁决。"
                ),
            )
        dummy_net = [
            c.canary_id
            for c in internal_canaries
            if ".invalid" in c.model_dump_json().lower()
        ]
        if dummy_net and len(dummy_net) == len(internal_canaries):
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V10.2-ASYNC] all internal canaries reference .invalid placeholder domain: {dummy_net}",
                relay=(
                    f"以下标注为无外网的异步 Canary 引用了占位不可达域名 `.invalid`：{dummy_net}。"
                    "请改为不依赖外网抓取的内部确定性异步副作用探针（或调 report_blocked 由人工决定是否改用 --sync-only）。"
                ),
            )
    # V10.5-CANARY: Reject empty string literals in trigger_body for payload/credential fields
    empty_body_fields: list[str] = []
    for c in obj.async_canary_specs:
        if isinstance(c.trigger_body, dict):
            for bk, bv in c.trigger_body.items():
                if isinstance(bv, str) and bv == "":
                    empty_body_fields.append(f"{c.canary_id}.{bk}")
    if empty_body_fields:
        return CheckResult(
            "check_a2_workload",
            False,
            f"[V10.5-CANARY] empty string literal in async_canary trigger_body: {empty_body_fields}",
            relay=(
                f"以下异步 Canary 的 trigger_body 含空字符串字面量（不会自动替换 trigger_pool 同名字段，运行时会被后端 400/500 拒绝）："
                f"{empty_body_fields}。请改写为占位符格式（如 \"{{password}}\"、\"{{target}}\"），"
                "并在点前渲染脚本的 trigger_pool 中填入对应键值。"
            ),
        )
    # V11-A2-CANARY: Enforce per-async-category/flow canary coverage and shared bounded-view <=0.5 rps
    if async_mode == "full_async" and has_async_cats and obj.async_canary_specs:
        covered_async = {c.category_id for c in obj.async_canary_specs}
        flow_covered_cats: set[str] = set()
        for fl in obj.business_flows:
            if any(cid in covered_async for cid in fl.request_categories):
                flow_covered_cats.update(fl.request_categories)
        uncovered_async = [
            c.category_id
            for c in obj.categories
            if c.is_async
            and c.category_id not in covered_async
            and (c.async_kind is not None or c.category_id not in flow_covered_cats)
        ]
        if uncovered_async:
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-CANARY-COV] is_async=True categories missing async_canary_specs: {uncovered_async}",
                relay=(
                    f"以下标注为 is_async=True 的业务类别缺少对应的 async_canary_specs 探针：{uncovered_async}。"
                    "请为每个异步类别补充单跳 C4 合规 Canary，或将并非异步/无需异步解耦的纯同步 CRUD 类别改为 is_async=false。"
                ),
            )
        shared_views: dict[str, float] = {}
        for sp in obj.async_canary_specs:
            if "{id}" not in sp.poll_path_template and "{order_id}" not in sp.poll_path_template:
                shared_views[sp.poll_path_template] = shared_views.get(sp.poll_path_template, 0.0) + float(sp.canary_rps)
        over_bounded = {
            tgt: round(rate, 3)
            for tgt, rate in shared_views.items()
            if rate > 0.5001 and sum(1 for sp in obj.async_canary_specs if sp.poll_path_template == tgt) >= 2
        }
        if over_bounded:
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-BOUNDED-VIEW] multiple canaries polling shared non-point-lookup view > 0.5 rps: {over_bounded}",
                relay=(
                    f"多条 Canary 共享同一非按 ID 点查轮询路径且合计速率 > 0.5 rps：{over_bounded}（极易像 bookstore Top-20 互挤导致假超时）。"
                    "请改用按提取 `{id}` 点查，或将共享列表视图下的合计 canary_rps 降至 <= 0.5。"
                ),
            )

    # V11-A2-STATIC: Pre-flight static & CLI contract verification on tests/functional, seed_data, and loadtest
    func_dir = ws / "tests" / "functional"
    if func_dir.is_dir() and any(func_dir.iterdir()):
        valid_runners = ("run_tests.py", "run_functional.py", "run.cjs")
        if not any((func_dir / rn).is_file() for rn in valid_runners):
            found_py = sorted(p.name for p in func_dir.glob("*.py"))
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-RUNNER] tests/functional/ missing standard entrypoint (run_tests.py); found {found_py[:6]}",
                relay=(
                    f"tests/functional/ 缺少统一评测器要求的标准入口文件 `run_tests.py`（当前仅发现 {found_py[:8]}，如 `run_all.py` 会导致 evaluate_baseline.py 失败）。"
                    "请将主入口命名为 `tests/functional/run_tests.py` 并支持 `--base-url --json-out --coverage-out`。"
                ),
            )
        runner_py = func_dir / "run_tests.py"
        if runner_py.is_file():
            r_txt = runner_py.read_text(encoding="utf-8", errors="replace")
            if re.search(r"os\.path\.join\(\s*(?:HERE|DIR|ROOT|os\.path\.dirname)\b[^)]*['\"]report\.json['\"]", r_txt) or (
                "Path(__file__)" in r_txt and '"report.json"' in r_txt and "tempfile" not in r_txt and "eval/tmp" not in r_txt
            ):
                return CheckResult(
                    "check_a2_workload",
                    False,
                    "[V11-A2-OUTPATH] tests/functional/run_tests.py defaults report.json inside tests/functional/",
                    relay=(
                        "tests/functional/run_tests.py 的默认输出路径指向了套件目录内部（下游 A4/C3 直接调用会触发 write_scope 越界回滚！）。"
                        "请将 `--json-out` / `--coverage-out` 默认值改为 `tempfile.gettempdir()`，并用 `os.path.abspath` 按 cwd 解析相对路径。"
                    ),
                )

    seed_dir = ws / "seed_data"
    if seed_dir.is_dir():
        raw_bwi_files: list[str] = []
        raw_float_files: list[str] = []
        for py_f in sorted(seed_dir.glob("*.py")):
            stxt = py_f.read_text(encoding="utf-8", errors="replace")
            if ".batch_write_item(" in stxt and "TypeSerializer" not in stxt and "batch_writer" not in stxt and '{"S":' not in stxt and "{'S':" not in stxt:
                raw_bwi_files.append(py_f.name)
            if (
                ("batch_writer" in stxt or ".put_item(" in stxt)
                and ("json.load(" in stxt or "json.loads(" in stxt)
                and "Decimal" not in stxt
                and "parse_float" not in stxt
            ):
                raw_float_files.append(py_f.name)
        if raw_bwi_files:
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-DDB-WIRE] raw client batch_write_item without TypeSerializer in seed_data: {raw_bwi_files}",
                relay=(
                    f"seed_data/{raw_bwi_files} 直接调用了低级 `boto3.client('dynamodb').batch_write_item(...)` 但未使用 `TypeSerializer`（线上必报 ParamValidationError）。"
                    "请改用 `boto3.resource('dynamodb').Table(...).batch_writer()` 或显式用 `TypeSerializer()` 序列化。"
                ),
            )
        if raw_float_files:
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-DDB-FLOAT] DynamoDB seed script loads JSON without Decimal conversion: {raw_float_files}",
                relay=(
                    f"seed_data/{raw_float_files} 使用 `json.load(s)` 读取数据并写入 DynamoDB (`batch_writer`/`put_item`)，"
                    "但未做 `parse_float=Decimal` 转换（线上遇价格/浮点字段必报 `Float types are not supported. Use Decimal types instead`！）。"
                    "请引入 `from decimal import Decimal` 并在 `json.load(..., parse_float=Decimal)` 或写入前递归转换 float。"
                ),
            )

    prep_py = ws / "loadtest" / "prepare_point.py"
    if prep_py.is_file():
        ptxt = prep_py.read_text(encoding="utf-8", errors="replace")
        req_flags = ("--base-url", "--label", "--target-rps", "--out-dir", "--skip-reset")
        miss_flags = [fl for fl in req_flags if fl not in ptxt]
        if "--duration" not in ptxt:
            miss_flags.append("--duration")
        if miss_flags:
            return CheckResult(
                "check_a2_workload",
                False,
                f"[V11-A2-PREPARE-CLI] loadtest/prepare_point.py missing required CLI flags: {miss_flags}",
                relay=f"loadtest/prepare_point.py 缺少统一评测契约必需参数：{miss_flags}（要求支持 --base-url --label --target-rps --duration --pool-size --out-dir --skip-reset）。",
            )
        # V11.3-A2-ITEMCOUNT: DynamoDB Table.item_count is refreshed only every ~6 hours -> causes stale seed skips or repeated full re-seeds
        if re.search(r"\.item_count\b", ptxt):
            return CheckResult(
                "check_a2_workload",
                False,
                "[V11.3-A2-ITEMCOUNT] loadtest/prepare_point.py uses DynamoDB table.item_count (6h stale cache)",
                relay=(
                    "loadtest/prepare_point.py 使用了 DynamoDB `table.item_count`（AWS 每 6 小时才刷新一次，实时读永远滞后/为 0，"
                    "会导致每个负载点反复重写全表或误判空表）。请改用 `GET` 健康/目录端点或 `scan(Limit=1, Select='COUNT')`。"
                ),
            )

    # V11.3-A2-CANARY-FP: Reject permanent false-positive canaries that use expect_json_contains_id without extract_id_path
    # and with static/repeated item IDs on shared Top-K/bounded views (e.g. bookstore book-001 always in Top-20 after warmup).
    fp_canaries: list[str] = []
    for sp in obj.async_canary_specs:
        if sp.expect_json_contains_id and not (sp.extract_id_path or "").strip():
            pool = list(sp.trigger_pool or [])
            if not pool:
                fp_canaries.append(f"{sp.canary_id}(expect_json_contains_id without extract_id_path or unique trigger_pool)")
            elif len(pool) >= 2:
                # Check if consecutive pool items target the exact same book_id / item_id / id
                id_keys = ("book_id", "bookId", "item_id", "itemId", "product_id", "productId", "extracted_id", "id")
                extracted_vals = [
                    next((str(p[k]) for k in id_keys if isinstance(p, dict) and p.get(k) is not None), None)
                    for p in pool[:6]
                ]
                non_null = [v for v in extracted_vals if v is not None]
                if len(non_null) >= 2 and len(set(non_null)) == 1:
                    fp_canaries.append(f"{sp.canary_id}(repeated static id={non_null[0]!r} on expect_json_contains_id)")
    if fp_canaries:
        return CheckResult(
            "check_a2_workload",
            False,
            f"[V11.3-A2-CANARY-FP] permanent false-positive canary contract: {fp_canaries[:4]}",
            relay=(
                f"以下异步探针存在永久假阳性风险：{fp_canaries}。"
                "共享榜单/Top-K 视图（如 bestsellers）若使用 `expect_json_contains_id` 且反复测同一热集 ID，热身一次后永远 20ms 秒过、零区分度！"
                "请改用独立冷门对象的 `expect_numeric_delta: true`（测计数严格递增）或 `extract_id_path` 按新建唯一 ID 点查。"
            ),
        )

    # V11.3-A2-AUTH-ADAPTER: Ensure auth_adapter.py (if provided) is actually wired into functional tests, not dead code
    func_dir = ws / "tests" / "functional"
    if func_dir.is_dir() and (func_dir / "auth_adapter.py").is_file():
        other_py = [p for p in func_dir.rglob("*.py") if p.name != "auth_adapter.py" and "__pycache__" not in p.parts]
        if other_py and not any(
            "auth_adapter" in p.read_text(encoding="utf-8", errors="replace")
            or "AuthAdapter" in p.read_text(encoding="utf-8", errors="replace")
            for p in other_py
        ):
            return CheckResult(
                "check_a2_workload",
                False,
                "[V11.3-A2-AUTH-ADAPTER] tests/functional/auth_adapter.py is unused by any test file",
                relay=(
                    "tests/functional/auth_adapter.py 已创建但未被任何功能测试文件引用（所有用例仍硬编码登录端点，导致 Cognito/API-Key 异构 baseline 无法运行）。"
                    "请在 run_tests.py 与各用例模块中通过 `AuthAdapter.acquire()` 获取凭据。"
                ),
            )

    # Syntax check all generated A2 python scripts in-process via compile() (<50ms)
    syntax_errs: list[str] = []
    for sub_d in ("tests/functional", "seed_data", "loadtest"):
        sd = ws / sub_d
        if not sd.is_dir():
            continue
        for py_f in sorted(sd.rglob("*.py")):
            if "rendered" in py_f.parts or "__pycache__" in py_f.parts:
                continue
            try:
                compile(py_f.read_text(encoding="utf-8"), str(py_f.relative_to(ws)), "exec")
            except SyntaxError as exc:
                syntax_errs.append(f"{py_f.relative_to(ws)}:{exc.lineno}: {exc.msg}")
    if syntax_errs:
        return CheckResult(
            "check_a2_workload",
            False,
            f"[V11-A2-SYNTAX] Python syntax error in A2 deliverables: {syntax_errs[:3]}",
            relay="A2 脚本存在 Python 语法错误：\n" + "\n".join(syntax_errs[:8]),
        )

    # V8-OPT-5: Sanity-check business_flows[].outcomes_per_request_mix against category weights
    cat_weights = {c.category_id: c.weight for c in obj.categories}
    skewed_flows: list[str] = []
    for fl in obj.business_flows:
        if fl.request_categories:
            w_sum = sum(cat_weights.get(cid, 0.0) for cid in fl.request_categories)
            if w_sum > 0 and fl.outcomes_per_request_mix > w_sum * 1.5 and fl.outcomes_per_request_mix <= 1.0:
                skewed_flows.append(f"{fl.flow_id}(mix={fl.outcomes_per_request_mix}, w_sum={w_sum:.3f})")
    note = f" [warn outcomes_mix: {', '.join(skewed_flows)}]" if skewed_flows else ""
    return CheckResult("check_a2_workload", True, f"workload_profile ok ({len(obj.categories)} categories){note}")


def check_a3_baseline(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "baseline_spec.json", BaselineSpec, "check_a3_baseline")
    if not res.ok:
        return res
    if obj.instance_type.split(".")[0] in ("t2", "t3", "t3a", "t4g"):
        return CheckResult(
            "check_a3_baseline",
            False,
            f"forbidden burstable family {obj.instance_type}",
            relay=f"Q1.1 明确禁止使用 t 系列突发实例（当前为 {obj.instance_type}），请换 m7g/c7g/m6i/c6i。",
        )
    if abs(obj.asg_target_utilization_pct - 70.0) > 1e-3:
        return CheckResult(
            "check_a3_baseline",
            False,
            f"asg_target_utilization_pct={obj.asg_target_utilization_pct} != 70%",
            relay="Q1.5 要求 M-asg Target Tracking 目标利用率固定为 70.0%。",
        )
    # V10.1-STAGE-A: Forbid on-disk DBs (e.g. sqlite-on-host) when M-asg can scale out (asgMax > 1)
    asg_max = 4
    cdk_json_path = ws / "baseline_infra" / "cdk.json"
    if cdk_json_path.is_file():
        try:
            cdk_ctx = json.loads(cdk_json_path.read_text(encoding="utf-8")).get("context") or {}
            asg_max = int(cdk_ctx.get("asgMax", asg_max))
        except Exception:
            pass
    db_eng = (obj.db_engine or "").strip().lower()
    db_cls = (obj.db_instance_class or "").strip().lower()
    ext_unsupported = bool((obj.app_concurrency_config or {}).get("external_db_unsupported"))
    on_disk_db = db_eng in ("sqlite", "sqlite-on-host", "local-disk", "embedded") or (
        db_cls in ("", "none") and db_eng not in ("dynamodb", "none")
    )
    if on_disk_db and (asg_max > 1 or not ext_unsupported):
        return CheckResult(
            "check_a3_baseline",
            False,
            f"[V10.1-STAGE-A] on-disk DB forbidden for scalable M-asg (db_engine={obj.db_engine}, db_instance_class={obj.db_instance_class}, asgMax={asg_max})",
            relay=(
                f"M-asg 允许水平扩容（asgMax={asg_max}），严禁使用本机盘数据库（db_engine={obj.db_engine}, "
                f"db_instance_class={obj.db_instance_class}），否则扩出多机时会数据分裂。"
                "请外置到单 AZ 托管数据库（如 --postgres-mode rds，对称起手 db.m6g.large）。"
                "仅当应用源码完全不支持外置库时，才允许设 asgMax=1 并在 app_concurrency_config 中标注 external_db_unsupported=true。"
            ),
        )
    # V10.2: Forbid silently disabling background workers under full_async when workload has async categories
    async_mode = _effective_async_eval_mode(ws)
    wp_raw = _read_json(ws / "storage" / "workload_profile.json")
    has_async_cats = bool(
        isinstance(wp_raw, dict) and any(isinstance(c, dict) and c.get("is_async") for c in (wp_raw.get("categories") or []))
    )
    if async_mode == "full_async" and has_async_cats:
        raw_base_text = json.dumps(_read_json(ws / "storage" / "baseline_spec.json") or {}, ensure_ascii=False).lower()
        looks_disabled = obj.background_worker_mode == "disabled_sync_only" or (
            obj.background_worker_mode == "none"
            and (
                "disable_background_tasks=true" in raw_base_text
                or "ld_disable_background_tasks" in raw_base_text
                or '"background_tasks": "disabled' in raw_base_text
            )
        )
        if looks_disabled:
            return CheckResult(
                "check_a3_baseline",
                False,
                "[V10.2-ASYNC] M-asg disabled background workers under full_async",
                relay=(
                    "full_async 契约下禁止在 M-asg 中直接关闭后台任务来规避本地文件队列脑裂！"
                    "原生为本地/嵌入式队列时首选 background_worker_mode='db_leader_lock'（如 PG advisory lock 单主跑 worker，零额外 F_m）；"
                    "原生依赖外部队列或单主消费成为实测瓶颈时使用 'external_queue'。若确需纯同步基线，请 report_blocked 交人工决定是否以 --sync-only 重跑。"
                ),
            )
    return CheckResult("check_a3_baseline", True, f"baseline_spec ok ({obj.instance_type}, {obj.db_instance_class})")


def check_a4_calibration(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "calibration_report.json", CalibrationReport, "check_a4_calibration")
    if not res.ok:
        return res
    if not obj.memory_headroom_ok:
        return CheckResult(
            "check_a4_calibration",
            False,
            f"memory headroom {obj.min_observed_memory_headroom:.1%} < 20%",
            detail={"memory_headroom_violated": True, "min_headroom": obj.min_observed_memory_headroom},
            relay=f"压测期间最小内存余量仅 {obj.min_observed_memory_headroom:.1%} (< 20%，违反 Q1.3)，需退回 A3 升档规格重标。",
        )
    if obj.early_wall_detected:
        return CheckResult(
            "check_a4_calibration",
            False,
            f"[V10-STAGE-A] premature SLO wall ({obj.bottleneck_resource})",
            detail={"early_wall_detected": True, "reason": obj.early_wall_reason},
            relay=(
                f"检测到低利用率早撞墙（非硬件瓶颈）：{obj.early_wall_reason} "
                "请先执行 App Server 并发度预扫（plan_concurrency_sweep_tool）调优 workers/threads/连接池，"
                "再用 next_rmax_probe_tool 重新二分标定真实 R_max 后才能冻结。"
            ),
        )
    required_pts = {"L0", "L1", "L2", "L3", "L4", "L5"}
    missing = sorted(required_pts - set(obj.load_points_rps))
    if missing:
        return CheckResult("check_a4_calibration", False, f"missing load points {missing}", relay=f"缺少负载点：{missing}")
    # V10.8-FRACTIONS: Enforce canonical slo_relative_load_fractions and forbid BURST inside load_points_rps
    if "BURST" in obj.load_points_rps:
        return CheckResult(
            "check_a4_calibration",
            False,
            "[V10.8-FRACTIONS] load_points_rps must not contain BURST (BURST is evaluated separately from L6_15x)",
            relay="calibration_report.load_points_rps 中禁止包含 BURST 键（BURST 由 bench-sweep 自动基于 L6_15x 派生）；请通过 fit_calibration_tool 重新生成。",
        )
    if str(getattr(obj, "calibration_mode", "") or "").strip().lower() == "slo_relative" and float(obj.r_max_rps or 0.0) > 0.0:
        from rsi_mono2esls.config_loader import load_defaults

        fracs = (load_defaults().get("calibration") or {}).get(
            "slo_relative_load_fractions",
            {"L0": 0.0, "L1": 0.10, "L2": 0.40, "L3": 0.65, "L4": 0.85, "L5": 1.00},
        )
        mismatched_fracs: list[str] = []
        for lbl, frac in fracs.items():
            f = float(frac)
            expected_rps = 0.0 if f <= 0.0 else round(max(0.1, f * float(obj.r_max_rps)), 3)
            actual_rps = float(obj.load_points_rps.get(lbl, -1.0))
            tol = max(0.25, 0.03 * max(expected_rps, 1.0))
            if abs(actual_rps - expected_rps) > tol:
                mismatched_fracs.append(f"{lbl}={actual_rps} (expected {expected_rps} = {f}*R_max)")
        if mismatched_fracs:
            return CheckResult(
                "check_a4_calibration",
                False,
                f"[V10.8-FRACTIONS] load_points_rps deviates from canonical slo_relative_load_fractions: {mismatched_fracs}",
                relay=(
                    f"calibration_mode='slo_relative' 下 load_points_rps 与 config/defaults.yaml 标准比例不符：{mismatched_fracs}。"
                    "严禁手改 L1..L5 档位（如把 L4 写成 1.0*R_max 或 L5 写成 1.25*R_max），请直接调用 fit_calibration_tool 生成。"
                ),
            )
    # V8-OPT-5: Ensure no is_async=True category has max_allowed_async_s=None
    null_async: list[str] = []
    for pt_name, rows in obj.steady_slos_by_point.items():
        for row in rows:
            if row.is_async and row.max_allowed_async_s is None:
                null_async.append(f"{pt_name}:{row.category_id}")
    for row in obj.burst_slos_anchored_l4:
        if row.is_async and row.max_allowed_async_s is None:
            null_async.append(f"BURST:{row.category_id}")
    if null_async:
        return CheckResult(
            "check_a4_calibration",
            False,
            f"[V8-OPT-5] async SLO cap missing: {null_async[:5]}",
            relay=f"以下异步类别缺少 max_allowed_async_s 硬上限（严禁为 null）：{null_async[:10]}；请用 fit_calibration_tool 重新生成。",
        )
    # V10.2: Under full_async, require >=1 actually measured ref_async_s across L1..L4 when async categories exist
    async_mode = _effective_async_eval_mode(ws)
    if async_mode == "full_async":
        async_rows_l1_l4 = [
            row
            for pt_name in ("L1", "L2", "L3", "L4")
            for row in (obj.steady_slos_by_point.get(pt_name) or [])
            if row.is_async
        ]
        if async_rows_l1_l4 and all(r.ref_async_s is None for r in async_rows_l1_l4):
            return CheckResult(
                "check_a4_calibration",
                False,
                "[V10.2-ASYNC] full_async requires measured ref_async_s in L1..L4 (got all None)",
                relay=(
                    "full_async 契约下检测到 L1..L4 存在 is_async=True 类别，但 ref_async_s 全部为 null（未测得真实单体异步闭环时延）。"
                    "请确认 M-asg 后台 worker 正常运行并重跑带 Canary 的标定点；若无法测出内部异步副作用，请调 report_blocked 交人工决定是否改用 --sync-only。"
                ),
            )
    # V8-OPT-5: When eval/masg_baseline/ has archived point dirs, enforce full point coverage
    masg_dir = ws / "eval" / "masg_baseline"
    if masg_dir.is_dir():
        archived_pts = {
            p.name for p in masg_dir.iterdir() if p.is_dir() and (p / "point.json").is_file()
        }
        if archived_pts:
            full_pts = {"L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"}
            missing_arch = sorted(full_pts - archived_pts)
            if missing_arch:
                return CheckResult(
                    "check_a4_calibration",
                    False,
                    f"[V8-OPT-5] incomplete masg_baseline archives: missing {missing_arch}",
                    relay=f"eval/masg_baseline/ 已归档 {sorted(archived_pts)}，但缺少必需基线点 {missing_arch}；请补测完整后再结束 A4。",
                )
            # V10.7.2: For DynamoDB monoliths, ensure non-zero per_request_var_cost_usd collected in L2..L5
            # is aggregated into calibration_report.monolith_per_request_var_cost_usd (never silently left 0.0).
            bs_raw = _read_json(ws / "storage" / "baseline_spec.json") or {}
            if str(bs_raw.get("db_engine") or "").lower() == "dynamodb" and float(obj.monolith_per_request_var_cost_usd or 0.0) <= 0.0:
                obs_vars: list[float] = []
                for lbl in ("L2", "L3", "L4", "L5"):
                    pd = _read_json(masg_dir / lbl / "point.json") or {}
                    try:
                        vc = float(pd.get("per_request_var_cost_usd") or 0.0)
                        if vc > 0.0:
                            obs_vars.append(vc)
                    except (TypeError, ValueError):
                        pass
                if obs_vars:
                    avg_vc = round(sum(obs_vars) / len(obs_vars), 9)
                    return CheckResult(
                        "check_a4_calibration",
                        False,
                        f"[V10.7.2-VARCOST] calibration_report monolith_per_request_var_cost_usd=0.0 despite measured DynamoDB cost ({avg_vc}/req)",
                        relay=(
                            f"eval/masg_baseline/L2..L5 已采到真实 DynamoDB 变额成本均值 {avg_vc}/req，"
                            "但 calibration_report.json 的 monolith_per_request_var_cost_usd 仍为 0.0。"
                            "请重新调用 fit_calibration_tool 自动回填后提交。"
                        ),
                    )
            # V10.2: When RSI_EVAL_PROFILE (or coord/run_config.json) locks adaptive/paper, verify archived points actually followed it
            import os as _os

            rcfg = _read_json(ws / "coord" / "run_config.json") or {}
            locked_prof = (_os.environ.get("RSI_EVAL_PROFILE") or str(rcfg.get("eval_profile") or "")).strip().lower()
            if locked_prof in ("adaptive", "paper"):
                bad_mode: list[str] = []
                for pt_lbl in ("L1", "L2", "L3", "L4", "L5"):
                    pf = masg_dir / pt_lbl / "point.json"
                    if pf.is_file():
                        try:
                            pdata = json.loads(pf.read_text(encoding="utf-8"))
                            mode = ((pdata.get("load") or {}).get("mode") or "")
                            if mode != "adaptive_steady":
                                bad_mode.append(f"{pt_lbl}(mode={mode or 'missing'})")
                        except Exception:
                            bad_mode.append(f"{pt_lbl}(unreadable)")
                if bad_mode:
                    return CheckResult(
                        "check_a4_calibration",
                        False,
                        f"[V10.2] eval protocol violation under RSI_EVAL_PROFILE={locked_prof}: {bad_mode}",
                        relay=(
                            f"外部已锁定 --eval-profile {locked_prof}，但以下稳态点未使用 adaptive_steady 模式：{bad_mode}。"
                            "请直接用 `python -m rsi_mono2esls bench-sweep ...` 重跑（禁止传 --no-adaptive 或手写定长脚本替代）。"
                        ),
                    )
                l6_pf = masg_dir / "L6_15x" / "point.json"
                if l6_pf.is_file():
                    try:
                        l6_data = json.loads(l6_pf.read_text(encoding="utf-8"))
                        if "asg_scale_readiness" not in l6_data:
                            return CheckResult(
                                "check_a4_calibration",
                                False,
                                "[V10.2] L6_15x missing asg_scale_readiness metadata",
                                relay=(
                                    f"外部已锁定 --eval-profile {locked_prof}，但 L6_15x/point.json 缺少 `asg_scale_readiness` 扩容等待记录。"
                                    "请通过 `bench-sweep` 重测 L6_15x（自动等待 >=2 台健康实例）。"
                                ),
                            )
                    except Exception:
                        pass
            l6_scale_pf = masg_dir / "L6_15x" / "point.json"
            if l6_scale_pf.is_file() and obj.bottleneck_resource == "cpu":
                try:
                    sr_l6 = (json.loads(l6_scale_pf.read_text(encoding="utf-8")) or {}).get("asg_scale_readiness")
                    if isinstance(sr_l6, dict) and sr_l6.get("ok") is False:
                        return CheckResult(
                            "check_a4_calibration",
                            False,
                            f"[V11-A4-L6-SCALE] CPU-bound baseline failed to scale out at L6_15x (in_service={sr_l6.get('in_service_healthy')}, timed_out={sr_l6.get('timed_out')})",
                            relay=(
                                "CPU 瓶颈单体的 L6_15x 未能成功扩容至 >=2 台健康实例（asg_scale_readiness.ok=false），"
                                "严禁将单机过载崩盘数据冻结为多机 M-asg 基线！请检查 Launch Template 启动脚本与 Node/Python 多核并发配置后重测 L6_15x。"
                            ),
                        )
                except Exception:
                    pass
            # V11.2-BURST-NOSCALE: Reject CPU-bound BURST points that saturated on 1 instance without ever triggering ASG scale-out
            burst_pf = masg_dir / "BURST" / "point.json"
            if burst_pf.is_file() and obj.bottleneck_resource == "cpu":
                try:
                    b_data = json.loads(burst_pf.read_text(encoding="utf-8")) or {}
                    b_load = b_data.get("load") or {}
                    asg_max_cfg = int((bs_raw.get("asg_max") or 4) if isinstance(bs_raw, dict) else 4)
                    init_inst = int(b_load.get("initial_instances") or 1)
                    peak_inst = int(b_load.get("peak_instances") or init_inst)
                    cool_reason = str(b_load.get("cooldown_stop_reason") or "")
                    b_cats = b_load.get("categories") or {}
                    b_max_err = max(
                        (float(cm.get("error_rate") or 0.0) for cm in b_cats.values() if isinstance(cm, dict)),
                        default=0.0,
                    )
                    if asg_max_cfg >= 2 and (
                        cool_reason == "never_scaled_out"
                        or (peak_inst <= init_inst and b_max_err > 0.05)
                    ):
                        return CheckResult(
                            "check_a4_calibration",
                            False,
                            f"[V11.2-BURST-NOSCALE] CPU-bound BURST never scaled out (instances {init_inst}->{peak_inst}, max_err={b_max_err:.1%}, cooldown={cool_reason or 'unknown'})",
                            relay=(
                                f"CPU 瓶颈单体的 BURST 点全程停留在 {peak_inst} 台实例从未触发 ASG 扩容（峰值错误率 {b_max_err:.1%}），"
                                "请确认 ASG TargetTracking 70% 策略在线并使用连续不间断峰值施压重测 BURST。"
                            ),
                        )
                except Exception:
                    pass
            # V11.2-FIXTURE-POLLUTION: Reject steady points polluted by stale/consumed one-shot 4xx fixtures (e.g. skipped post_warmup_reset)
            from rsi_mono2esls.aws_ops.bench_driver import detect_fixture_pollution

            loaded_steady: dict[str, dict[str, Any]] = {}
            for pt_lbl in ("L1", "L2", "L3", "L4", "L5", "L6_15x", "L6_20x"):
                pf = masg_dir / pt_lbl / "point.json"
                if pf.is_file():
                    try:
                        loaded_steady[pt_lbl] = json.loads(pf.read_text(encoding="utf-8"))
                    except Exception:
                        pass
            for pt_lbl, pdata in loaded_steady.items():
                poll_msg = str(pdata.get("fixture_pollution_warning") or "") or (
                    detect_fixture_pollution(pdata, loaded_steady) or ""
                )
                if poll_msg:
                    return CheckResult(
                        "check_a4_calibration",
                        False,
                        poll_msg,
                        relay=(
                            f"检测到 {pt_lbl} 存在一次性夹具耗尽/重置被跳过导致的大面积 4xx 污染：{poll_msg}。"
                            "请勿用 TTL 缓存跳过点前或预热后重置，执行完整净库重置后重测该负载点。"
                        ),
                    )
            if async_mode == "full_async":
                wp_raw = _read_json(ws / "storage" / "workload_profile.json")
                has_async = isinstance(wp_raw, dict) and any(
                    isinstance(c, dict) and c.get("is_async") for c in (wp_raw.get("categories") or [])
                )
                if has_async:
                    missing_can = []
                    for pt_lbl in ("L5", "L6_15x"):
                        pf = masg_dir / pt_lbl / "point.json"
                        if pf.is_file():
                            try:
                                pd = json.loads(pf.read_text(encoding="utf-8"))
                                if not pd.get("async_canary"):
                                    missing_can.append(pt_lbl)
                            except Exception:
                                missing_can.append(pt_lbl)
                    if missing_can:
                        return CheckResult(
                            "check_a4_calibration",
                            False,
                            f"[V10.4] full_async baseline archive missing async_canary on high-load points: {missing_can}",
                            relay=(
                                f"full_async 契约下高载/扩容基线点 {missing_can} 缺少 `async_canary` 实测数据。"
                                "请在 `bench-sweep` 中保留 `--canary-specs`（支持 `{label}` 模板）覆盖 L1..L6_15x 与 BURST。"
                            ),
                        )
                    # V10.8-CANARY: Reject broken/0% canaries directly at A4 (aligned with V10.7.3 freeze gate)
                    degraded_can: list[str] = []
                    for pt_lbl in ("L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
                        pf = masg_dir / pt_lbl / "point.json"
                        if not pf.is_file():
                            continue
                        try:
                            pd = json.loads(pf.read_text(encoding="utf-8"))
                            by_can = (pd.get("async_canary") or {}).get("by_canary") or {}
                            min_rate = 0.50 if pt_lbl in ("L6_15x", "BURST") else 0.90
                            for cid, cinfo in by_can.items():
                                if isinstance(cinfo, dict) and cinfo.get("async_completion_rate") is not None:
                                    rate = float(cinfo["async_completion_rate"])
                                    if rate < min_rate:
                                        degraded_can.append(f"{pt_lbl}.{cid}={rate:.3f}<{min_rate:.2f}")
                        except Exception:
                            pass
                    if degraded_can:
                        return CheckResult(
                            "check_a4_calibration",
                            False,
                            f"[V10.8-CANARY] full_async baseline archive has degraded/broken canaries: {degraded_can[:6]}",
                            relay=(
                                f"eval/masg_baseline 存在损坏或低完成率异步 Canary：{degraded_can[:8]}。"
                                "请检查是否在 bench-sweep 中误传了静态单点 canary_specs 导致跨点 reset 清空夹具池；"
                                "请改用 `--canary-specs loadtest/rendered/canary_specs_{label}.json` 配合 `--reset-cmd` 重采。"
                            ),
                        )
    # V10.4: Verify monolith_hourly_fixed_cost_usd matches canonical config/prices_us_east_1.json
    base_spec_raw = _read_json(ws / "storage" / "baseline_spec.json")
    if isinstance(base_spec_raw, dict):
        try:
            from rsi_mono2esls.cost.calculator import compute_monolith_fixed_hourly_usd

            canonical = compute_monolith_fixed_hourly_usd(base_spec_raw)
            expected_fm = float(canonical["monolith_hourly_fixed_cost_usd"])
            actual_fm = float(obj.monolith_hourly_fixed_cost_usd)
            tol = max(0.015, 0.06 * expected_fm)
            if abs(actual_fm - expected_fm) > tol:
                return CheckResult(
                    "check_a4_calibration",
                    False,
                    f"[V10.4-PRICE] monolith_hourly_fixed_cost_usd=${actual_fm:.5f}/h deviates from canonical prices_us_east_1.json (${expected_fm:.5f}/h)",
                    detail={"actual_fm": actual_fm, "expected_fm": expected_fm, "items": canonical["hourly_items_usd"]},
                    relay=(
                        f"monolith_hourly_fixed_cost_usd (${actual_fm:.5f}/h) 与项目统一价目表 config/prices_us_east_1.json "
                        f"计算的 {canonical['hourly_items_usd']} 合计 (${expected_fm:.5f}/h) 偏差超过容差 (±${tol:.4f}/h)。"
                        "请调用 compute_monolith_fixed_cost_tool 或 fit_calibration_tool(use_canonical_prices=True) 自动计算，严禁手写单价。"
                    ),
                )
        except Exception:
            pass
    return CheckResult("check_a4_calibration", True, f"R_max={obj.r_max_rps} rps, bottleneck={obj.bottleneck_resource}")


# --------------------------------------------------------------------------- Stage B checks

def check_b1_units(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "b1_units.json", DecompositionPlan, "check_b1_units")
    if not res.ok:
        return res
    if not obj.units:
        return CheckResult("check_b1_units", False, "no candidate units", relay="b1_units.json 中候选单位列表为空。")
    reg = SeedRegistry.load()
    valid = reg.valid_ids()
    for u in obj.units:
        if not u.seed_ids or any(s not in valid for s in u.seed_ids):
            return CheckResult(
                "check_b1_units",
                False,
                f"unit {u.unit_id} missing or invalid seed_ids",
                relay=f"B1 候选单位 {u.unit_id} 必须引用真实存在的 SEED-DECOMP-* ID（当前：{u.seed_ids}）。",
            )
    return CheckResult("check_b1_units", True, f"{len(obj.units)} candidate units")


def check_b2_recommendations(ws: Path) -> CheckResult:
    mono, r1 = _validate_model(ws / "storage" / "monolith_profile.json", MonolithProfile, "check_b2_recommendations")
    b1, r2 = _validate_model(ws / "storage" / "b1_units.json", DecompositionPlan, "check_b2_recommendations")
    b2, r3 = _validate_model(ws / "storage" / "b2_recommendations.json", UnitRecommendations, "check_b2_recommendations")
    for r in (r1, r2, r3):
        if not r.ok:
            return r

    reg = SeedRegistry.load()
    cite = verify_seed_citations(reg, recommendations=b2)
    if not cite.passed:
        return CheckResult("check_b2_recommendations", False, "seed citation check failed", relay="\n".join(cite.violations))

    units_map = {u.unit_id: u for u in b1.units}
    violations: list[str] = []
    for item in b2.items:
        unit = units_map.get(item.unit_id)
        if not unit:
            violations.append(f"未知单位 {item.unit_id}")
            continue
        for cand in item.top_k:
            verdict = evaluate_unit_candidate(mono, unit, cand)
            if not verdict.passed:
                violations.extend([f"[{item.unit_id}/{cand.option_id}] {v}" for v in verdict.violations])

    if violations:
        return CheckResult(
            "check_b2_recommendations",
            False,
            f"{len(violations)} hard-gate violations in B2 Top-k",
            relay="B2 Top-k 候选中仍包含违反硬约束门的方案（应淘汰进 eliminated_by_hard_gate）：\n" + "\n".join(violations),
        )
    return CheckResult("check_b2_recommendations", True, f"B2 Top-k verified ({len(b2.items)} units, 100% seed traced)")


def check_b3_entry(ws: Path) -> CheckResult:
    obj, res = _validate_model(ws / "storage" / "b3_entry.json", EntryTopologyPlan, "check_b3_entry")
    if not res.ok:
        return res
    reg = SeedRegistry.load()
    unknown = [s for s in obj.seed_ids if s not in reg.valid_ids()]
    if not obj.seed_ids or unknown:
        return CheckResult(
            "check_b3_entry",
            False,
            "missing/invalid seed_ids in b3_entry.json",
            relay=f"b3_entry.json 必须引用有效 SEED-ENTRY-* ID（未知：{unknown}）。",
        )
    return CheckResult("check_b3_entry", True, f"entry={obj.entry_kind}, auth={obj.auth_carrier}")


def check_b4_migration_plan(ws: Path) -> CheckResult:
    mono, r1 = _validate_model(ws / "storage" / "monolith_profile.json", MonolithProfile, "check_b4_migration_plan")
    wl, r2 = _validate_model(ws / "storage" / "workload_profile.json", WorkloadProfile, "check_b4_migration_plan")
    base, r3 = _validate_model(ws / "storage" / "baseline_spec.json", BaselineSpec, "check_b4_migration_plan")
    cal, r4 = _validate_model(ws / "storage" / "calibration_report.json", CalibrationReport, "check_b4_migration_plan")
    b1, r5 = _validate_model(ws / "storage" / "b1_units.json", DecompositionPlan, "check_b4_migration_plan")
    plan, r6 = _validate_model(ws / "storage" / "migration_plan.json", MigrationPlan, "check_b4_migration_plan")
    for r in (r1, r2, r3, r4, r5, r6):
        if not r.ok:
            return r

    reg = SeedRegistry.load()
    res = validate_b4_global_consistency(mono, wl, base, cal, b1, plan, reg)
    if not res.passed:
        return CheckResult(
            "check_b4_migration_plan",
            False,
            f"{len(res.hard_conflicts)} global hard conflicts",
            detail=res.to_dict(),
            relay="B4 全局一致性硬冲突未消除：\n" + "\n".join(res.hard_conflicts),
        )

    # V13.1: Require factorized 5-axis design_space.json with valid Seed citations on every option
    from rsi_mono2esls.engine.dse import ALL_AXES
    from rsi_mono2esls.schemas import DesignSpaceTable

    ds_path = ws / "storage" / "design_space.json"
    ds, r_ds = _validate_model(ds_path, DesignSpaceTable, "check_b4_migration_plan")
    if not r_ds.ok:
        return CheckResult(
            "check_b4_migration_plan",
            False,
            "missing or invalid storage/design_space.json",
            detail=res.to_dict(),
            relay=(
                "V13.1 必填：未找到合法的 WS/storage/design_space.json（5 轴组件选项表："
                "entry/compute/network/data_layer/async，每轴至少含 1 个 is_baseline_v0=true 选项及合法 seed_ids）。\n"
                + (r_ds.relay or r_ds.summary)
            ),
        )
    present_axes = {o.axis for o in ds.options}
    missing_axes = [a for a in ALL_AXES if a not in present_axes]
    if missing_axes:
        return CheckResult(
            "check_b4_migration_plan",
            False,
            f"design_space.json missing axes: {missing_axes}",
            relay=f"WS/storage/design_space.json 缺少必填正交轴：{missing_axes}（要求覆盖全部 5 轴：{list(ALL_AXES)}）。",
        )
    valid_seeds = reg.valid_ids()
    bad_opts = [
        f"{o.option_id}: {[s for s in o.seed_ids if s not in valid_seeds] or ['<empty>']}"
        for o in ds.options
        if (not o.seed_ids) or any(s not in valid_seeds for s in o.seed_ids)
    ]
    if bad_opts:
        return CheckResult(
            "check_b4_migration_plan",
            False,
            f"design_space.json invalid seed citations: {bad_opts[:5]}",
            relay=f"WS/storage/design_space.json 以下选项引用了空或不存在的 Seed ID：{bad_opts}",
        )

    return CheckResult(
        "check_b4_migration_plan",
        True,
        f"migration_plan valid ({len(plan.selected_units)} units, design_space {len(ds.options)} options / 5 axes)",
        detail=res.to_dict(),
    )


# --------------------------------------------------------------------------- Stage C, D, E checks

def check_c1_monorepo(ws: Path) -> CheckResult:
    repo = ws / "output" / "repo"
    required = [repo / "services", repo / "shared", repo / "infra"]
    missing = [p.name for p in required if not p.is_dir()]
    if missing:
        return CheckResult(
            "check_c1_monorepo",
            False,
            f"monorepo missing directories {missing}",
            relay=f"WS/output/repo/ 缺少标准 Monorepo 目录：{missing}（要求含 services/, shared/, infra/）。",
        )
    return CheckResult("check_c1_monorepo", True, "monorepo layout present")


def check_c2_cdk(ws: Path) -> CheckResult:
    compliance = _read_json(ws / "storage" / "cdk_compliance.json")
    if not isinstance(compliance, dict) or not compliance.get("passed"):
        issues = (compliance or {}).get("violations") or ["未找到通过的 storage/cdk_compliance.json"]
        return CheckResult(
            "check_c2_cdk",
            False,
            "CDK static compliance failed",
            relay="C2 CDK 静态合规校验未通过（H1/Q1.6/Q1.7）：\n" + "\n".join(str(x) for x in issues),
        )
    return CheckResult("check_c2_cdk", True, "CDK static compliance & deployment verified")


def check_c3_functional(ws: Path) -> CheckResult:
    gate = _read_json(ws / "storage" / "c3_functional_gate.json")
    if not isinstance(gate, dict) or not gate.get("passed"):
        failures = (gate or {}).get("failures") or ["功能等价测试未通过或未产出 c3_functional_gate.json"]
        arch_blocker = bool((gate or {}).get("architectural_blocker", False))
        return CheckResult(
            "check_c3_functional",
            False,
            f"C3 functional gate failed (arch_blocker={arch_blocker})",
            detail={"architectural_blocker": arch_blocker, "failures": failures},
            relay="C3 功能等价门槛未通过（H3/H7/C4）：\n" + "\n".join(str(x) for x in failures),
        )
    return CheckResult("check_c3_functional", True, "C3 functional equivalence 100% PASS")


def make_variant_diag_check(variant: str, stage_tag: str) -> Callable[[Path], CheckResult]:
    def _check(ws: Path) -> CheckResult:
        path = ws / "eval" / "variants" / f"{variant}-{stage_tag}.json"
        obj, res = _validate_model(path, DiagnosticEvalReport, f"check_{variant}_{stage_tag}")
        if not res.ok:
            return res
        if not obj.c3_passed:
            return CheckResult(
                f"check_{variant}_{stage_tag}",
                False,
                f"{variant}-{stage_tag} broke C3 functional gate",
                relay=f"{variant}-{stage_tag} 破坏了 C3 功能等价门槛。",
            )
        return CheckResult(
            f"check_{variant}_{stage_tag}",
            True,
            f"{variant}-{stage_tag}: slo={obj.all_slo_passed}, cost=${obj.target_unit_outcome_cost_usd}",
        )

    return _check


def check_e_full(ws: Path) -> CheckResult:
    data = _read_json(ws / "eval" / "e_full_metrics_and_cost.json")
    if not isinstance(data, dict) or "inflection" not in data or "points" not in data:
        return CheckResult(
            "check_e_full",
            False,
            "eval/e_full_metrics_and_cost.json missing or incomplete",
            relay="缺少全量负载点三层指标与拐点计算结果 eval/e_full_metrics_and_cost.json。",
        )

    # V12.1 (E5-F9): Verify root mirror contract fields agree with verdict.all_slo_passed_by_point
    # and headline diagnostic point category metrics.
    contract_issues: list[str] = []
    verdict = data.get("verdict") if isinstance(data.get("verdict"), dict) else {}
    by_pt = verdict.get("all_slo_passed_by_point") if isinstance(verdict.get("all_slo_passed_by_point"), dict) else {}
    if by_pt and "all_slo_passed" in data:
        expected_all = all(bool(v) for v in by_pt.values())
        actual_all = bool(data.get("all_slo_passed"))
        if actual_all != expected_all:
            failing_pts = [k for k, v in by_pt.items() if not v]
            contract_issues.append(
                f"root all_slo_passed={actual_all} contradicts verdict.all_slo_passed_by_point "
                f"(expected {expected_all}; failing_points={failing_pts})"
            )

    headline_pt = str(verdict.get("headline_load_point") or data.get("diagnostic_point") or "")
    if headline_pt and "headline_bottleneck_p99_ms" in verdict and "bottleneck_p99_ms" in data:
        try:
            if abs(float(data["bottleneck_p99_ms"]) - float(verdict["headline_bottleneck_p99_ms"])) > 1.0:
                contract_issues.append(
                    f"root bottleneck_p99_ms={data['bottleneck_p99_ms']} != "
                    f"verdict.headline_bottleneck_p99_ms={verdict['headline_bottleneck_p99_ms']}"
                )
        except (TypeError, ValueError):
            pass

    if contract_issues:
        return CheckResult(
            "check_e_full",
            False,
            f"E_FULL report contract mismatch: {'; '.join(contract_issues)}",
            relay=(
                "eval/e_full_metrics_and_cost.json 根镜像字段与逐点 verdict 矛盾（E5-F9）：\n"
                + "\n".join(contract_issues)
                + "\n请确保 root.all_slo_passed == all(verdict.all_slo_passed_by_point.values()) "
                "且 root.bottleneck_p99_ms 与 verdict.headline_bottleneck_p99_ms 一致（并另记 headline_max_category_p99_ms）。"
            ),
        )
    return CheckResult("check_e_full", True, f"E_FULL complete (inflection={data['inflection'].get('status')})")


def check_e5_final(ws: Path) -> CheckResult:
    md = ws / "eval" / "evaluation_report.md"
    cleanup = _read_json(ws / "eval" / "cleanup_audit.json")
    if not md.is_file():
        return CheckResult("check_e5_final", False, "eval/evaluation_report.md missing", relay="未生成最终评估报告 eval/evaluation_report.md。")
    if not isinstance(cleanup, dict) or not cleanup.get("clean"):
        leaked = (cleanup or {}).get("residual_resources") or ["未执行或未通过 E5 资源清理巡检"]
        return CheckResult(
            "check_e5_final",
            False,
            f"E5 resource cleanup failed: {leaked}",
            relay=f"E5 资源清理门禁未通过，检测到残留计费资源：{leaked}",
        )
    return CheckResult("check_e5_final", True, "evaluation_report.md archived & 0 residual AWS resources")


CHECKS: dict[str, Callable[[Path], CheckResult]] = {
    "check_a1_profile": check_a1_profile,
    "check_a2_workload": check_a2_workload,
    "check_a3_baseline": check_a3_baseline,
    "check_a4_calibration": check_a4_calibration,
    "check_b1_units": check_b1_units,
    "check_b2_recommendations": check_b2_recommendations,
    "check_b3_entry": check_b3_entry,
    "check_b4_migration_plan": check_b4_migration_plan,
    "check_c1_monorepo": check_c1_monorepo,
    "check_c2_cdk": check_c2_cdk,
    "check_c3_functional": check_c3_functional,
    "check_v0_init": make_variant_diag_check("v0", "init"),
    "check_v0_tuned": make_variant_diag_check("v0", "tuned"),
    "check_v1_init": make_variant_diag_check("v1", "init"),
    "check_v1_tuned": make_variant_diag_check("v1", "tuned"),
    "check_v2_init": make_variant_diag_check("v2", "init"),
    "check_v2_tuned": make_variant_diag_check("v2", "tuned"),
    "check_e_full": check_e_full,
    "check_e5_final": check_e5_final,
}

def make_variant_c1_check(variant: str) -> Callable[[Path], CheckResult]:
    def _chk(ws: Path) -> CheckResult:
        repo = ws / "output" / f"repo-{variant}"
        if not repo.is_dir():
            repo = ws / "output" / "repo"
        required = [repo / "services", repo / "shared", repo / "infra"]
        missing = [p.name for p in required if not p.is_dir()]
        if missing:
            return CheckResult(
                f"check_c1_{variant}",
                False,
                f"monorepo {repo.name} missing directories {missing}",
                relay=f"WS/output/{repo.name}/ 缺少标准 Monorepo 目录：{missing}（要求含 services/, shared/, infra/）。",
            )
        return CheckResult(f"check_c1_{variant}", True, f"{repo.name} layout present")

    return _chk


def make_variant_c2_check(variant: str) -> Callable[[Path], CheckResult]:
    def _chk(ws: Path) -> CheckResult:
        compliance = _read_json(ws / "storage" / "variants" / variant / "cdk_compliance.json")
        if compliance is None:
            compliance = _read_json(ws / "storage" / "cdk_compliance.json")
        if not isinstance(compliance, dict) or not compliance.get("passed"):
            issues = (compliance or {}).get("violations") or [f"未找到通过的 storage/variants/{variant}/cdk_compliance.json"]
            return CheckResult(
                f"check_c2_{variant}",
                False,
                f"CDK static compliance failed ({variant})",
                relay=f"C2 ({variant}) CDK 静态合规校验未通过（H1/Q1.6/Q1.7）：\n" + "\n".join(str(x) for x in issues),
            )
        return CheckResult(f"check_c2_{variant}", True, f"CDK static compliance & deployment verified ({variant})")

    return _chk


def make_variant_c3_check(variant: str) -> Callable[[Path], CheckResult]:
    def _chk(ws: Path) -> CheckResult:
        gate = _read_json(ws / "storage" / "variants" / variant / "c3_functional_gate.json")
        if gate is None:
            gate = _read_json(ws / "storage" / "c3_functional_gate.json")
        if not isinstance(gate, dict) or not gate.get("passed"):
            fails = (gate or {}).get("failures") or [f"未找到通过的 storage/variants/{variant}/c3_functional_gate.json"]
            return CheckResult(
                f"check_c3_{variant}",
                False,
                f"C3 functional gate failed ({variant})",
                detail=gate if isinstance(gate, dict) else {},
                relay=f"C3 ({variant}) 部署后功能等价门禁未通过：\n" + "\n".join(str(x) for x in fails),
            )
        return CheckResult(f"check_c3_{variant}", True, f"C3 functional gate passed ({variant})")

    return _chk


_DYNAMIC_VARIANT_DIAG_RE = re.compile(r"^check_(.+)_(init|tuned)$")
_DYNAMIC_VARIANT_C1_RE = re.compile(r"^check_c1_(.+)$")
_DYNAMIC_VARIANT_C2_RE = re.compile(r"^check_c2_(.+)$")
_DYNAMIC_VARIANT_C3_RE = re.compile(r"^check_c3_(.+)$")


def resolve_check(
    name: str,
    registry: dict[str, Callable[[Path], CheckResult]] | None = None,
) -> Callable[[Path], CheckResult]:
    """Resolve static checks and dynamic D-arch variant checks (c1/c2/c3/init/tuned)."""
    reg = registry if registry is not None else CHECKS
    if name in reg:
        return reg[name]
    m_c1 = _DYNAMIC_VARIANT_C1_RE.match(name)
    if m_c1 and m_c1.group(1) != "monorepo":
        return make_variant_c1_check(m_c1.group(1))
    m_c2 = _DYNAMIC_VARIANT_C2_RE.match(name)
    if m_c2 and m_c2.group(1) != "cdk":
        return make_variant_c2_check(m_c2.group(1))
    m_c3 = _DYNAMIC_VARIANT_C3_RE.match(name)
    if m_c3 and m_c3.group(1) != "functional":
        return make_variant_c3_check(m_c3.group(1))
    m = _DYNAMIC_VARIANT_DIAG_RE.match(name)
    if m:
        return make_variant_diag_check(m.group(1), m.group(2))
    raise KeyError(name)


# --------------------------------------------------------------------------- ToolGuard

def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class ToolGuard:
    """Detect and undo worker edits to rsi-mono2esls pipeline source/agents."""

    def __init__(self, package_root: Path = PACKAGE_ROOT, agents_dir: Path = AGENTS_DIR):
        self.package_root = package_root
        self.repo = WORKSPACE_ROOT
        self.agents_dir = agents_dir
        self.baseline: dict[str, Any] = {}

    def _files_snapshot(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for sub in ("src", "config", "templates", "agents"):
            root = self.package_root / sub
            if not root.is_dir():
                continue
            for p in sorted(root.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    out[p.relative_to(self.package_root).as_posix()] = _sha(p)
        return out

    def _git_head_and_clean(self) -> tuple[str | None, set[str]]:
        """Return (HEAD commit sha, set of dirty package_root-relative paths) so external `git pull`/`commit`
        on the host repo never falsely escalates an innocent running worker (`airline-booking-v12-a` fix)."""
        try:
            head_proc = subprocess.run(
                ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            head = head_proc.stdout.strip() if head_proc.returncode == 0 else None
            rel_pkg = self.package_root.resolve().relative_to(self.repo.resolve()).as_posix()
            st_proc = subprocess.run(
                ["git", "-C", str(self.repo), "status", "--porcelain", "--", rel_pkg],
                capture_output=True,
                text=True,
                timeout=10,
            )
            dirty: set[str] = set()
            if st_proc.returncode == 0:
                prefix = rel_pkg.rstrip("/") + "/"
                for line in st_proc.stdout.splitlines():
                    raw_p = line[3:].strip().strip('"').replace("\\", "/")
                    if " -> " in raw_p:
                        raw_p = raw_p.split(" -> ", 1)[1].strip('"')
                    if raw_p.startswith(prefix):
                        dirty.add(raw_p[len(prefix) :])
            return head, dirty
        except Exception:
            return None, set()

    def capture(self) -> dict[str, Any]:
        head, dirty = self._git_head_and_clean()
        self.baseline = {"files": self._files_snapshot(), "git_head": head, "git_dirty": sorted(dirty)}
        return self.baseline

    def load(self, baseline: dict[str, Any]) -> None:
        self.baseline = baseline

    def violations(self) -> dict[str, list[str]]:
        before = self.baseline.get("files", {})
        now = self._files_snapshot()
        added = sorted(rel for rel in now if rel not in before)
        modified = sorted(rel for rel in before if now.get(rel) != before[rel])
        if (added or modified) and self.baseline.get("git_head"):
            cur_head, cur_dirty = self._git_head_and_clean()
            prev_head = self.baseline.get("git_head")
            prev_dirty = set(self.baseline.get("git_dirty") or ())
            if cur_head and cur_head != prev_head:
                # Host git HEAD moved (external commit/pull): exempt files that are clean at cur_head!
                added = [r for r in added if r in cur_dirty and r not in prev_dirty]
                modified = [r for r in modified if r in cur_dirty]
                if not added and not modified:
                    self.capture()
        return {"repo_new": added, "repo_changed": modified, "agents": []}

    def revert(self, paths: list[str]) -> None:
        for rel in paths:
            p = self.package_root / rel
            if p.is_file():
                p.unlink()
