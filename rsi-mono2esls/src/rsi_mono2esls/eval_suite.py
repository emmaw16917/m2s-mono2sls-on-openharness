"""V9-OPT-1: Export and import frozen, reusable Stage A evaluation suites (`eval-suites/<app>/`)."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from rsi_mono2esls.coord.checks import (
    check_a1_profile,
    check_a2_workload,
    check_a3_baseline,
    check_a4_calibration,
)
from rsi_mono2esls.schemas import CalibrationReport, MonolithProfile, WorkloadProfile

FROZEN_STORAGE_JSONS = (
    "storage/monolith_profile.json",
    "storage/workload_profile.json",
    "storage/calibration_report.json",
    "storage/baseline_spec.json",
)
FROZEN_STAGE_REPORTS = (
    "storage/stage_reports/A1.json",
    "storage/stage_reports/A2.json",
    "storage/stage_reports/A3.json",
    "storage/stage_reports/A4.json",
)
FROZEN_DIRS = (
    "tests/functional",
    "loadtest",
    "seed_data",
    "eval/masg_baseline",
)
EXCLUDE_DIR_NAMES = {"rendered", "__pycache__", "node_modules", ".pytest_cache", "tmp"}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".pid", ".err", ".tmp")
MANIFEST_NAME = "suite_manifest.json"
STAGE_A_TASKS = ("A1", "A2", "A3", "A4")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ignore_copy(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in EXCLUDE_DIR_NAMES:
            ignored.add(name)
        elif any(name.endswith(sfx) for sfx in EXCLUDE_SUFFIXES):
            ignored.add(name)
    return ignored


def _copy_tree_clean(src: Path, dst: Path) -> int:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, ignore=_ignore_copy)
    return sum(1 for p in dst.rglob("*") if p.is_file())


def validate_stage_a_for_freeze(ws: Path) -> dict[str, Any]:
    """Run deterministic Stage A checks before freezing a workspace into a reusable eval suite."""
    ws = Path(ws).resolve()
    checks = [
        check_a1_profile(ws),
        check_a2_workload(ws),
        check_a3_baseline(ws),
        check_a4_calibration(ws),
    ]
    failed = [c for c in checks if not c.ok]
    if failed:
        msgs = "; ".join(f"{c.name}: {c.summary}" for c in failed)
        raise ValueError(f"Cannot freeze eval suite; Stage A checks failed: {msgs}")
    return {c.name: c.summary for c in checks}


_LIVE_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}")
_LIVE_AWS_ENDPOINT_RE = re.compile(
    r"https?://[A-Za-z0-9._-]+(?:\.elb\.amazonaws\.com|\.execute-api\.[a-z0-9-]+\.amazonaws\.com|\.lambda-url\.[a-z0-9-]+\.on\.aws)(?::\d+)?(?:/[^\s\"'`<>)]*)?",
    re.IGNORECASE,
)
_ARN_ACCOUNT_RE = re.compile(r"(arn:aws:[a-z0-9-]+:[a-z0-9-]*:)((?!0{12}|123456789012)\d{12})(:)")


def sanitize_suite_directory(suite_dir: Path) -> dict[str, int]:
    """V11: Deterministically scrub live JWT tokens, ephemeral ELB/APIGW URLs, and AWS account IDs
    from frozen suite artifacts (seed_data/, loadtest/, tests/functional/, storage/) before hashing.
    """
    counts = {"jwt_redacted": 0, "urls_redacted": 0, "accounts_redacted": 0, "files_updated": 0}
    text_exts = {".json", ".py", ".js", ".cjs", ".mjs", ".ts", ".sh", ".cmd", ".md", ".yaml", ".yml", ".sql"}
    for sub in ("seed_data", "loadtest", "tests", "storage"):
        root = suite_dir / sub
        if not root.is_dir():
            continue
        for fp in sorted(root.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in text_exts:
                continue
            try:
                orig = fp.read_text(encoding="utf-8")
            except Exception:
                continue
            updated = orig
            updated, n_jwt = _LIVE_JWT_RE.subn("<REDACTED_JWT_REFRESH_AT_RUNTIME>", updated)
            updated, n_url = _LIVE_AWS_ENDPOINT_RE.subn("http://example.invalid", updated)
            updated, n_arn = _ARN_ACCOUNT_RE.subn(r"\g<1>000000000000\g<3>", updated)
            if updated != orig:
                fp.write_text(updated, encoding="utf-8")
                counts["jwt_redacted"] += n_jwt
                counts["urls_redacted"] += n_url
                counts["accounts_redacted"] += n_arn
                counts["files_updated"] += 1
    return counts


def verify_suite_sanitized(suite_dir: Path) -> list[str]:
    """Return list of residual sensitive-token violations across seed_data/, loadtest/, tests/, storage/."""
    leaks: list[str] = []
    text_exts = {".json", ".py", ".js", ".cjs", ".mjs", ".ts", ".sh", ".cmd"}
    for sub in ("seed_data", "loadtest", "tests", "storage"):
        root = suite_dir / sub
        if not root.is_dir():
            continue
        for fp in sorted(root.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in text_exts:
                continue
            try:
                txt = fp.read_text(encoding="utf-8")
            except Exception:
                continue
            rel = fp.relative_to(suite_dir).as_posix()
            if _LIVE_JWT_RE.search(txt):
                leaks.append(f"{rel}:live_jwt")
            if _LIVE_AWS_ENDPOINT_RE.search(txt):
                leaks.append(f"{rel}:live_aws_url")
            if _ARN_ACCOUNT_RE.search(txt):
                leaks.append(f"{rel}:aws_account_arn")
    return leaks


def export_eval_suite(
    ws: Path | str,
    out_dir: Path | str,
    *,
    suite_id: str | None = None,
    skip_checks: bool = False,
    async_eval_mode: str | None = None,
    auto_sanitize: bool = True,
) -> dict[str, Any]:
    """Freeze Stage A artifacts from ``ws`` into a clean, reusable directory with SHA-256 manifest."""
    src_ws = Path(ws).resolve()
    dst = Path(out_dir).resolve()

    check_summaries = {} if skip_checks else validate_stage_a_for_freeze(src_ws)

    if dst.exists() and any(dst.iterdir()):
        raise FileExistsError(f"Target suite directory is not empty: {dst}")
    dst.mkdir(parents=True, exist_ok=True)

    copied_files: dict[str, str] = {}
    for rel in FROZEN_STORAGE_JSONS + FROZEN_STAGE_REPORTS:
        src_file = src_ws / rel
        if src_file.is_file():
            dst_file = dst / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            copied_files[rel] = _sha256_file(dst_file)

    dir_file_counts: dict[str, int] = {}
    for rel_dir in FROZEN_DIRS:
        src_dir = src_ws / rel_dir
        if src_dir.is_dir():
            dir_file_counts[rel_dir] = _copy_tree_clean(src_dir, dst / rel_dir)

    # V11: Auto-backfill missing sweep_summary.json when masg_baseline has archived point.json files
    masg_dir = dst / "eval" / "masg_baseline"
    if masg_dir.is_dir():
        pt_names = sorted(p.name for p in masg_dir.iterdir() if p.is_dir() and (p / "point.json").is_file())
        summ_p = masg_dir / "sweep_summary.json"
        if pt_names and not summ_p.is_file():
            pts_payload = {}
            for lbl in pt_names:
                try:
                    pts_payload[lbl] = json.loads((masg_dir / lbl / "point.json").read_text(encoding="utf-8"))
                except Exception:
                    pass
            summ_p.write_text(
                json.dumps(
                    {
                        "run_tag": src_ws.name,
                        "points_total": len(pt_names),
                        "executed_points": pt_names,
                        "reused_points": [],
                        "results": pts_payload,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            dir_file_counts["eval/masg_baseline"] = sum(1 for p in masg_dir.rglob("*") if p.is_file())

    sanitization_stats: dict[str, int] = {}
    if auto_sanitize:
        sanitization_stats = sanitize_suite_directory(dst)
        # Recompute SHA-256 of any sanitized storage/stage_report JSONs!
        for rel in list(copied_files.keys()):
            fp = dst / rel
            if fp.is_file():
                copied_files[rel] = _sha256_file(fp)
    if not skip_checks:
        leaks = verify_suite_sanitized(dst)
        if leaks:
            raise ValueError(f"[V11-FREEZE-SANITIZE] Unsanitized live credentials/endpoints in suite: {leaks[:10]}")
        func_dst = dst / "tests" / "functional"
        if func_dst.is_dir() and any(func_dst.iterdir()):
            if not any((func_dst / rn).is_file() for rn in ("run_tests.py", "run_functional.py", "run.cjs")):
                raise ValueError(
                    "[V11-FREEZE-FUNC] tests/functional/ lacks standard entrypoint (run_tests.py / run_functional.py / run.cjs)"
                )

    mp = MonolithProfile.model_validate_json((dst / "storage" / "monolith_profile.json").read_text(encoding="utf-8"))
    wp = WorkloadProfile.model_validate_json((dst / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    cal = CalibrationReport.model_validate_json((dst / "storage" / "calibration_report.json").read_text(encoding="utf-8"))

    # V10.5: Prevent silently freezing a stale/partial A4.json report that disagrees with calibration_report.json
    a4_path = dst / "storage" / "stage_reports" / "A4.json"
    if not skip_checks and a4_path.is_file():
        try:
            a4_raw = json.loads(a4_path.read_text(encoding="utf-8"))
            if isinstance(a4_raw, dict):
                a4_status = str(a4_raw.get("status") or "").strip().lower()
                if a4_status in ("partial", "failed", "blocked"):
                    raise ValueError(
                        f"[V10.5-FREEZE] Cannot freeze eval suite with A4.json status={a4_raw.get('status')!r}; "
                        "update storage/stage_reports/A4.json after completing Stage A (or pass skip_checks=True)."
                    )
                hl = a4_raw.get("calibration_headline") or {}
                hl_rmax = hl.get("r_max_rps") if isinstance(hl, dict) else None
                if hl_rmax is not None and cal.r_max_rps > 0:
                    rel_diff = abs(float(hl_rmax) - float(cal.r_max_rps)) / float(cal.r_max_rps)
                    if rel_diff > 0.01:
                        raise ValueError(
                            f"[V10.5-FREEZE] A4.json r_max_rps={hl_rmax} disagrees with calibration_report.json "
                            f"r_max_rps={cal.r_max_rps} (diff={rel_diff*100:.1f}% > 1%). Sync A4.json before freezing."
                        )
                # V11: Also check load_points_rps inside A4.json (headline or deliverables) against calibration_report.json
                hl_pts = hl.get("load_points_rps") if isinstance(hl, dict) else None
                if not isinstance(hl_pts, dict):
                    deliv = a4_raw.get("deliverables")
                    if isinstance(deliv, dict) and isinstance(deliv.get("storage/calibration_report.json"), dict):
                        hl_pts = deliv["storage/calibration_report.json"].get("load_points_rps")
                if isinstance(hl_pts, dict):
                    pt_diffs: list[str] = []
                    for pk in ("L1", "L2", "L3", "L4", "L5"):
                        if pk in hl_pts and pk in cal.load_points_rps:
                            v_a4 = float(hl_pts[pk])
                            v_cal = float(cal.load_points_rps[pk])
                            if abs(v_a4 - v_cal) > max(0.25, 0.02 * max(v_cal, 1.0)):
                                pt_diffs.append(f"{pk}:A4={v_a4}!=cal={v_cal}")
                    if pt_diffs:
                        raise ValueError(
                            f"[V11-FREEZE-SYNC] A4.json load_points_rps disagrees with calibration_report.json: {pt_diffs}"
                        )
        except json.JSONDecodeError:
            pass

    archived_pts = (
        sorted(p.name for p in masg_dir.iterdir() if p.is_dir() and (p / "point.json").is_file())
        if masg_dir.is_dir()
        else []
    )

    if not skip_checks and cal.bottleneck_resource == "cpu" and "L6_15x" in archived_pts:
        try:
            l6_pd = json.loads((masg_dir / "L6_15x" / "point.json").read_text(encoding="utf-8"))
            l6_sr = l6_pd.get("asg_scale_readiness")
            if isinstance(l6_sr, dict) and l6_sr.get("ok") is False:
                raise ValueError(
                    f"[V11-FREEZE-L6] Cannot freeze CPU-bound suite with unscaled L6_15x (asg_scale_readiness.ok=False, "
                    f"in_service={l6_sr.get('in_service_healthy')})"
                )
        except json.JSONDecodeError:
            pass

    eff_async_mode = async_eval_mode
    if not eff_async_mode:
        rc_path = src_ws / "coord" / "run_config.json"
        if rc_path.is_file():
            try:
                eff_async_mode = str(json.loads(rc_path.read_text(encoding="utf-8")).get("async_eval_mode") or "")
            except Exception:
                eff_async_mode = ""
    if eff_async_mode not in ("full_async", "sync_only"):
        eff_async_mode = "full_async"

    # V10.7 / V10.7.3: Prevent freezing half-old/half-new M-asg archives with missing or degraded async canaries.
    # Steady points L1..L5 require >= 0.90; overload/burst points L6_15x/BURST require >= 0.50 so broken 0.0
    # fixture bugs are blocked while genuine high-load overload degradation (e.g. 0.76 @ 87% CPU) is preserved.
    has_internal_canaries = any(not bool(getattr(sp, "requires_external_network", False)) for sp in (wp.async_canary_specs or []))
    if not skip_checks and eff_async_mode == "full_async" and has_internal_canaries and archived_pts:
        canary_issues: list[str] = []
        for lbl in ("L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
            if lbl not in archived_pts:
                continue
            pt_file = masg_dir / lbl / "point.json"
            try:
                pd = json.loads(pt_file.read_text(encoding="utf-8"))
            except Exception:
                canary_issues.append(f"{lbl}:invalid_json")
                continue
            by_can = (pd.get("async_canary") or {}).get("by_canary") or {}
            if not by_can:
                canary_issues.append(f"{lbl}:missing_canaries")
                continue
            min_rate = 0.50 if lbl in ("L6_15x", "BURST") else 0.90
            for cid, cm in by_can.items():
                rate = float(cm.get("async_completion_rate", 0.0))
                if int(cm.get("triggered", 1)) > 0 and rate < min_rate:
                    canary_issues.append(f"{lbl}.{cid}={rate:.3f}(<{min_rate:.2f})")
        if canary_issues:
            raise ValueError(
                f"[V10.7-FREEZE] Incomplete/degraded async canary archive under full_async: {canary_issues[:12]}. "
                "Re-measure those points on a clean reset state before freezing (or pass skip_checks=True)."
            )

    manifest = {
        "schema": "EVAL_SUITE.v1",
        "suite_id": suite_id or dst.name,
        "app_id": mp.app_id,
        "frozen": True,
        "async_eval_mode": eff_async_mode,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_ws": str(src_ws),
        "endpoints_count": len(mp.endpoints),
        "categories_count": len(wp.categories),
        "r_max_rps": cal.r_max_rps,
        "load_points_rps": cal.load_points_rps,
        "masg_archived_points": archived_pts,
        "stage_a_checks": check_summaries,
        "frozen_file_sha256": copied_files,
        "dir_file_counts": dir_file_counts,
        **({"sanitization": sanitization_stats} if sanitization_stats.get("files_updated") else {}),
    }
    (dst / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def verify_eval_suite(suite_dir: Path | str) -> dict[str, Any]:
    """Validate ``suite_manifest.json`` and verify SHA-256 digests of frozen JSON artifacts."""
    root = Path(suite_dir).resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing {MANIFEST_NAME} in {root}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest.get("frozen"):
        raise ValueError(f"Eval suite {root} is not marked frozen=true")
    for rel, expected_sha in (manifest.get("frozen_file_sha256") or {}).items():
        fp = root / rel
        if not fp.is_file():
            raise FileNotFoundError(f"Frozen artifact missing from suite: {rel}")
        actual = _sha256_file(fp)
        if actual != expected_sha:
            raise ValueError(f"SHA-256 mismatch for frozen artifact {rel}: expected {expected_sha}, got {actual}")
    return manifest


def import_eval_suite(suite_dir: Path | str, ws: Path | str) -> dict[str, Any]:
    """Verify and copy a frozen Stage A evaluation suite into ``ws`` so Stage A can be skipped."""
    root = Path(suite_dir).resolve()
    dst_ws = Path(ws).resolve()
    manifest = verify_eval_suite(root)
    dst_ws.mkdir(parents=True, exist_ok=True)

    copied = 0
    for rel in (manifest.get("frozen_file_sha256") or {}):
        src_file = root / rel
        dst_file = dst_ws / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied += 1

    for rel_dir in (manifest.get("dir_file_counts") or {}):
        src_dir = root / rel_dir
        if src_dir.is_dir():
            copied += _copy_tree_clean(src_dir, dst_ws / rel_dir)

    return {
        "suite_id": manifest["suite_id"],
        "app_id": manifest["app_id"],
        "suite_dir": str(root),
        "files_copied": copied,
        "skipped_tasks": list(STAGE_A_TASKS),
        "async_eval_mode": manifest.get("async_eval_mode", "full_async"),
        "r_max_rps": manifest.get("r_max_rps"),
        "masg_archived_points": manifest.get("masg_archived_points", []),
    }
