"""V9-OPT-1: Export and import frozen, reusable Stage A evaluation suites (`eval-suites/<app>/`)."""
from __future__ import annotations

import hashlib
import json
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


def export_eval_suite(
    ws: Path | str,
    out_dir: Path | str,
    *,
    suite_id: str | None = None,
    skip_checks: bool = False,
    async_eval_mode: str | None = None,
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
        except json.JSONDecodeError:
            pass

    masg_dir = dst / "eval" / "masg_baseline"
    archived_pts = (
        sorted(p.name for p in masg_dir.iterdir() if p.is_dir() and (p / "point.json").is_file())
        if masg_dir.is_dir()
        else []
    )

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
