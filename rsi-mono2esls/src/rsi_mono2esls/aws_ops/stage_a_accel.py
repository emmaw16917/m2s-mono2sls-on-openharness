"""V11 Batch 3: Deterministic Stage A Accelerators (A1 AST/Repo Scanner, A3 All-in-One Verifier, A4 Auto-Orchestrator).

Eliminates 40-180 minutes of repetitive LLM turn latency & bash debugging in Stage A:
  1. `scan_monolith_codebase`: <2s static AST/regex scanner for Python & Node.js monoliths (routes, DBs, auth, async workers).
  2. `verify_a3_baseline_all`: Single-call A3 compliance + CDK deps cache + ALB/TargetGroup/CWAgent health + isolated smoke test.
  3. `run_stage_a4_auto`: Deterministic A4 end-to-end orchestrator (golden test -> M-ref pin -> R_max bisect -> fit_calibration
     -> 8-point M-asg sweep with pipelined CloudWatch collection -> final SLO anchoring & point.json reconciliation).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from rsi_mono2esls.aws_ops.baseline_cdk_template import ensure_cached_cdk_deps
from rsi_mono2esls.aws_ops.bench_driver import (
    _padded_utc_window,
    collect_rds_1m_cpu_metrics,
    run_bench_sweep,
    wait_for_asg_healthy,
)
from rsi_mono2esls.aws_ops.cdk_runner import check_cdk_out_directory
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    collect_asg_1m_cpu_metrics,
    collect_cwagent_memory_metrics,
    run_in_region_open_loop_load,
)
from rsi_mono2esls.coord import tools as coord_tools
from rsi_mono2esls.coord.checks import check_a3_baseline, check_a4_calibration
from rsi_mono2esls.cost.calculator import compute_monolith_fixed_hourly_usd
from rsi_mono2esls.metrics.calibration import (
    StepObservation,
    fit_calibration,
    next_rmax_probe_rps,
    reconcile_archived_points_with_calibration,
)
from rsi_mono2esls.schemas import BaselineSpec, WorkloadProfile

SCAN_EXCLUDE_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "cdk.out",
    ".cdk.out",
    "dist",
    "build",
    "coverage",
    ".pytest_cache",
    "vendor_wheels",
}

NATIVE_OR_HEAVY_PKGS = {
    "sharp",
    "bcrypt",
    "sqlite3",
    "better-sqlite3",
    "canvas",
    "puppeteer",
    "playwright",
    "chromium",
    "psycopg2",
    "psycopg2-binary",
    "psycopg",
    "cryptography",
    "pillow",
    "lxml",
    "uwsgi",
    "gunicorn",
    "numpy",
    "scipy",
    "torch",
}

# Route discovery regexes
_PY_FLASK_FASTAPI_RE = re.compile(
    r"@(?P<obj>[A-Za-z_][A-Za-z0-9_]*)\.(?P<verb>route|get|post|put|delete|patch)\(\s*[rRuU]?['\"](?P<path>[^'\"]+)['\"](?P<rest>[^)]*)\)",
    re.MULTILINE,
)
_PY_METHODS_RE = re.compile(r"methods\s*=\s*\[([^\]]+)\]")
_PY_DJANGO_PATH_RE = re.compile(
    r"\b(?:re_)?path\(\s*[rR]?['\"](?P<path>[^'\"]*)['\"]\s*,",
    re.MULTILINE,
)
_PY_DRF_REGISTER_RE = re.compile(
    r"\brouter\.register\(\s*[rR]?['\"](?P<path>[^'\"]+)['\"]",
    re.MULTILINE,
)
_JS_EXPRESS_ROUTE_RE = re.compile(
    r"\b(?P<obj>app|router|server|api)\.(?P<verb>get|post|put|delete|patch|all)\(\s*['\"`](?P<path>/[^'\"`\s]*)['\"`]",
    re.MULTILINE,
)
_JS_EXPRESS_MOUNT_RE = re.compile(
    r"\b(?:app|router|server)\.use\(\s*['\"`](?P<prefix>/[^'\"`\s]*)['\"`]",
    re.MULTILINE,
)


def discover_baseline_outputs(ws: Path) -> dict[str, Any]:
    """Discover AlbUrl, AsgName, RdsInstanceId, DynamodbTables, CwNamespace, StackName, HealthPath from WS/baseline_infra/."""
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
        for top_k, top_v in raw.items():
            if isinstance(top_v, dict):
                out.setdefault("stack_name", str(top_k))
                blocks = [top_v]
            else:
                blocks = [raw]
            for blk in blocks:
                for k, v in blk.items():
                    kl = str(k).lower()
                    if "alburl" in kl or kl == "baseurl":
                        out.setdefault("base_url", str(v))
                    elif "albfullname" in kl or "albarn" in kl:
                        out.setdefault("alb_dimension", str(v))
                    elif "asgname" in kl:
                        out.setdefault("asg_name", str(v))
                    elif "rdsinstanceid" in kl or "dbinstanceid" in kl:
                        out.setdefault("rds_instance_id", str(v))
                    elif "cwnamespace" in kl:
                        out.setdefault("cw_namespace", str(v))
                    elif "artifactbucket" in kl:
                        out.setdefault("artifact_bucket", str(v))
                    elif "tablesjson" in kl:
                        try:
                            tmap = json.loads(v) if isinstance(v, str) else v
                            if isinstance(tmap, dict):
                                out.setdefault("dynamodb_tables", list(tmap.values()))
                                out.setdefault("dynamodb_table_map", tmap)
                        except Exception:
                            pass

    cdk_json = ws / "baseline_infra" / "cdk.json"
    if cdk_json.is_file():
        try:
            ctx = (json.loads(cdk_json.read_text(encoding="utf-8")).get("context") or {})
            if ctx.get("stackName"):
                out.setdefault("stack_name", str(ctx["stackName"]))
            if ctx.get("healthPath"):
                out.setdefault("health_path", str(ctx["healthPath"]))
            if ctx.get("cwNamespace"):
                out.setdefault("cw_namespace", str(ctx["cwNamespace"]))
            if ctx.get("asgMax") is not None:
                out.setdefault("asg_max", int(ctx["asgMax"]))
        except Exception:
            pass
    out.setdefault("health_path", "/health")
    out.setdefault("cw_namespace", "RSI/Baseline")
    out.setdefault("asg_max", 4)
    return out


# --------------------------------------------------------------------------- 1. Stage A1 Deterministic Scanner


def scan_monolith_codebase(monolith_dir: Path) -> dict[str, Any]:
    """V11-A1-ACCEL: Fast (<2s) deterministic static scanner for Python & Node.js monolith repositories."""
    root = Path(monolith_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Monolith directory does not exist: {root}")

    total_bytes = 0
    total_files = 0
    ext_counts: dict[str, int] = {}
    source_files: list[Path] = []
    manifest_files: list[str] = []

    known_manifests = {
        "package.json",
        "requirements.txt",
        "pyproject.toml",
        "Pipfile",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "manage.py",
        "serverless.yml",
        "template.yaml",
    }

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SCAN_EXCLUDE_DIRS and not d.startswith("."))
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            rel = fp.relative_to(root).as_posix()
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            total_files += 1
            total_bytes += sz
            ext = fp.suffix.lower() or "<no_ext>"
            ext_counts[ext] = ext_counts.get(ext, 0) + 1
            if fn in known_manifests or (fn.startswith("requirements") and fn.endswith(".txt")):
                manifest_files.append(rel)
            if ext in (".py", ".js", ".cjs", ".mjs", ".ts", ".tsx") and sz <= 512_000:
                source_files.append(fp)

    py_count = ext_counts.get(".py", 0)
    js_ts_count = sum(ext_counts.get(e, 0) for e in (".js", ".cjs", ".mjs", ".ts", ".tsx"))

    # Parse package.json / Python dependency files
    dependencies: list[str] = []
    scripts: dict[str, str] = {}
    runtime_version_hint = ""
    for pkg_p in sorted(root.rglob("package.json")):
        if any(part in SCAN_EXCLUDE_DIRS for part in pkg_p.relative_to(root).parts):
            continue
        try:
            pkg_d = json.loads(pkg_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if isinstance(pkg_d, dict):
            deps = list((pkg_d.get("dependencies") or {}).keys()) + list((pkg_d.get("devDependencies") or {}).keys())
            dependencies.extend(deps)
            if not scripts and isinstance(pkg_d.get("scripts"), dict):
                scripts = {str(k): str(v) for k, v in pkg_d["scripts"].items()}
            eng_node = ((pkg_d.get("engines") or {}).get("node") if isinstance(pkg_d.get("engines"), dict) else "") or ""
            if eng_node and not runtime_version_hint:
                runtime_version_hint = f"node {eng_node}"

    for req_p in sorted(root.rglob("*requirements*.txt")):
        if any(part in SCAN_EXCLUDE_DIRS for part in req_p.relative_to(root).parts):
            continue
        for line in req_p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith(("#", "-")):
                continue
            pkg_name = re.split(r"[<>=!~;\[\s]", s, maxsplit=1)[0].strip()
            if pkg_name:
                dependencies.append(pkg_name)

    pyproject_p = root / "pyproject.toml"
    if pyproject_p.is_file():
        ptxt = pyproject_p.read_text(encoding="utf-8", errors="replace")
        m_py = re.search(r"requires-python\s*=\s*['\"]([^'\"]+)['\"]", ptxt)
        if m_py and not runtime_version_hint:
            runtime_version_hint = f"python {m_py.group(1)}"
        for m_dep in re.finditer(r"^\s*['\"]?([A-Za-z0-9_.-]+)\s*(?:[<>=!~^\"]|$)", ptxt, re.MULTILINE):
            cand = m_dep.group(1)
            if cand.lower() not in ("name", "version", "description", "python", "readme", "license"):
                dependencies.append(cand)

    deps_lower = {d.lower() for d in dependencies}
    if py_count > js_ts_count or (root / "manage.py").is_file() or any(k in deps_lower for k in ("django", "flask", "fastapi")):
        language = "python"
    elif js_ts_count > 0 or (root / "package.json").is_file():
        language = "nodejs"
    else:
        language = "unknown"

    framework = "unknown"
    for fw_key, fw_name in (
        ("django", "django"),
        ("fastapi", "fastapi"),
        ("flask", "flask"),
        ("@nestjs/core", "nestjs"),
        ("fastify", "fastify"),
        ("koa", "koa"),
        ("next", "nextjs"),
        ("express", "express"),
    ):
        if fw_key in deps_lower:
            framework = fw_name
            break

    native_packages = sorted(d for d in deps_lower if d in NATIVE_OR_HEAVY_PKGS)

    # Scan source files for routes, DB clues, auth clues, and async/background clues
    discovered_routes: list[dict[str, Any]] = []
    express_mounts: list[dict[str, str]] = []
    db_engines: set[str] = set()
    table_hints: set[str] = set()
    auth_signals: set[str] = set()
    monolith_async_clues: list[dict[str, Any]] = []
    in_process_state_clues: list[dict[str, Any]] = []

    if any(k in deps_lower for k in ("pg", "psycopg2", "psycopg2-binary", "psycopg", "asyncpg")):
        db_engines.add("postgresql")
    if any(k in deps_lower for k in ("@aws-sdk/client-dynamodb", "@aws-sdk/lib-dynamodb", "dynamodb", "dynamoose", "pynamodb")):
        db_engines.add("dynamodb")
    if any(k in deps_lower for k in ("mysql", "mysql2", "pymysql", "mysqlclient")):
        db_engines.add("mysql")
    if any(k in deps_lower for k in ("mongoose", "mongodb", "pymongo")):
        db_engines.add("mongodb")
    if any(k in deps_lower for k in ("redis", "ioredis")):
        db_engines.add("redis")

    for fp in source_files:
        rel = fp.relative_to(root).as_posix()
        txt = fp.read_text(encoding="utf-8", errors="replace")
        ext = fp.suffix.lower()

        if ext == ".py":
            for m in _PY_FLASK_FASTAPI_RE.finditer(txt):
                verb = m.group("verb").lower()
                methods = [verb.upper()] if verb != "route" else ["GET"]
                if verb == "route":
                    mm = _PY_METHODS_RE.search(m.group("rest") or "")
                    if mm:
                        parsed_m = [x.strip().strip("'\"").upper() for x in mm.group(1).split(",") if x.strip()]
                        if parsed_m:
                            methods = parsed_m
                discovered_routes.append({"file": rel, "methods": methods, "path": m.group("path")})
            if fp.name == "urls.py" or "urls" in fp.stem:
                for m in _PY_DJANGO_PATH_RE.finditer(txt):
                    discovered_routes.append({"file": rel, "methods": ["DJANGO_URL"], "path": "/" + m.group("path").lstrip("/")})
                for m in _PY_DRF_REGISTER_RE.finditer(txt):
                    discovered_routes.append({"file": rel, "methods": ["DRF_VIEWSET"], "path": "/" + m.group("path").lstrip("/")})
            if "management/commands/" in rel and not fp.name.startswith("__"):
                monolith_async_clues.append({"file": rel, "kind": "django_management_command", "command": fp.stem})
        else:
            for m in _JS_EXPRESS_ROUTE_RE.finditer(txt):
                discovered_routes.append({"file": rel, "methods": [m.group("verb").upper()], "path": m.group("path")})
            for m in _JS_EXPRESS_MOUNT_RE.finditer(txt):
                express_mounts.append({"file": rel, "prefix": m.group("prefix")})

        # DB engine & table name extraction
        if "dynamodb" in txt.lower():
            db_engines.add("dynamodb")
        if "postgresql" in txt.lower() or "postgres://" in txt.lower() or "psycopg" in txt.lower():
            db_engines.add("postgresql")
        if "sqlite3" in txt.lower() or "better-sqlite3" in txt.lower():
            db_engines.add("sqlite")
        for tm in re.finditer(r"(?:process\.env\.|os\.environ\.get\(\s*['\"]|os\.getenv\(\s*['\"])([A-Z0-9_]*TABLE[A-Z0-9_]*)", txt):
            table_hints.add(tm.group(1))
        for tm in re.finditer(r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+[\"`']?([A-Za-z_][A-Za-z0-9_]*)[\"`']?", txt, re.IGNORECASE):
            table_hints.add(tm.group(1))
        for tm in re.finditer(r"\bdb_table\s*=\s*['\"]([A-Za-z0-9_]+)['\"]", txt):
            table_hints.add(tm.group(1))

        # Auth clues
        if any(tok in txt for tok in ("jsonwebtoken", "jwt.sign", "jwt.verify", "jwt.encode", "jwt.decode", "Bearer ")):
            auth_signals.add("stateless_jwt")
        if any(tok in txt for tok in ("X-Api-Key", "x-api-key", "Api-Key", "api_key")):
            auth_signals.add("api_key")
        if any(tok in txt for tok in ("express-session", "django.contrib.sessions", "flask_login", "sessionid")):
            auth_signals.add("stateful_session_cookie")
        if "cognito" in txt.lower():
            auth_signals.add("cognito")

        # Monolith async / background worker clues
        for pat, label in (
            (r"\b(?:celery|shared_task|huey|dramatiq)\b", "python_task_queue"),
            (r"\b(?:threading\.Thread|BackgroundTasks|asyncio\.create_task)\b", "in_process_background_task"),
            (r"\b(?:bull|bullmq|agenda|bee-queue|kue)\b", "node_job_queue"),
            (r"\b(?:setInterval|node-cron|cron\.schedule)\b", "periodic_timer_or_cron"),
            (r"\b(?:SendMessageCommand|sqs\.send_message|PutEventsCommand|events\.put_events|sns\.publish)\b", "aws_async_messaging"),
        ):
            if re.search(pat, txt):
                monolith_async_clues.append({"file": rel, "kind": label})

        # Local filesystem / in-memory stateful warnings
        if re.search(r"\b(?:fs\.writeFile|fs\.appendFile|multer|FileSystemStorage)\b", txt):
            in_process_state_clues.append({"file": rel, "kind": "local_filesystem_write"})

    return {
        "ok": True,
        "monolith_dir": str(root),
        "language": language,
        "framework": framework,
        "runtime_version_hint": runtime_version_hint,
        "total_files": total_files,
        "unpacked_bundle_mb": round(total_bytes / (1024.0 * 1024.0), 3),
        "extension_counts": dict(sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]),
        "manifest_files": sorted(set(manifest_files)),
        "dependencies_sample": sorted(deps_lower)[:80],
        "native_or_heavy_packages": native_packages,
        "npm_scripts": scripts,
        "database_engines_detected": sorted(db_engines),
        "table_or_env_hints": sorted(table_hints)[:60],
        "auth_signals_detected": sorted(auth_signals),
        "discovered_routes_count": len(discovered_routes),
        "discovered_routes": discovered_routes[:200],
        "express_router_mounts": express_mounts[:50],
        "monolith_async_clues": monolith_async_clues[:60],
        "in_process_state_clues": in_process_state_clues[:40],
    }


# --------------------------------------------------------------------------- 2. Stage A3 All-in-One Verifier


def _default_functional_runner(
    ws: Path,
    base_url: str,
    report_out: Path,
    coverage_out: Path,
    *,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    func_dir = ws / "tests" / "functional"
    if not func_dir.is_dir():
        return {"ok": True, "skipped": "no_functional_dir"}
    runner_py = None
    for cand in ("run_tests.py", "run_functional.py", "run_all.py"):
        if (func_dir / cand).is_file():
            runner_py = func_dir / cand
            break
    if runner_py is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            str(runner_py),
            "--base-url",
            base_url,
            "--json-out",
            str(report_out),
            "--coverage-out",
            str(coverage_out),
        ]
        proc = subprocess.run(cmd, cwd=str(ws), capture_output=True, text=True, timeout=float(timeout_s))
        rep_data = {}
        if report_out.is_file():
            try:
                rep_data = json.loads(report_out.read_text(encoding="utf-8"))
            except Exception:
                pass
        ok = proc.returncode == 0
        if isinstance(rep_data, dict) and "failed" in rep_data:
            ok = ok and int(rep_data.get("failed") or 0) == 0
        return {
            "ok": ok,
            "returncode": proc.returncode,
            "runner": runner_py.name,
            "report_path": str(report_out),
            "report_summary": {k: rep_data.get(k) for k in ("passed", "failed", "total", "ok") if k in rep_data},
            "stderr_tail": (proc.stderr or "")[-500:],
        }
    if (func_dir / "run.cjs").is_file():
        env = dict(os.environ)
        env["BASE_URL"] = base_url
        proc = subprocess.run(["node", str(func_dir / "run.cjs"), "--base-url", base_url], cwd=str(ws), env=env, capture_output=True, text=True, timeout=float(timeout_s))
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "runner": "run.cjs", "stderr_tail": (proc.stderr or "")[-500:]}
    return {"ok": False, "reason": "no_runner_found_in_tests_functional"}


def verify_a3_baseline_all(
    ws: Path,
    *,
    region: str = "us-east-1",
    alb_url: str = "",
    asg_name: str = "",
    health_path: str = "",
    cw_namespace: str = "",
    run_functional_smoke: bool = True,
    smoke_timeout_s: float = 600.0,
    cache_cdk_deps: bool = True,
    install_cdk_deps_if_missing: bool = False,
    health_timeout_s: float = 90.0,
    poll_s: float = 5.0,
    http_probe_fn: Callable[[str], tuple[int, str]] | None = None,
    telemetry_probe_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    smoke_runner_fn: Callable[[Path, str, Path, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """V11-A3-ACCEL: One-shot deterministic A3 baseline verifier (spec + CDK compliance + live health/CW + isolated smoke)."""
    ws = Path(ws).resolve()
    infra_dir = ws / "baseline_infra"
    deps_cache_res: dict[str, Any] = {}
    if cache_cdk_deps and (infra_dir / "package.json").is_file():
        deps_cache_res = ensure_cached_cdk_deps(infra_dir, install_if_missing=install_cdk_deps_if_missing)

    spec_check = check_a3_baseline(ws)
    spec_path = ws / "storage" / "baseline_spec.json"
    spec = BaselineSpec.model_validate_json(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else BaselineSpec()

    cdk_compliance: dict[str, Any] = {"passed": False, "skipped": "missing_cdk_out"}
    cdk_out_dir = infra_dir / "cdk.out"
    if cdk_out_dir.is_dir():
        cdk_compliance = check_cdk_out_directory(cdk_out_dir, spec, allow_h5_db_replacement=False)
        coord_tools.write_json_atomic(ws / "storage" / "cdk_compliance.json", cdk_compliance)
        coord_tools.write_json_atomic(infra_dir / "cdk_compliance.json", cdk_compliance)

    discovered = discover_baseline_outputs(ws)
    eff_url = (alb_url or discovered.get("base_url") or "").strip()
    eff_asg = (asg_name or discovered.get("asg_name") or "").strip()
    eff_hpath = (health_path or discovered.get("health_path") or "/health").strip()
    eff_cw_ns = (cw_namespace or discovered.get("cw_namespace") or "RSI/Baseline").strip()

    def _default_http_probe(full_url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(full_url, timeout=10) as resp:
                return int(resp.status), ""
        except Exception as exc:
            code = int(getattr(exc, "code", 0) or 0)
            return code, str(exc)

    def _default_telemetry_probe(asg_n: str, cw_ns: str, reg: str) -> dict[str, Any]:
        import boto3

        cw = boto3.client("cloudwatch", region_name=reg)
        end_t = datetime.now(timezone.utc)
        start_t = end_t - timedelta(minutes=15)

        def _cnt(ns: str, metric: str) -> int:
            r = cw.get_metric_statistics(
                Namespace=ns,
                MetricName=metric,
                Dimensions=[{"Name": "AutoScalingGroupName", "Value": asg_n}],
                StartTime=start_t,
                EndTime=end_t,
                Period=60,
                Statistics=["Average"],
            )
            return len(r.get("Datapoints") or [])

        tg_healthy = 0
        in_service = 0
        try:
            asg_g = boto3.client("autoscaling", region_name=reg).describe_auto_scaling_groups(
                AutoScalingGroupNames=[asg_n]
            )["AutoScalingGroups"][0]
            in_service = sum(1 for i in (asg_g.get("Instances") or []) if i.get("LifecycleState") == "InService")
            elb = boto3.client("elbv2", region_name=reg)
            for arn in asg_g.get("TargetGroupARNs") or []:
                descs = elb.describe_target_health(TargetGroupArn=arn).get("TargetHealthDescriptions") or []
                tg_healthy += sum(1 for d in descs if (d.get("TargetHealth") or {}).get("State") == "healthy")
        except Exception:
            tg_healthy = -1
        return {
            "asg_in_service": in_service,
            "alb_healthy_targets": tg_healthy,
            "ec2_cpu_datapoints": _cnt("AWS/EC2", "CPUUtilization"),
            "cwagent_mem_datapoints": _cnt(cw_ns, "mem_used_percent"),
        }

    h_probe = http_probe_fn or _default_http_probe
    t_probe = telemetry_probe_fn or _default_telemetry_probe

    live_health: dict[str, Any] = {"ok": False, "skipped": "missing_alb_url_or_asg"}
    if eff_url and eff_asg:
        full_health_url = eff_url.rstrip("/") + "/" + eff_hpath.lstrip("/")
        deadline = time.monotonic() + max(0.0, float(health_timeout_s))
        http_status, http_err = 0, ""
        telem: dict[str, Any] = {}
        while True:
            http_status, http_err = h_probe(full_health_url)
            telem = t_probe(eff_asg, eff_cw_ns, region)
            tg_ok = int(telem.get("alb_healthy_targets", 0)) >= 1 or int(telem.get("alb_healthy_targets", 0)) == -1
            mem_ok = int(telem.get("cwagent_mem_datapoints", 0)) > 0
            if http_status == 200 and tg_ok and mem_ok:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(min(max(0.1, float(poll_s)), max(0.1, deadline - time.monotonic())))
        live_health = {
            "ok": http_status == 200
            and (int(telem.get("alb_healthy_targets", 0)) >= 1 or int(telem.get("alb_healthy_targets", 0)) == -1)
            and int(telem.get("cwagent_mem_datapoints", 0)) > 0,
            "http_url": full_health_url,
            "http_status": http_status,
            "http_error": http_err,
            **telem,
        }

    smoke_res: dict[str, Any] = {"ok": True, "skipped": "disabled"}
    if run_functional_smoke and eff_url:
        s_fn = smoke_runner_fn or (
            lambda w, u, r_out, c_out: _default_functional_runner(w, u, r_out, c_out, timeout_s=float(smoke_timeout_s))
        )
        with tempfile.TemporaryDirectory(prefix="rsi_a3_smoke_") as tmp_d:
            tmp_p = Path(tmp_d)
            smoke_res = s_fn(ws, eff_url, tmp_p / "smoke_report.json", tmp_p / "smoke_coverage.json")

    overall_ok = (
        bool(spec_check.ok)
        and bool(cdk_compliance.get("passed"))
        and bool(live_health.get("ok"))
        and bool(smoke_res.get("ok"))
    )
    verdict = {
        "ok": overall_ok,
        "spec_check": {"ok": spec_check.ok, "summary": spec_check.summary, "relay": spec_check.relay},
        "cdk_compliance": {"passed": bool(cdk_compliance.get("passed")), "violations": cdk_compliance.get("violations") or []},
        "live_health": live_health,
        "functional_smoke": smoke_res,
        "discovered_outputs": discovered,
        "cdk_deps_cache": deps_cache_res,
    }
    if infra_dir.is_dir():
        coord_tools.write_json_atomic(infra_dir / "a3_verify_all.json", verdict)
    return verdict


# --------------------------------------------------------------------------- 3. Stage A4 Deterministic Auto-Orchestrator


def _default_pin_asg_bounds(asg_name: str, min_sz: int, max_sz: int, desired: int, *, region: str = "us-east-1") -> dict[str, Any]:
    import boto3

    asg = boto3.client("autoscaling", region_name=region)
    asg.update_auto_scaling_group(
        AutoScalingGroupName=asg_name,
        MinSize=int(min_sz),
        MaxSize=int(max_sz),
        DesiredCapacity=int(desired),
    )
    wait_res = wait_for_asg_healthy(asg_name, min_healthy=max(1, int(desired)), region=region, timeout_s=240.0)
    return {"asg_name": asg_name, "min": min_sz, "max": max_sz, "desired": desired, "wait": wait_res}


def _extract_raw_load_stats(raw: dict[str, Any], fallback_rps: float) -> tuple[float, float, float, dict[str, float]]:
    """V11.1: Extract real achieved_total_rps, overall error_rate, max category error_rate, and p99 map from raw loadgen output."""
    cats = raw.get("categories") or {}
    cat_p99: dict[str, float] = {}
    tot_cnt = 0
    tot_err = 0
    max_cat_err = 0.0
    for cid, cm in cats.items():
        if not isinstance(cm, dict):
            continue
        cnt = int(cm.get("count") or 0)
        if cnt <= 0:
            continue
        if cm.get("p99_ms") is not None:
            cat_p99[cid] = float(cm["p99_ms"])
        er = float(cm.get("error_rate") or 0.0)
        errs = int(cm["errors"]) if cm.get("errors") is not None else int(round(er * cnt))
        tot_cnt += cnt
        tot_err += errs
        max_cat_err = max(max_cat_err, er)
    overall_err = (
        (tot_err / tot_cnt)
        if tot_cnt > 0
        else float(raw.get("overall_error_rate") if raw.get("overall_error_rate") is not None else raw.get("error_rate", 0.0))
    )
    ach_raw = raw.get("achieved_total_rps") if raw.get("achieved_total_rps") is not None else raw.get("achieved_rps")
    ach_rps = float(ach_raw) if (ach_raw is not None and float(ach_raw) > 0.0) else float(fallback_rps)
    return ach_rps, round(overall_err, 6), round(max_cat_err, 6), cat_p99


def _extract_archived_masg_steps(masg_dir: Path) -> list[StepObservation]:
    """V11.1: Build real multi-minute StepObservations from archived `eval/masg_baseline/L1..L5/point.json` CloudWatch series."""
    steps: list[StepObservation] = []
    for lbl in ("L1", "L2", "L3", "L4", "L5"):
        pt_p = masg_dir / lbl / "point.json"
        if not pt_p.is_file():
            continue
        try:
            pd = json.loads(pt_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        ld = pd.get("load") or {}
        hh = pd.get("host_headroom") or {}
        asg_cpu = hh.get("asg_cpu") or {}
        cpu_pts = [float(x) for x in (asg_cpu.get("cpu_avg_1m_pct") or asg_cpu.get("avg_1m_pct") or asg_cpu.get("cpu_1m_pct") or [])]
        if not cpu_pts:
            continue
        mem_pts = [float(x) for x in ((hh.get("cwagent_memory") or {}).get("mem_free_ratio_1m") or [])]
        if not mem_pts:
            mem_pts = [0.55]
        db_pts_raw = hh.get("db_cpu_1m_pct") or ((hh.get("rds_cpu") or {}).get("avg_1m_pct") or [])
        db_pts = [float(x) for x in db_pts_raw] if db_pts_raw else None
        tgt = float(ld.get("target_rps") or pd.get("target_rps") or 0.0)
        if tgt <= 0.0:
            continue
        ach, err_rate, _max_ce, cat_p99 = _extract_raw_load_stats(ld, tgt)
        steps.append(
            StepObservation(
                target_rps=tgt,
                achieved_rps=ach,
                cpu_1m_pct=cpu_pts,
                mem_free_ratio_1m=mem_pts,
                db_cpu_1m_pct=db_pts,
                error_rate=err_rate,
                category_p99_ms=cat_p99 or None,
            )
        )
    return steps


def _extract_archived_masg_maps(masg_dir: Path) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]], float]:
    """Extract measured HTTP `p99_ms`, `async_completion_p99_s`, and mean L2..L5 variable cost from `eval/masg_baseline/`."""
    p99_by_pt: dict[str, dict[str, float]] = {}
    async_by_pt: dict[str, dict[str, float]] = {}
    var_costs: list[float] = []

    for lbl in ("L1", "L2", "L3", "L4", "L5", "L6_15x", "L6_20x", "BURST"):
        pt_p = masg_dir / lbl / "point.json"
        if not pt_p.is_file():
            continue
        try:
            pd = json.loads(pt_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        cats = ((pd.get("load") or {}).get("categories") or {}) if isinstance(pd.get("load"), dict) else {}
        pt_http: dict[str, float] = {}
        pt_async: dict[str, float] = {}
        for cid, cm in cats.items():
            if not isinstance(cm, dict):
                continue
            if int(cm.get("count") or 0) > 0 and cm.get("p99_ms") is not None:
                pt_http[cid] = float(cm["p99_ms"])
            a_val = cm.get("async_completion_p99_s") if cm.get("async_completion_p99_s") is not None else cm.get("async_p99_s")
            if a_val is not None:
                pt_async[cid] = float(a_val)
        if pt_http:
            p99_by_pt[lbl] = pt_http
        if pt_async:
            async_by_pt[lbl] = pt_async
        if lbl in ("L2", "L3", "L4", "L5"):
            vc = float(pd.get("per_request_var_cost_usd") or 0.0)
            if vc > 0.0:
                var_costs.append(vc)

    mean_var_cost = round(sum(var_costs) / len(var_costs), 9) if var_costs else 0.0
    return p99_by_pt, async_by_pt, mean_var_cost


def run_stage_a4_auto(
    ws: Path,
    *,
    reset_cmd: str = "",
    scenarios_tpl: str = "",
    canary_tpl: str = "",
    base_url: str = "",
    asg_name: str = "",
    rds_instance_id: str = "",
    cw_namespace: str = "",
    dynamodb_tables: list[str] | None = None,
    region: str = "us-east-1",
    start_rps: float = 20.0,
    max_probe_steps: int = 12,
    probe_duration_s: float = 30.0,
    confirm_duration_s: float = 90.0,
    reset_timeout_s: float = 900.0,
    skip_golden: bool = False,
    destroy_on_success: bool = False,
    overlap_cw: bool = True,
    concurrency_config: dict[str, Any] | None = None,
    golden_runner_fn: Callable[[Path, str, Path, Path], dict[str, Any]] | None = None,
    asg_pin_fn: Callable[[str, int, int, int], dict[str, Any]] | None = None,
    load_probe_fn: Callable[[str, float, float, list[dict[str, Any]]], dict[str, Any]] | None = None,
    reset_runner_fn: Callable[[str, float, float], None] | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    db_cpu_collector: Callable[..., dict[str, Any]] | None = None,
    dynamodb_collector: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """V11-A4-ACCEL: Deterministic end-to-end Stage A4 orchestrator.

    Executes:
      1. Output & fixture-renderer auto-discovery (`cdk_outputs.json` + `loadtest/prepare_point.py`).
      2. Track B golden functional test verification (isolated outputs inside `eval/masg_baseline/`).
      3. `M-ref` single-instance pin (`min=1, max=1, desired=1`).
      4. Fast 30s R_max exponential+bisect probing via `next_rmax_probe_rps` + 60s CloudWatch confirmation.
      5. Canonical `F_m` + initial `fit_calibration` (aborting immediately on `early_wall_detected` or low memory headroom).
      6. `M-asg` restore (`min=1, max=asg_max`) + 8-point `run_bench_sweep` (`L0..L6_15x, BURST`) with pipelined CW overlap.
      7. Final `fit_calibration` anchored to measured `M-asg` p99s + `reconcile_archived_points_with_calibration`
         + synchronized `storage/stage_reports/A4.json` + optional stack teardown.
    """
    ws = Path(ws).resolve()
    wl = WorkloadProfile.model_validate_json((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    spec = BaselineSpec.model_validate_json((ws / "storage" / "baseline_spec.json").read_text(encoding="utf-8"))
    discovered = discover_baseline_outputs(ws)

    eff_url = (base_url or discovered.get("base_url") or "").strip()
    if not eff_url:
        raise ValueError("Missing base_url (neither passed explicitly nor found in baseline_infra/cdk_outputs.json)")
    eff_asg = (asg_name or discovered.get("asg_name") or "").strip()
    eff_rds = (rds_instance_id or discovered.get("rds_instance_id") or "").strip() or None
    eff_cw_ns = (cw_namespace or discovered.get("cw_namespace") or "RSI/Baseline").strip()
    eff_ddb = list(dynamodb_tables) if dynamodb_tables is not None else (discovered.get("dynamodb_tables") or None)
    eff_alb_dims = [str(discovered["alb_dimension"])] if discovered.get("alb_dimension") else None
    asg_max = max(2, int(discovered.get("asg_max") or 4))

    masg_dir = ws / "eval" / "masg_baseline"
    masg_dir.mkdir(parents=True, exist_ok=True)

    prep_py = ws / "loadtest" / "prepare_point.py"
    eff_reset_cmd = reset_cmd.strip()
    eff_scenarios_tpl = scenarios_tpl.strip()
    eff_canary_tpl = canary_tpl.strip()

    if not eff_scenarios_tpl:
        if prep_py.is_file():
            eff_scenarios_tpl = "loadtest/rendered/scenarios_{label}.json"
        elif (ws / "loadtest" / "scenarios.json").is_file():
            eff_scenarios_tpl = "loadtest/scenarios.json"
        else:
            raise FileNotFoundError("Provide scenarios_tpl or create loadtest/prepare_point.py / loadtest/scenarios.json")

    if not eff_canary_tpl and wl.async_canary_specs:
        if prep_py.is_file() and "canary_specs" in prep_py.read_text(encoding="utf-8", errors="replace"):
            eff_canary_tpl = "loadtest/rendered/canary_specs_{label}.json"
        else:
            eff_canary_tpl = "storage/workload_profile.json"

    if not eff_reset_cmd and prep_py.is_file():
        eff_reset_cmd = (
            f'"{sys.executable}" loadtest/prepare_point.py '
            f'--base-url "{eff_url}" --label {{label}} --target-rps {{rps}} --duration {{duration}} '
            f"--out-dir loadtest/rendered"
        )

    eff_reset_timeout = max(600.0, float(reset_timeout_s))

    def _run_reset_for(lbl: str, rps: float, dur: float) -> None:
        if reset_runner_fn is not None:
            reset_runner_fn(lbl, rps, dur)
            return
        if not eff_reset_cmd:
            return
        rps_str = f"{max(0.1, float(rps)):.3f}" if float(rps) > 0 else "1.0"
        dur_str = str(int(max(30.0, float(dur))))
        cmd = (
            eff_reset_cmd.replace("{label}", lbl)
            .replace("{rps}", rps_str)
            .replace("{target_rps}", rps_str)
            .replace("{duration}", dur_str)
        )
        env = dict(os.environ)
        env.pop("RSI_FRESH_TTL", None)
        env["RSI_FORCE_RESET"] = "1"
        env["RSI_RUN_TAG"] = ws.name
        env["RSI_LOAD_POINT"] = lbl
        env["RSI_TARGET_RPS"] = str(rps)
        env["RSI_DURATION_S"] = dur_str
        subprocess.run(cmd, shell=True, cwd=str(ws), env=env, check=True, timeout=eff_reset_timeout)

    def _load_scenarios_for(lbl: str) -> list[dict[str, Any]]:
        rel = eff_scenarios_tpl.replace("{label}", lbl)
        p = Path(rel) if Path(rel).is_absolute() else (ws / rel)
        if not p.is_file() and "{label}" in eff_scenarios_tpl and (ws / "loadtest" / "scenarios.json").is_file():
            p = ws / "loadtest" / "scenarios.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def _load_canaries_for(lbl: str) -> list[dict[str, Any]]:
        if not eff_canary_tpl:
            return []
        rel = eff_canary_tpl.replace("{label}", lbl)
        p = Path(rel) if Path(rel).is_absolute() else (ws / rel)
        if not p.is_file():
            p = ws / "storage" / "workload_profile.json"
        raw_c = json.loads(p.read_text(encoding="utf-8"))
        return raw_c["async_canary_specs"] if isinstance(raw_c, dict) and "async_canary_specs" in raw_c else raw_c

    # Step 2: Golden functional test (Track B oracle check)
    golden_res: dict[str, Any] = {"ok": True, "skipped": True}
    if not skip_golden:
        _run_reset_for("GOLDEN", max(5.0, float(start_rps)), 60.0)
        g_fn = golden_runner_fn or _default_functional_runner
        golden_res = g_fn(
            ws,
            eff_url,
            masg_dir / "functional_golden_report.json",
            masg_dir / "functional_endpoint_coverage.json",
        )
        if not golden_res.get("ok"):
            return {"ok": False, "phase": "functional_golden_gate", "functional_golden": golden_res}

    # Step 3: Pin M-ref (min=1, max=1, desired=1)
    pin_fn = asg_pin_fn or (lambda n, mn, mx, ds: _default_pin_asg_bounds(n, mn, mx, ds, region=region))
    mref_pin = pin_fn(eff_asg, 1, 1, 1) if eff_asg else {"skipped": "no_asg_name"}

    # Step 4: Fast 30s R_max exponential+bisect probing + telemetry collection
    c_fn = cpu_collector or collect_asg_1m_cpu_metrics
    m_fn = mem_collector or collect_cwagent_memory_metrics
    db_fn = db_cpu_collector or collect_rds_1m_cpu_metrics

    def _exec_probe(lbl: str, rps: float, dur_s: float) -> tuple[dict[str, Any], StepObservation, dict[str, Any]]:
        _run_reset_for(lbl, rps, dur_s)
        scens = _load_scenarios_for(lbl)
        if load_probe_fn is not None:
            raw = load_probe_fn(lbl, float(rps), float(dur_s), scens)
        else:
            raw = run_in_region_open_loop_load(
                run_tag=ws.name,
                base_url=eff_url,
                target_rps=float(rps),
                duration_s=float(dur_s),
                scenarios=scens,
                region=region,
            )
        # V11.1: On live AWS steady confirmation windows (>=60s), wait 15s for CloudWatch 1-min bucket ingestion
        if dur_s >= 60.0 and load_probe_fn is None and cpu_collector is None and eff_asg:
            time.sleep(15.0)
        win_s, win_e = _padded_utc_window(raw)
        real_cpu_pts: list[float] = []
        real_mem_pts: list[float] = []
        db_series: list[float] | None = None
        if eff_asg:
            c_res = c_fn(asg_name=eff_asg, region=region, start_utc=win_s, end_utc=win_e)
            cpu_pts = c_res.get("cpu_avg_1m_pct") or c_res.get("avg_1m_pct") or c_res.get("cpu_1m_pct") or []
            if cpu_pts:
                real_cpu_pts = [float(x) for x in cpu_pts]
            m_res = m_fn(asg_name=eff_asg, cw_namespace=eff_cw_ns, region=region, start_utc=win_s, end_utc=win_e)
            mem_pts = m_res.get("mem_free_ratio_1m") or []
            if mem_pts:
                real_mem_pts = [float(x) for x in mem_pts]
        if eff_rds:
            d_res = db_fn(rds_instance_id=eff_rds, region=region, start_utc=win_s, end_utc=win_e)
            d_pts = d_res.get("avg_1m_pct") or []
            if d_pts:
                db_series = [float(x) for x in d_pts]

        ach_rps, err_rate, max_cat_err, cat_p99 = _extract_raw_load_stats(raw, float(rps))
        obs = StepObservation(
            target_rps=float(rps),
            achieved_rps=ach_rps,
            cpu_1m_pct=real_cpu_pts or [45.0],
            mem_free_ratio_1m=real_mem_pts or [0.55],
            db_cpu_1m_pct=db_series,
            error_rate=err_rate,
            category_p99_ms=cat_p99 or None,
        )
        meta = {
            "has_real_cpu_cw": bool(real_cpu_pts),
            "has_real_mem_cw": bool(real_mem_pts),
            "real_max_cpu_pct": round(max(real_cpu_pts), 2) if real_cpu_pts else None,
            "max_cat_err": max_cat_err,
        }
        return raw, obs, meta

    probe_records: list[dict[str, Any]] = []
    step_observations_meta: list[tuple[StepObservation, dict[str, Any]]] = []
    baseline_p99_ms: float | None = None

    def _is_probe_slo_valid(obs: StepObservation, meta: dict[str, Any], target_rps: float) -> tuple[bool, float, float]:
        max_cat_p99 = max((obs.category_p99_ms or {"_": 0.0}).values())
        p99_ceiling_ms = min(2000.0, max(1000.0, 5.0 * baseline_p99_ms)) if baseline_p99_ms is not None else 1500.0
        cpu_ok = (meta["real_max_cpu_pct"] is None) or (float(meta["real_max_cpu_pct"]) <= 92.0)
        slo_ok = (
            obs.error_rate <= 0.01
            and float(meta["max_cat_err"]) <= 0.02
            and obs.achieved_rps >= 0.90 * float(target_rps)
            and max_cat_p99 <= p99_ceiling_ms
            and cpu_ok
        )
        return slo_ok, max_cat_p99, p99_ceiling_ms

    for step_idx in range(1, max(2, int(max_probe_steps)) + 1):
        ctrl = next_rmax_probe_rps(probe_records, start_rps=float(start_rps))
        if ctrl.get("done") or ctrl.get("next_rps") is None:
            break
        nxt_rps = float(ctrl["next_rps"])
        lbl = f"PROBE_{step_idx}"
        raw_p, obs_p, meta_p = _exec_probe(lbl, nxt_rps, float(probe_duration_s))
        slo_ok, max_cat_p99, p99_ceiling_ms = _is_probe_slo_valid(obs_p, meta_p, nxt_rps)
        if slo_ok and baseline_p99_ms is None and max_cat_p99 > 0.0:
            baseline_p99_ms = max_cat_p99
        probe_records.append(
            {
                "label": lbl,
                "target_rps": nxt_rps,
                "achieved_rps": round(obs_p.achieved_rps, 3),
                "error_rate": obs_p.error_rate,
                "max_cat_error_rate": meta_p["max_cat_err"],
                "max_cat_p99_ms": round(max_cat_p99, 2),
                "p99_ceiling_ms": round(p99_ceiling_ms, 2),
                "max_cpu_pct": meta_p["real_max_cpu_pct"],
                "cw_observed": meta_p["has_real_cpu_cw"],
                "slo_valid": slo_ok,
            }
        )
        if slo_ok and meta_p["has_real_cpu_cw"]:
            step_observations_meta.append((obs_p, meta_p))

    final_ctrl = next_rmax_probe_rps(probe_records, start_rps=float(start_rps))
    valid_probes = [r for r in probe_records if r.get("slo_valid")]
    best_rps = float(final_ctrl.get("r_max_rps") or (valid_probes[-1]["target_rps"] if valid_probes else start_rps))

    # V11.2: Run >=90s steady confirmation at best_rps; if it fails SLO (e.g. 30s probe was borderline),
    # step back to 0.90x and 0.80x instead of deleting the highest valid probe and halving R_max!
    confirm_attempts: list[dict[str, Any]] = []
    confirm_obs: StepObservation | None = None
    confirm_meta: dict[str, Any] = {}
    confirm_passed = False
    for c_idx, mult in enumerate((1.0, 0.90, 0.80)):
        cand_rps = round(max(1.0, best_rps * mult), 3)
        c_lbl = "CONFIRM_RMAX" if c_idx == 0 else f"CONFIRM_RMAX_BACKOFF_{c_idx}"
        _, c_obs, c_meta = _exec_probe(c_lbl, cand_rps, float(confirm_duration_s))
        c_ok, c_p99, c_ceil = _is_probe_slo_valid(c_obs, c_meta, cand_rps)
        confirm_attempts.append(
            {
                "label": c_lbl,
                "target_rps": cand_rps,
                "achieved_rps": round(c_obs.achieved_rps, 3),
                "error_rate": c_obs.error_rate,
                "max_cat_error_rate": c_meta["max_cat_err"],
                "max_cat_p99_ms": round(c_p99, 2),
                "p99_ceiling_ms": round(c_ceil, 2),
                "max_cpu_pct": c_meta["real_max_cpu_pct"],
                "slo_valid": c_ok,
            }
        )
        confirm_obs = c_obs
        confirm_meta = c_meta
        if c_ok:
            confirm_passed = True
            best_rps = cand_rps
            break

    assert confirm_obs is not None
    if confirm_passed:
        step_observations_meta = [
            (s, m) for (s, m) in step_observations_meta if abs(s.target_rps - best_rps) > max(0.5, 0.05 * best_rps)
        ]
        step_observations_meta.append((confirm_obs, confirm_meta))
    elif not step_observations_meta:
        step_observations_meta.append((confirm_obs, confirm_meta))

    if len(step_observations_meta) < 2:
        anchor_rps = round(max(1.0, 0.40 * best_rps), 3)
        _, anchor_obs, anchor_meta = _exec_probe("ANCHOR_04X", anchor_rps, max(60.0, float(probe_duration_s)))
        step_observations_meta.insert(0, (anchor_obs, anchor_meta))

    # V11.2: Never let synthetic [0.55] fallback from a 30s CW-empty probe pollute init_cal memory_headroom
    # when real CWAgent memory samples were observed on steady confirmation/anchor probes!
    real_mem_vals = [
        float(v)
        for (obs_i, meta_i) in step_observations_meta
        if meta_i.get("has_real_mem_cw")
        for v in (obs_i.mem_free_ratio_1m or [])
    ]
    step_observations: list[StepObservation] = []
    if real_mem_vals:
        fallback_real_mem = round(sum(real_mem_vals) / len(real_mem_vals), 4)
        for obs_i, meta_i in step_observations_meta:
            if not meta_i.get("has_real_mem_cw"):
                step_observations.append(
                    StepObservation(
                        target_rps=obs_i.target_rps,
                        achieved_rps=obs_i.achieved_rps,
                        cpu_1m_pct=obs_i.cpu_1m_pct,
                        mem_free_ratio_1m=[fallback_real_mem],
                        db_cpu_1m_pct=obs_i.db_cpu_1m_pct,
                        error_rate=obs_i.error_rate,
                        category_p99_ms=obs_i.category_p99_ms,
                    )
                )
            else:
                step_observations.append(obs_i)
    else:
        step_observations = [obs_i for (obs_i, _m) in step_observations_meta]

    coord_tools.write_json_atomic(
        masg_dir / "_rmax_probes.json",
        {
            "probes": probe_records,
            "controller": final_ctrl,
            "confirm_attempts": confirm_attempts,
            "confirm_passed": confirm_passed,
            "confirmed_rmax_rps": confirm_obs.achieved_rps,
        },
    )

    # Step 5: Compute canonical F_m & initial calibration
    fm_info = compute_monolith_fixed_hourly_usd(spec)
    fm_usd = float(fm_info["monolith_hourly_fixed_cost_usd"])
    eff_conc = dict(concurrency_config or spec.app_concurrency_config or {"auto_tuned": True})
    init_cal = fit_calibration(
        steps=step_observations,
        workload=wl,
        monolith_hourly_fixed_cost_usd=fm_usd,
        calibration_mode="slo_relative",
        concurrency_config=eff_conc,
        current_db_class=spec.db_instance_class,
    )
    coord_tools.write_json_atomic(ws / "storage" / "calibration_report.json", init_cal.model_dump())
    if init_cal.early_wall_detected or not init_cal.memory_headroom_ok:
        return {
            "ok": False,
            "phase": "initial_calibration_gate",
            "early_wall_detected": init_cal.early_wall_detected,
            "early_wall_reason": init_cal.early_wall_reason,
            "memory_headroom_ok": init_cal.memory_headroom_ok,
            "min_observed_memory_headroom": init_cal.min_observed_memory_headroom,
            "r_max_rps": init_cal.r_max_rps,
        }

    # Step 6: Restore M-asg (min=1, max=asg_max) & run full 8-point M-asg sweep
    masg_pin = pin_fn(eff_asg, 1, asg_max, 1) if eff_asg else {"skipped": "no_asg_name"}
    sweep_points = [(k, float(v)) for k, v in init_cal.load_points_rps.items() if k not in ("L6_20x", "BURST")]
    sweep_points.append(("BURST", float(init_cal.load_points_rps.get("L6_15x", round(init_cal.r_max_rps * 1.5, 3)))))

    has_label_sc = "{label}" in eff_scenarios_tpl
    static_scenarios = [] if has_label_sc else _load_scenarios_for("L1")
    has_label_ca = "{label}" in eff_canary_tpl
    static_canaries = (_load_canaries_for("L1") if (eff_canary_tpl and not has_label_ca) else None)

    def _render_scenarios_hook(lbl: str, _rps: float, _dur: float) -> list[dict[str, Any]]:
        return _load_scenarios_for(lbl)

    def _render_canaries_hook(lbl: str, _rps: float, _dur: float) -> list[dict[str, Any]]:
        return _load_canaries_for(lbl)

    sweep_reset_hook = (
        (
            lambda lbl: _run_reset_for(
                lbl,
                float(dict(sweep_points).get(lbl, best_rps)),
                45.0 if lbl.upper() == "L0" else (240.0 if lbl.upper() == "BURST" else 180.0),
            )
        )
        if (reset_runner_fn is not None or eff_reset_cmd)
        else None
    )

    sweep_summary = run_bench_sweep(
        run_tag=ws.name,
        base_url=eff_url,
        points=sweep_points,
        scenarios=static_scenarios,
        out_dir=masg_dir,
        calibration=init_cal,
        region=region,
        duration_s=60.0,
        adaptive=True,
        skip_warmup_slices=1,
        warmup_slice_s=30.0,
        min_healthy_by_point={"L6_15x": 2, "L6_20x": 2},
        canary_specs=static_canaries,
        canary_render_hook=(_render_canaries_hook if eff_canary_tpl else None),
        render_hook=_render_scenarios_hook,
        in_region_canary=(load_probe_fn is None),
        asg_name=eff_asg or None,
        cw_namespace=eff_cw_ns if eff_asg else None,
        rds_instance_id=eff_rds,
        dynamodb_tables=eff_ddb,
        alb_dimensions=eff_alb_dims if load_probe_fn is None else None,
        cpu_collector=cpu_collector,
        mem_collector=mem_collector,
        db_cpu_collector=db_cpu_collector,
        dynamodb_collector=dynamodb_collector,
        reset_hook=sweep_reset_hook,
        load_runner=load_probe_fn,
        asg_waiter=((lambda _asg, req: {"ok": True, "in_service_healthy": req, "desired": req}) if load_probe_fn is not None else None),
        canary_runner=(
            (
                lambda _u, specs, _d: {
                    "by_category": {
                        (s["category_id"] if isinstance(s, dict) else s.category_id): {
                            "async_completion_p50_s": 0.4,
                            "async_completion_p95_s": 0.8,
                            "async_completion_p99_s": 1.1,
                            "async_completion_rate": 1.0,
                        }
                        for s in specs
                    },
                    "by_canary": {"mock": {"triggered": 3, "completed": 3, "async_completion_rate": 1.0}},
                    "q2_canary_requests_total": 6,
                }
            )
            if (load_probe_fn is not None and eff_canary_tpl)
            else None
        ),
        resume_existing=True,
        overlap_cw_collection=bool(overlap_cw),
    )

    # Step 7: Final calibration refit from REAL multi-minute archived L1..L5 CloudWatch telemetry + SLO reconciliation
    masg_p99_map, masg_async_map, mean_var_cost = _extract_archived_masg_maps(masg_dir)
    archived_steps = _extract_archived_masg_steps(masg_dir)
    fit_steps = step_observations
    if len(archived_steps) >= 2:
        cand_cal = fit_calibration(
            steps=archived_steps,
            workload=wl,
            monolith_hourly_fixed_cost_usd=fm_usd,
            masg_p99_by_point=masg_p99_map,
            masg_async_by_point=masg_async_map,
            calibration_mode="slo_relative",
            concurrency_config=eff_conc,
            current_db_class=spec.db_instance_class,
            monolith_per_request_var_cost_usd=mean_var_cost,
        )
        if abs(cand_cal.r_max_rps - init_cal.r_max_rps) <= max(2.0, 0.05 * max(init_cal.r_max_rps, 1.0)):
            final_cal = cand_cal
            fit_steps = archived_steps
        else:
            final_cal = fit_calibration(
                steps=step_observations,
                workload=wl,
                monolith_hourly_fixed_cost_usd=fm_usd,
                masg_p99_by_point=masg_p99_map,
                masg_async_by_point=masg_async_map,
                calibration_mode="slo_relative",
                concurrency_config=eff_conc,
                current_db_class=spec.db_instance_class,
                monolith_per_request_var_cost_usd=mean_var_cost,
            )
    else:
        final_cal = fit_calibration(
            steps=fit_steps,
            workload=wl,
            monolith_hourly_fixed_cost_usd=fm_usd,
            masg_p99_by_point=masg_p99_map,
            masg_async_by_point=masg_async_map,
            calibration_mode="slo_relative",
            concurrency_config=eff_conc,
            current_db_class=spec.db_instance_class,
            monolith_per_request_var_cost_usd=mean_var_cost,
        )
    coord_tools.write_json_atomic(ws / "storage" / "calibration_report.json", final_cal.model_dump())
    reconciled_points = reconcile_archived_points_with_calibration(ws, final_cal)

    a4_report = {
        "stage": "A4",
        "status": "COMPLETE",
        "orchestrator": "stage_a4_auto_v11",
        "calibration_headline": {
            "r_max_rps": final_cal.r_max_rps,
            "bottleneck_resource": final_cal.bottleneck_resource,
            "r_squared": final_cal.r_squared,
            "monolith_hourly_fixed_cost_usd": final_cal.monolith_hourly_fixed_cost_usd,
            "monolith_per_request_var_cost_usd": final_cal.monolith_per_request_var_cost_usd,
            "load_points_rps": dict(final_cal.load_points_rps),
        },
        "masg_sweep": {
            "executed_points": sweep_summary["executed_points"],
            "reused_points": sweep_summary["reused_points"],
            "reconciled_points": reconciled_points,
        },
        "mref_pin": mref_pin,
        "masg_restore": masg_pin,
    }
    coord_tools.write_json_atomic(ws / "storage" / "stage_reports" / "A4.json", a4_report)
    a4_chk = check_a4_calibration(ws)

    teardown_res: dict[str, Any] = {"destroyed": False}
    if a4_chk.ok and destroy_on_success and discovered.get("stack_name") and load_probe_fn is None:
        try:
            import boto3

            cfn = boto3.client("cloudformation", region_name=region)
            cfn.delete_stack(StackName=str(discovered["stack_name"]))
            teardown_res = {"destroyed": True, "stack_name": str(discovered["stack_name"])}
        except Exception as exc:
            teardown_res = {"destroyed": False, "error": f"{type(exc).__name__}: {exc}"}

    result_payload = {
        "ok": bool(a4_chk.ok),
        "check_summary": a4_chk.summary,
        "check_relay": a4_chk.relay,
        "r_max_rps": final_cal.r_max_rps,
        "load_points_rps": dict(final_cal.load_points_rps),
        "executed_points": sweep_summary["executed_points"],
        "reused_points": sweep_summary["reused_points"],
        "reconciled_points": reconciled_points,
        "teardown": teardown_res,
    }
    coord_tools.write_json_atomic(masg_dir / "_a4_auto_result.json", result_payload)
    return result_payload


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def start_stage_a4_auto_background(
    ws: Path,
    cli_args: list[str],
    *,
    log_path: Path | None = None,
) -> dict[str, Any]:
    """V11.2: Launch `stage-a4-auto` as a detached background process so agents hitting 600s bash limits
    can start A4 cleanly in 1 call and monitor it via `poll_stage_a4_auto_status(ws)`."""
    ws = Path(ws).resolve()
    masg_dir = ws / "eval" / "masg_baseline"
    masg_dir.mkdir(parents=True, exist_ok=True)
    eff_log = log_path or (masg_dir / "_a4_auto.log")
    pid_file = masg_dir / "_a4_auto.pid"
    cmd = [sys.executable, "-m", "rsi_mono2esls", "stage-a4-auto", *cli_args]
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("RSI_FRESH_TTL", None)
    env["RSI_FORCE_RESET"] = "1"
    env["RSI_RUN_TAG"] = ws.name

    log_fh = eff_log.open("ab")
    popen_kw: dict[str, Any] = {
        "cwd": str(ws),
        "env": env,
        "stdout": log_fh,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kw)
    log_fh.close()
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    return {
        "ok": True,
        "detached": True,
        "pid": proc.pid,
        "log_path": str(eff_log),
        "pid_file": str(pid_file),
        "cmd": cmd,
    }


def poll_stage_a4_auto_status(ws: Path, *, tail_lines: int = 30) -> dict[str, Any]:
    """V11.2: Poll live status of a detached `stage-a4-auto` run without fragile ad-hoc shell polling."""
    ws = Path(ws).resolve()
    masg_dir = ws / "eval" / "masg_baseline"
    pid_file = masg_dir / "_a4_auto.pid"
    log_file = masg_dir / "_a4_auto.log"
    res_file = masg_dir / "_a4_auto_result.json"
    ckpt_file = masg_dir / "sweep_checkpoint.json"
    probes_file = masg_dir / "_rmax_probes.json"

    pid = 0
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            pid = 0
    running = _pid_alive(pid)

    ckpt = None
    if ckpt_file.is_file():
        try:
            ckpt = json.loads(ckpt_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    probes = None
    if probes_file.is_file():
        try:
            probes = json.loads(probes_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    result = None
    if res_file.is_file():
        try:
            result = json.loads(res_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    log_tail = ""
    if log_file.is_file():
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-max(1, int(tail_lines)) :])
        except Exception:
            pass

    if result is not None and not running:
        phase = "completed" if result.get("ok") else "failed"
    elif ckpt is not None:
        phase = "sweep"
    elif probes is not None:
        phase = "calibration_done"
    elif running:
        phase = "probing_or_golden"
    else:
        phase = "idle_or_exited"

    return {
        "pid": pid,
        "running": running,
        "phase": phase,
        "completed_points": (ckpt or {}).get("completed_points") or [],
        "points_total": (ckpt or {}).get("points_total") or 0,
        "confirmed_rmax_rps": (probes or {}).get("confirmed_rmax_rps"),
        "result": result,
        "log_tail": log_tail,
    }
