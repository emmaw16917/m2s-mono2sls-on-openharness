from __future__ import annotations

import argparse
import json
import secrets
import shlex
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from immich_demo import aws_infra, config, lambda_stack, metrics, report, teardown  # noqa: E402


def log(msg: str) -> None:
    config.ensure_work()
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with config.ORCH_LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state() -> dict:
    return aws_infra.load_state()


def save_state(state: dict) -> None:
    aws_infra.save_state(state)


def ensure_secret(state: dict, key: str, prefix: str = "") -> str:
    if key not in state:
        state[key] = prefix + secrets.token_urlsafe(24)
        save_state(state)
    return state[key]


def prepare_bootstrap(infra: dict, state: dict, log_path: Path, single: bool = False) -> tuple[str, bytes]:
    bootstrap = config.WORK / "bootstrap"
    if bootstrap.exists():
        shutil.rmtree(bootstrap)
    bootstrap.mkdir(parents=True)
    shutil.copytree(config.ASSETS, bootstrap / "assets")
    shutil.copytree(config.ROOT / "immich_demo", bootstrap / "immich_demo")

    server_dir = bootstrap / "assets" / "server"
    env_template = (server_dir / ".env.template").read_text(encoding="utf-8")
    env = (
        env_template.replace("__DB_PASSWORD__", ensure_secret(state, "db_password"))
        .replace("__ADMIN_EMAIL__", state.get("admin_email", "admin@example.com"))
        .replace("__ADMIN_PASSWORD__", ensure_secret(state, "admin_password", "M2s-"))
    )
    (server_dir / ".env").write_text(env, encoding="utf-8")

    base_conf = (server_dir / "nginx-baseline.conf.template").read_text(encoding="utf-8")
    ml_host = "immich-machine-learning" if single else infra["MlPrivateIp"]
    (server_dir / "nginx-baseline.conf").write_text(
        base_conf.replace("__BASELINE_ML_HOST__", ml_host), encoding="utf-8"
    )
    lambda_conf = (server_dir / "nginx-lambda.conf.template").read_text(encoding="utf-8")
    existing_url = None if single else (state.get("lambda") or {}).get("FunctionUrl")
    lambda_host = urlparse(existing_url).netloc if existing_url else "127.0.0.1:9"
    (server_dir / "nginx-lambda.conf").write_text(
        lambda_conf.replace("__FUNCTION_URL_HOST__", lambda_host), encoding="utf-8"
    )

    data = aws_infra.make_tarball(bootstrap, log_path)
    url = aws_infra.upload_bootstrap(infra["Bucket"], data, "bootstrap/immich-demo.tgz")
    return url, data


def setup(infra: dict, state: dict, log_path: Path) -> None:
    url, _ = prepare_bootstrap(infra, state, log_path)
    script = f"""set -euo pipefail
dnf install -y -q docker tar gzip >/dev/null
systemctl enable --now docker
mkdir -p /opt/immich-demo
curl -fsSL {url!r} -o /tmp/immich-demo.tgz
tar xzf /tmp/immich-demo.tgz -C /opt/immich-demo
bash /opt/immich-demo/assets/server/setup_server.sh
cd /opt/immich-demo/assets/server
docker compose --profile harness build harness
"""
    aws_infra.ssm_run(infra["ServerId"], script, log_path, timeout_s=2400)
    start_baseline(infra, log_path)
    harness(["admin"], log_path)
    sync_results(log_path)
    if state.get("lambda"):
        lambda_stack.update_lambda_gateway(
            infra["ServerId"], infra["Bucket"], state["lambda"]["FunctionUrl"], log_path
        )
    log("server + baseline ML ready")


def start_baseline(infra: dict, log_path: Path) -> None:
    image = f"ghcr.io/immich-app/immich-machine-learning:{config.IMMICH_VERSION}"
    script = f"""set -euo pipefail
dnf install -y -q docker >/dev/null
systemctl enable --now docker
mkdir -p /opt/immich-demo/cache
for i in $(seq 1 8); do
  if docker pull {image}; then break; fi
  echo "pull retry $i"; sleep 30
done
docker image inspect {image} >/dev/null
docker rm -f ml >/dev/null 2>&1 || true
docker run -d --name ml --restart unless-stopped -p 3003:3003 \\
  -v /opt/immich-demo/cache:/cache \\
  -e MACHINE_LEARNING_WORKERS=1 \\
  -e MACHINE_LEARNING_REQUEST_THREADS=4 \\
  -e MACHINE_LEARNING_MODEL_TTL=86400 \\
  {image}
for i in $(seq 1 120); do
  if curl -sf http://127.0.0.1:3003/ping >/dev/null; then echo READY; exit 0; fi
  sleep 2
done
docker logs --tail=100 ml
exit 1
"""
    aws_infra.ssm_run(infra["MlId"], script, log_path, timeout_s=900)
    aws_infra.ssm_run(
        infra["ServerId"],
        f"set -e; curl -fsS http://{infra['MlPrivateIp']}:3003/ping && echo OK",
        log_path,
        timeout_s=120,
    )


def harness(args: list[str], log_path: Path, timeout_s: int = 3600) -> str:
    infra = load_state()["infra"]
    cmd = " ".join(shlex.quote(a) for a in args)
    script = f"""set -euo pipefail
cd /opt/immich-demo/assets/server
docker compose --profile harness run --rm harness {cmd}
"""
    return aws_infra.ssm_run(infra["ServerId"], script, log_path, timeout_s=timeout_s)


def sync_results(log_path: Path) -> int:
    state = load_state()
    infra = state["infra"]
    bucket = infra["Bucket"]
    aws_infra.ssm_run(
        infra["ServerId"],
        f"""set -e
if ! command -v aws >/dev/null 2>&1; then dnf install -y -q awscli-2 >/dev/null 2>&1 || dnf install -y -q awscli >/dev/null 2>&1; fi
aws s3 sync /opt/immich-demo/results s3://{bucket}/results/ --only-show-errors
""",
        log_path,
        timeout_s=600,
    )
    s3 = aws_infra.s3()
    count = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="results/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            rel = key[len("results/") :]
            if not rel:
                continue
            dest = config.RESULTS / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(bucket, key, str(dest))
            count += 1
    log(f"synced {count} result files")
    return count


def build_lambda(log_path: Path) -> str:
    state = load_state()
    infra = state["infra"]
    image = lambda_stack.build_image(infra["ServerId"], infra["EcrUri"], log_path)
    state["image_uri"] = image
    save_state(state)
    return image


def lambda_up(log_path: Path) -> dict:
    state = load_state()
    image = state.get("image_uri")
    if not image:
        raise RuntimeError("build-lambda first")
    outputs = lambda_stack.lambda_up(image, log_path)
    lambda_stack.update_lambda_gateway(state["infra"]["ServerId"], state["infra"]["Bucket"], outputs["FunctionUrl"], log_path)
    log(f"lambda up: {outputs['FunctionUrl']}")
    return outputs


def run_variant(variant: str, repeats: int, warmup: bool, log_path: Path) -> None:
    if warmup:
        log(f"{variant}: warmup")
        harness(["run", "--variant", variant, "--run-id", "warmup", "--warmup"], log_path)
        sync_results(log_path)
    for i in range(1, repeats + 1):
        log(f"{variant}: run-{i}")
        harness(["run", "--variant", variant, "--run-id", f"run-{i}"], log_path)
        sync_results(log_path)


def smoke(log_path: Path) -> None:
    harness(["admin"], log_path)
    harness(["dataset", "--smoke", "--smoke-count", "20"], log_path)
    harness(["upload", "--count", "20"], log_path)
    harness(["config"], log_path)
    harness(["run", "--variant", "baseline", "--run-id", "smoke", "--warmup"], log_path)
    harness(["run", "--variant", "serverless", "--run-id", "smoke", "--warmup"], log_path)
    harness(["semantic"], log_path)
    sync_results(log_path)
    log("smoke complete; inspect smoke/*/batch.json and semantic.json")


def _batch_files(variant: str) -> list[dict]:
    out = []
    for p in sorted((config.RESULTS / variant).glob("*/batch.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    return out


def _epoch(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def collect(log_path: Path) -> dict:
    sync_results(log_path)
    state = load_state()
    infra = state["infra"]
    baseline = [b for b in _batch_files("baseline") if b.get("run_id", "").startswith("run-")]
    serverless = [b for b in _batch_files("serverless") if b.get("run_id", "").startswith("run-")]
    if not baseline or not serverless:
        raise RuntimeError("need measured baseline and serverless runs")

    l_start = min(_epoch(b["started_utc"]) for b in serverless)
    l_end = max(_epoch(b["ended_utc"]) for b in serverless)
    lm = metrics.collect_lambda_metrics(
        state["lambda"]["LogGroupName"], config.LAMBDA_FUNCTION_NAME, l_start, l_end, raw_dir=config.RESULTS / "aws"
    )
    e_start = min(_epoch(b["started_utc"]) for b in baseline)
    e_end = max(_epoch(b["ended_utc"]) for b in baseline)
    ec2m = {
        "server": metrics.collect_ec2_cpu(infra["ServerId"], e_start, l_end),
        "ml": metrics.collect_ec2_cpu(infra["MlId"], e_start, l_end),
    }

    baseline_hours = sum(float(b.get("wall_seconds", 0)) for b in baseline) / 3600
    server_hours = (l_end - e_start) / 3600
    serverless_units = sum(int(b.get("counts_after", {}).get("asset", 0)) for b in serverless)
    cost = metrics.cost_summary(
        baseline, lm, server_hours=server_hours, ml_hours=baseline_hours, serverless_units=serverless_units
    )

    last = serverless[-1]
    semantic_path = config.RESULTS / "semantic.json"
    semantic = json.loads(semantic_path.read_text(encoding="utf-8")) if semantic_path.exists() else {}
    verification = {
        "assets": last.get("counts_after", {}).get("asset"),
        "smart_search": last.get("counts_after", {}).get("smart_search"),
        "asset_faces": last.get("counts_after", {}).get("asset_face"),
        "lambda_max_concurrency": lm.get("max_concurrency"),
        "lambda_errors": lm.get("cloudwatch_errors"),
        "lambda_throttles": lm.get("cloudwatch_throttles"),
        "init_timeout_count": lm.get("init_timeout_count"),
        "failed_jobs": last.get("drain", {}).get("failed"),
        "semantic": semantic,
    }

    b_med = sorted(float(b["wall_seconds"]) for b in baseline)[len(baseline) // 2]
    s_med = sorted(float(b["wall_seconds"]) for b in serverless)[len(serverless) // 2]
    conclusion = (
        f"median batch: baseline {b_med:.1f}s, serverless {s_med:.1f}s "
        f"({(s_med / b_med - 1) * 100:+.1f}%); "
        f"max Lambda concurrency {lm.get('max_concurrency')}; "
        f"estimated ML cost baseline ${cost.get('baseline_ml_usd')} vs Lambda ${cost.get('lambda_usd')}. "
        "See the limitations section before drawing broad conclusions."
    )

    results = {
        "date": time.strftime("%Y-%m-%d", time.gmtime()),
        "region": config.REGION,
        "image_uri": state.get("image_uri"),
        "infra": infra,
        "baseline": baseline,
        "serverless": serverless,
        "lambda_metrics": lm,
        "ec2_metrics": ec2m,
        "cost": cost,
        "verification": verification,
        "conclusion": conclusion,
    }
    (config.RESULTS / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    (config.RESULTS / "aws").mkdir(exist_ok=True)
    (config.RESULTS / "aws" / "lambda-metrics.json").write_text(json.dumps(lm, indent=2), encoding="utf-8")
    (config.RESULTS / "aws" / "ec2-metrics.json").write_text(json.dumps(ec2m, indent=2), encoding="utf-8")
    (config.RESULTS / "aws" / "cost.json").write_text(json.dumps(cost, indent=2), encoding="utf-8")
    log(f"collected: {conclusion}")
    return results


def write_report(log_path: Path) -> Path:
    results_path = config.RESULTS / "results.json"
    if not results_path.exists():
        raise RuntimeError("run collect first")
    results = json.loads(results_path.read_text(encoding="utf-8"))
    path = report.write_report(results, config.RESULTS / "report.md")
    dated = config.RESULTS / f"{results['date']}-immich-ml-split-report.md"
    shutil.copyfile(path, dated)
    log(f"report: {dated}")
    return dated



def harness_on(instance_id: str, args: list[str], log_path: Path, timeout_s: int = 3600) -> str:
    cmd = " ".join(shlex.quote(a) for a in args)
    script = f"""set -euo pipefail
cd /opt/immich-demo/assets/server
docker compose --profile harness run --rm harness {cmd}
"""
    return aws_infra.ssm_run(instance_id, script, log_path, timeout_s=timeout_s)


def sync_results_from(instance_id: str, bucket: str, log_path: Path) -> int:
    aws_infra.ssm_run(
        instance_id,
        f"""set -e
if ! command -v aws >/dev/null 2>&1; then dnf install -y -q awscli-2 >/dev/null 2>&1 || dnf install -y -q awscli >/dev/null 2>&1; fi
aws s3 sync /opt/immich-demo/results s3://{bucket}/results/ --only-show-errors
""",
        log_path,
        timeout_s=600,
    )
    s3 = aws_infra.s3()
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="results/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            rel = key[len("results/"):]
            if not rel:
                continue
            dest = config.RESULTS / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(bucket, key, str(dest))
            count += 1
    log(f"synced {count} single result files")
    return count


def setup_single(state: dict, log_path: Path) -> None:
    single = state["single"]
    url, _ = prepare_bootstrap(single, state, log_path, single=True)
    script = f"""set -euo pipefail
dnf install -y -q docker tar gzip >/dev/null
systemctl enable --now docker
mkdir -p /opt/immich-demo
curl -fsSL {url!r} -o /tmp/immich-demo.tgz
tar xzf /tmp/immich-demo.tgz -C /opt/immich-demo
WITH_ML=1 bash /opt/immich-demo/assets/server/setup_server.sh
cd /opt/immich-demo/assets/server
docker compose --profile harness build harness
"""
    aws_infra.ssm_run(single["SingleId"], script, log_path, timeout_s=2400)
    harness_on(single["SingleId"], ["admin"], log_path)
    sync_results_from(single["SingleId"], single["Bucket"], log_path)
    log("M1-single ready")

def cmd_preflight(args) -> None:
    print(json.dumps(aws_infra.preflight(), indent=2))
    state = load_state()
    if state.get("infra") or state.get("lambda"):
        log("state already has infra/lambda; use teardown or --reuse deliberately")


def cmd_infra_up(args) -> None:
    state = load_state()
    if "infra" in state:
        log("infra state exists; reusing stack")
        return
    outputs = aws_infra.infra_up(config.ORCH_LOG)
    state["infra"] = outputs
    save_state(state)


def cmd_setup(args) -> None:
    state = load_state()
    ensure_secret(state, "db_password")
    ensure_secret(state, "admin_password", "M2s-")
    save_state(state)
    setup(state["infra"], state, config.ORCH_LOG)


def cmd_build_lambda(args) -> None:
    build_lambda(config.ORCH_LOG)


def cmd_lambda_up(args) -> None:
    lambda_up(config.ORCH_LOG)


def cmd_smoke(args) -> None:
    smoke(config.ORCH_LOG)


def cmd_dataset(args) -> None:
    extra = ["--force"] if getattr(args, "force", False) else []
    harness(["dataset", *extra], config.ORCH_LOG, timeout_s=3600)
    sync_results(config.ORCH_LOG)


def cmd_upload(args) -> None:
    count = getattr(args, "count", config.DATASET_COUNT)
    harness(["upload", "--count", str(count)], config.ORCH_LOG, timeout_s=7200)
    sync_results(config.ORCH_LOG)


def cmd_run_baseline(args) -> None:
    run_variant("baseline", args.repeats, args.warmup, config.ORCH_LOG)


def cmd_run_serverless(args) -> None:
    run_variant("serverless", args.repeats, args.warmup, config.ORCH_LOG)


def cmd_semantic(args) -> None:
    harness(["semantic"], config.ORCH_LOG, timeout_s=900)
    sync_results(config.ORCH_LOG)


def cmd_collect(args) -> None:
    collect(config.ORCH_LOG)


def cmd_report(args) -> None:
    write_report(config.ORCH_LOG)


def cmd_teardown(args) -> None:
    print(json.dumps(teardown.teardown_all(config.ORCH_LOG), indent=2))



def cmd_single_up(args) -> None:
    aws_infra.single_up(config.ORCH_LOG)


def cmd_setup_single(args) -> None:
    state = load_state()
    setup_single(state, config.ORCH_LOG)


def cmd_dataset_single(args) -> None:
    state = load_state()
    sid = state["single"]["SingleId"]
    bucket = state["single"]["Bucket"]
    harness_on(sid, ["dataset", "--smoke", "--smoke-count", "20"], config.ORCH_LOG)
    harness_on(sid, ["upload", "--count", "20"], config.ORCH_LOG)
    harness_on(sid, ["dataset", "--force"], config.ORCH_LOG)
    harness_on(sid, ["upload", "--count", "2000"], config.ORCH_LOG)
    sync_results_from(sid, bucket, config.ORCH_LOG)


def cmd_run_single(args) -> None:
    state = load_state()
    sid = state["single"]["SingleId"]
    bucket = state["single"]["Bucket"]
    if args.warmup:
        harness_on(sid, ["run", "--variant", "single", "--run-id", "warmup", "--warmup"], config.ORCH_LOG)
        sync_results_from(sid, bucket, config.ORCH_LOG)
    for i in range(1, args.repeats + 1):
        harness_on(sid, ["run", "--variant", "single", "--run-id", f"run-{i}"], config.ORCH_LOG)
        sync_results_from(sid, bucket, config.ORCH_LOG)


def cmd_semantic_single(args) -> None:
    state = load_state()
    sid = state["single"]["SingleId"]
    bucket = state["single"]["Bucket"]
    harness_on(sid, ["semantic"], config.ORCH_LOG)
    sync_results_from(sid, bucket, config.ORCH_LOG)


def cmd_compare3(args) -> None:
    prior = json.loads((config.RESULTS / "results.json").read_text(encoding="utf-8"))
    singles = []
    for p in sorted((config.RESULTS / "single").glob("run-*/batch.json")):
        singles.append(json.loads(p.read_text(encoding="utf-8")))
    if not singles:
        raise RuntimeError("no single run-* batches")
    prior_cost = prior["cost"]
    single_wall = sorted(float(b["wall_seconds"]) for b in singles)
    single_med = single_wall[len(single_wall) // 2]
    single_units = sum(int(b.get("counts_after", {}).get("asset", 0)) for b in singles)
    single_cost = config.EC2_C5_2XLARGE_HOURLY * (sum(single_wall) / 3600)
    single_per_1000 = single_cost / (single_units or 1) * 1000
    # Per-batch cost: each variant's own box(es) for the measured batch time.
    m_s_cost = (2 * config.EC2_C5_XLARGE_HOURLY) * (sum(float(b["wall_seconds"]) for b in prior["baseline"]) / 3600)
    s_opt_cost = config.EC2_C5_XLARGE_HOURLY * (sum(float(b["wall_seconds"]) for b in prior["serverless"]) / 3600) + prior_cost["lambda_usd"]
    m_s_per_1000 = m_s_cost / (prior_cost.get("baseline_units") or 1) * 1000
    s_per_1000 = s_opt_cost / (prior_cost.get("serverless_units") or 1) * 1000
    comparison = {
        "m_s_median_s": sorted(float(b["wall_seconds"]) for b in prior["baseline"])[len(prior["baseline"]) // 2],
        "single_median_s": single_med,
        "s_opt_median_s": sorted(float(b["wall_seconds"]) for b in prior["serverless"])[len(prior["serverless"]) // 2],
        "m_s_usd_per_1000_assets": round(m_s_per_1000, 6),
        "single_usd_per_1000_assets": round(single_per_1000, 6),
        "s_opt_usd_per_1000_assets": round(s_per_1000, 6),
        "m_s_idle_usd_month": round(2 * config.EC2_C5_XLARGE_HOURLY * 730, 2),
        "single_idle_usd_month": round(config.EC2_C5_2XLARGE_HOURLY * 730, 2),
        "s_opt_idle_usd_month": round(config.EC2_C5_XLARGE_HOURLY * 730, 2),
        "m_s_cost_usd": round(m_s_cost, 6),
        "single_cost_usd": round(single_cost, 6),
        "s_opt_cost_usd": round(s_opt_cost, 6),
        "single_units": single_units,
        "single_last_counts": singles[-1].get("counts_after", {}),
        "single_failed": singles[-1].get("drain", {}).get("failed"),
    }
    result = {"date": prior.get("date"), "prior": prior, "single": singles, "comparison": comparison}
    (config.RESULTS / "results-3way.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    report.write_3way_report(result, config.RESULTS / f"{prior.get('date')}-immich-3way-report.md")
    log(f"3-way report: {config.RESULTS / (prior.get('date') + '-immich-3way-report.md')}")


def cmd_teardown_single(args) -> None:
    aws_infra.single_down(config.ORCH_LOG)

def cmd_all(args) -> None:
    cmd_preflight(args)
    cmd_infra_up(args)
    cmd_setup(args)
    cmd_build_lambda(args)
    cmd_lambda_up(args)
    cmd_smoke(args)
    cmd_dataset(args)
    cmd_upload(args)
    cmd_run_baseline(args)
    cmd_run_serverless(args)
    cmd_collect(args)
    cmd_report(args)


def main() -> None:
    config.ensure_work()
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name, fn in [
        ("preflight", cmd_preflight),
        ("infra-up", cmd_infra_up),
        ("setup", cmd_setup),
        ("build-lambda", cmd_build_lambda),
        ("lambda-up", cmd_lambda_up),
        ("smoke", cmd_smoke),
        ("semantic", cmd_semantic),
        ("collect", cmd_collect),
        ("report", cmd_report),
        ("teardown", cmd_teardown),
        ("single-up", cmd_single_up),
        ("setup-single", cmd_setup_single),
        ("dataset-single", cmd_dataset_single),
        ("semantic-single", cmd_semantic_single),
        ("compare3", cmd_compare3),
        ("teardown-single", cmd_teardown_single),
    ]:
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)

    p = sub.add_parser("dataset")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_dataset)

    p = sub.add_parser("run-baseline")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--no-warmup", dest="warmup", action="store_false")
    p.set_defaults(fn=cmd_run_baseline, warmup=True)

    p = sub.add_parser("run-serverless")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--no-warmup", dest="warmup", action="store_false")
    p.set_defaults(fn=cmd_run_serverless, warmup=True)

    p = sub.add_parser("upload")
    p.add_argument("--count", type=int, default=config.DATASET_COUNT)
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("run-single")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--no-warmup", dest="warmup", action="store_false")
    p.set_defaults(fn=cmd_run_single, warmup=True)

    p = sub.add_parser("all")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--no-warmup", dest="warmup", action="store_false")
    p.set_defaults(fn=cmd_all, warmup=True)

    args = ap.parse_args()
    try:
        args.fn(args)
    finally:
        if args.cmd == "all":
            try:
                cmd_teardown(args)
            except Exception as exc:  # noqa: BLE001
                log(f"teardown failed: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
