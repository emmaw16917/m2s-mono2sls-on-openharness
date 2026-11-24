from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import psycopg2

from . import config, dataset
from .immich_api import ImmichClient


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing env {name}")
    return value


def results_dir() -> Path:
    p = Path(os.environ.get("RESULTS_DIR", "/results"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def client() -> ImmichClient:
    c = ImmichClient(
        env("IMMICH_URL"),
        email=os.environ.get("IMMICH_ADMIN_EMAIL"),
        password=os.environ.get("IMMICH_ADMIN_PASSWORD"),
    )
    c.ensure_login()
    return c


def db_counts() -> dict:
    conn = psycopg2.connect(
        host=env("DB_HOST", "database"),
        port=int(env("DB_PORT", "5432")),
        user=env("DB_USERNAME", "immich"),
        password=env("DB_PASSWORD"),
        dbname=env("DB_DATABASE_NAME", "immich"),
        connect_timeout=10,
    )
    out = {}
    try:
        with conn.cursor() as cur:
            for table in ("asset", "smart_search", "asset_face"):
                try:
                    cur.execute(f"SELECT count(*) FROM {table}")
                    out[table] = cur.fetchone()[0]
                except Exception as exc:  # noqa: BLE001
                    conn.rollback()
                    out[table] = f"error: {type(exc).__name__}: {exc}"
    finally:
        conn.close()
    return out


def mode_admin(args: argparse.Namespace) -> None:
    c = client()
    out = results_dir()
    about = c.about()
    cfg = c.get_system_config()
    (out / "admin.json").write_text(json.dumps({"about": about, "systemConfig": cfg}, indent=2), encoding="utf-8")
    print(json.dumps({"about": about}, indent=2)[:2000])


def mode_dataset(args: argparse.Namespace) -> None:
    d = Path(os.environ.get("DATASET_DIR", "/dataset"))
    if args.force:
        (d / "manifest.json").unlink(missing_ok=True)
    manifest = dataset.prepare_smoke_dataset(d, args.smoke_count) if args.smoke else dataset.prepare_dataset(d, force=args.force)
    out = results_dir()
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"dataset count={manifest['count']} coco={manifest['coco_ok']} lfw={manifest['lfw_ok']}")


def mode_config(args: argparse.Namespace) -> None:
    c = client()
    c.set_ml_models()
    c.set_job_concurrency()
    if args.ml_url:
        c.set_ml_url(args.ml_url)
    cfg = c.get_system_config()
    (results_dir() / "system-config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print("config updated")


def mode_upload(args: argparse.Namespace) -> None:
    c = client()
    out = results_dir()
    d = Path(os.environ.get("DATASET_DIR", "/dataset"))
    manifest_path = d / "manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"no dataset manifest at {manifest_path}; run dataset first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    paths = [d / "images" / item["name"] for item in manifest["images"]][: args.count]
    c.pause_queues(config.PAUSE_QUEUES)
    t0 = time.time()
    upload = c.upload_dir(paths)
    thumbnail = c.wait_drain(
        ["thumbnailGeneration", "metadataExtraction"],
        timeout_s=args.timeout,
        sample_path=out / "upload-queues.jsonl",
        raise_on_failed=False,
    )
    counts = db_counts()
    result = {"upload": upload, "thumbnail_drain": thumbnail, "counts": counts, "seconds": round(time.time() - t0, 3)}
    (out / "upload.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2)[:3000])


def mode_run(args: argparse.Namespace) -> None:
    c = client()
    out = results_dir() / args.variant / args.run_id
    out.mkdir(parents=True, exist_ok=True)
    ml_url = env("BASELINE_ML_URL") if args.variant in ("baseline", "single") else env("LAMBDA_ML_URL")
    c.set_ml_models()
    if args.warmup:
        c.update_config({"job.smartSearch.concurrency": 2, "job.faceDetection.concurrency": 2})
    else:
        c.set_job_concurrency()
    c.set_ml_url(ml_url)
    c.pause_queues(config.PAUSE_QUEUES)
    for q in config.ML_QUEUES:
        c.run_job(q, force=True)
    before = db_counts()
    started = time.time()
    c.resume_queues(config.ML_QUEUES)
    drain = c.wait_drain(
        config.ML_QUEUES,
        timeout_s=args.timeout,
        sample_path=out / "queues.jsonl",
        raise_on_failed=True,
    )
    ended = time.time()
    c.pause_queues(config.PAUSE_QUEUES)
    after = db_counts()
    result = {
        "variant": args.variant,
        "run_id": args.run_id,
        "ml_url": ml_url,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "ended_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ended)),
        "wall_seconds": round(ended - started, 3),
        "drain": drain,
        "counts_before": before,
        "counts_after": after,
        "queues": config.ML_QUEUES,
        "job_concurrency": (
            {"smartSearch": 2, "faceDetection": 2} if args.warmup else config.JOB_CONCURRENCY
        ),
    }
    (out / "batch.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2)[:3000])


def mode_semantic(args: argparse.Namespace) -> None:
    c = client()
    out = results_dir()
    counts = db_counts()
    queries = {}
    for q in ("person", "dog", "car"):
        try:
            queries[q] = c.smart_search(q)
        except Exception as exc:  # noqa: BLE001
            queries[q] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    result = {"counts": counts, "queries": queries}
    (out / "semantic.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2)[:3000])


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)

    p = sub.add_parser("admin")
    p.set_defaults(fn=mode_admin)

    p = sub.add_parser("dataset")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--smoke-count", type=int, default=20)
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=mode_dataset)

    p = sub.add_parser("config")
    p.add_argument("--ml-url", default=None)
    p.set_defaults(fn=mode_config)

    p = sub.add_parser("upload")
    p.add_argument("--count", type=int, default=config.DATASET_COUNT)
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(fn=mode_upload)

    p = sub.add_parser("run")
    p.add_argument("--variant", choices=["baseline", "serverless", "single"], required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--warmup", action="store_true")
    p.set_defaults(fn=mode_run)

    p = sub.add_parser("semantic")
    p.set_defaults(fn=mode_semantic)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
