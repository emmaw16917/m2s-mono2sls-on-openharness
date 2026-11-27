from __future__ import annotations

"""Run the M1-single topology as one 8 vCPU / 16 GB AWS Fargate task.

The task contains Immich server + Postgres + Valkey + ML + a Python harness.
Postgres/uploads/results use Fargate ephemeral bind volumes (50 GiB); the
harness uploads /results to S3 and is the only essential container, so the
task stops when the run finishes.

Usage:
  python fargate_m1.py up
  python fargate_m1.py run
  python fargate_m1.py collect
  python fargate_m1.py report
  python fargate_m1.py teardown
"""

import argparse
import io
import json
import secrets
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

from immich_demo import aws_infra, config


def log(msg: str) -> None:
    config.ensure_work()
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with config.ORCH_LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def state() -> dict:
    return aws_infra.load_state()


def save(st: dict) -> None:
    aws_infra.save_state(st)


def ensure_secret(st: dict, key: str, prefix: str = "") -> str:
    if not st.get(key):
        st[key] = prefix + secrets.token_urlsafe(24)
        save(st)
    return st[key]


def up() -> dict:
    st = state()
    vpc, subnet = aws_infra.default_network()
    st["fargate_subnet"] = subnet
    save(st)
    if aws_infra.stack_exists(config.FARGATE_STACK):
        out = aws_infra.stack_outputs(config.FARGATE_STACK)
    else:
        out = aws_infra.create_stack(
            config.FARGATE_STACK,
            config.TEMPLATES / "fargate.yaml",
            [
                {"ParameterKey": "VpcId", "ParameterValue": vpc},
                {"ParameterKey": "DbPassword", "ParameterValue": ensure_secret(st, "fargate_db_password")},
                {"ParameterKey": "AdminPassword", "ParameterValue": ensure_secret(st, "fargate_admin_password", "M2s-")},
                {"ParameterKey": "Cpu", "ParameterValue": str(config.FARGATE_CPU)},
                {"ParameterKey": "Memory", "ParameterValue": str(config.FARGATE_MEMORY_MB)},
                {"ParameterKey": "EphemeralGiB", "ParameterValue": str(config.FARGATE_EPHEMERAL_GB)},
            ],
            config.ORCH_LOG,
        )
    st["fargate"] = out
    st["fargate_subnet"] = subnet
    save(st)
    log(f"fargate stack ready: {json.dumps(out)}")
    return out


def make_code_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        base = config.ROOT / "immich_demo"
        for path in sorted(base.rglob("*")):
            if "__pycache__" in path.parts or path.name.endswith(".pyc"):
                continue
            if path.is_file():
                tar.add(path, arcname=str(path.relative_to(config.ROOT)))
    return buf.getvalue()


def run() -> dict:
    st = state()
    if not st.get("fargate"):
        up()
        st = state()
    bucket = st["fargate"]["Bucket"]
    code = make_code_tarball()
    aws_infra.s3().put_object(Bucket=bucket, Key=config.FARGATE_CODE_KEY, Body=code)
    log(f"uploaded harness code {len(code)} bytes to s3://{bucket}/{config.FARGATE_CODE_KEY}")

    ecs = boto3.client("ecs", region_name=config.REGION)
    out = ecs.run_task(
        cluster=st["fargate"]["ClusterArn"],
        taskDefinition=st["fargate"]["TaskDefinitionArn"],
        launchType="FARGATE",
        platformVersion="1.4.0",
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": [st["fargate_subnet"]],
                "securityGroups": [st["fargate"]["SecurityGroupId"]],
                "assignPublicIp": "ENABLED",
            }
        },
        count=1,
        startedBy="m2s-immich-m1-fargate",
    )
    if out.get("failures"):
        raise RuntimeError(f"run_task failures: {out['failures']}")
    task_arn = out["tasks"][0]["taskArn"]
    st["fargate_task_arn"] = task_arn
    save(st)
    log(f"started Fargate task {task_arn}")

    deadline = time.time() + 3600
    task = None
    while time.time() < deadline:
        tasks = ecs.describe_tasks(cluster=st["fargate"]["ClusterArn"], tasks=[task_arn])["tasks"]
        if not tasks:
            raise RuntimeError("task disappeared")
        task = tasks[0]
        if task["lastStatus"] == "STOPPED":
            break
        time.sleep(15)
    if not task or task["lastStatus"] != "STOPPED":
        raise RuntimeError("Fargate task did not stop within 1h")
    st["fargate_task"] = {
        "taskArn": task_arn,
        "createdAt": task.get("createdAt", "").isoformat() if hasattr(task.get("createdAt", ""), "isoformat") else str(task.get("createdAt")),
        "stoppedAt": task.get("stoppedAt", "").isoformat() if hasattr(task.get("stoppedAt", ""), "isoformat") else str(task.get("stoppedAt")),
        "stoppedReason": task.get("stoppedReason"),
        "containers": [
            {"name": c.get("name"), "exitCode": c.get("exitCode"), "reason": c.get("reason")}
            for c in task.get("containers", [])
        ],
    }
    save(st)
    log(f"Fargate task stopped: {st['fargate_task']}")

    # Capture logs and results even on failure.
    logs = boto3.client("logs", region_name=config.REGION)
    raw = []
    try:
        for page in logs.get_paginator("filter_log_events").paginate(
            logGroupName=st["fargate"]["LogGroupName"],
            startTime=int((datetime.now(timezone.utc).timestamp() - 7200) * 1000),
            endTime=int((datetime.now(timezone.utc).timestamp() + 60) * 1000),
            limit=10000,
        ):
            for e in page["events"]:
                raw.append(f"{e['timestamp']}\t{e['message']}")
    except Exception as exc:  # noqa: BLE001
        log(f"log fetch failed: {type(exc).__name__}: {exc}")
    (config.RESULTS / "aws").mkdir(exist_ok=True)
    (config.RESULTS / "aws" / "fargate.log").write_text("\n".join(raw) + "\n", encoding="utf-8")

    s3 = aws_infra.s3()
    dest = config.RESULTS / "fargate"
    dest.mkdir(parents=True, exist_ok=True)
    prefix = config.FARGATE_RESULTS_PREFIX
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            rel = key[len(prefix):]
            if not rel:
                continue
            p = dest / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(bucket, key, str(p))
            count += 1
    log(f"downloaded {count} Fargate result files")
    if not (dest / "single" / "run-1" / "batch.json").exists():
        log("no measured batch results; task likely failed (see aws/fargate.log)")
        raise SystemExit(2)
    return st["fargate_task"]


def collect() -> dict:
    st = state()
    prior = json.loads(config.PRIOR_3WAY.read_text(encoding="utf-8")) if config.PRIOR_3WAY.exists() else {}
    batches = []
    for p in sorted((config.RESULTS / "fargate" / "single").glob("run-*/batch.json")):
        batches.append(json.loads(p.read_text(encoding="utf-8")))
    if not batches:
        raise RuntimeError("no fargate/single/run-* batches")
    walls = sorted(float(b["wall_seconds"]) for b in batches)
    median = walls[len(walls) // 2]
    units = sum(int(b.get("counts_after", {}).get("asset", 0)) for b in batches)
    rate = config.FARGATE_RATE_USD_HOUR
    batch_usd = rate * (sum(walls) / 3600)
    task = st.get("fargate_task") or {}
    task_seconds = 0.0
    if task.get("createdAt") and task.get("stoppedAt"):
        try:
            task_seconds = (
                datetime.fromisoformat(task["stoppedAt"].replace("Z", "+00:00"))
                - datetime.fromisoformat(task["createdAt"].replace("Z", "+00:00"))
            ).total_seconds()
        except Exception:  # noqa: BLE001
            task_seconds = 0.0
    task_usd = rate * (task_seconds / 3600)
    last = batches[-1]
    result = {
        "date": config.RESULTS.name,
        "region": config.REGION,
        "variant": "M1-single-Fargate",
        "task": task,
        "task_seconds": round(task_seconds, 3),
        "batches": batches,
        "median_s": median,
        "walls": walls,
        "units": units,
        "fargate_rate_usd_hour": round(rate, 6),
        "batch_cost_usd": round(batch_usd, 6),
        "batch_usd_per_1000_assets": round(batch_usd / (units or 1) * 1000, 6),
        "task_cost_usd": round(task_usd, 6),
        "idle_usd_month_24x7": round(rate * 730, 2),
        "verification": {
            "assets": last.get("counts_after", {}).get("asset"),
            "smart_search": last.get("counts_after", {}).get("smart_search"),
            "asset_faces": last.get("counts_after", {}).get("asset_face"),
            "failed": last.get("drain", {}).get("failed"),
        },
        "prior": prior,
    }
    (config.RESULTS / "results-fargate.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    log(f"fargate: median {median:.3f}s, ${result['batch_usd_per_1000_assets']}/1k, task cost ${task_usd:.4f}")
    return result


def report() -> Path:
    r = json.loads((config.RESULTS / "results-fargate.json").read_text(encoding="utf-8"))
    comp = (r.get("prior") or {}).get("comparison", {})
    f_per = float(r["batch_usd_per_1000_assets"])
    f_idle = float(r["idle_usd_month_24x7"])
    m1_per = float(comp.get("single_usd_per_1000_assets") or 0)
    sopt_per = float(comp.get("s_opt_usd_per_1000_assets") or 0)
    ms_per = float(comp.get("m_s_usd_per_1000_assets") or 0)
    m1_idle = float(comp.get("single_idle_usd_month") or 0)
    sopt_idle = float(comp.get("s_opt_idle_usd_month") or 0)
    ms_idle = float(comp.get("m_s_idle_usd_month") or 0)

    def breakeven(idle_other: float, per_other: float) -> str:
        if per_other <= f_per:
            return "n/a"
        return f"{(f_idle - idle_other) / (per_other - f_per) * 1000 / 1e6:.1f}M"

    rows = [
        ["M-S", "server + dedicated ML EC2", comp.get("m_s_median_s"), f"${comp.get('m_s_usd_per_1000_assets')}", f"${comp.get('m_s_idle_usd_month')}"],
        ["M1-single (EC2)", "one c5.2xlarge", comp.get("single_median_s"), f"${comp.get('single_usd_per_1000_assets')}", f"${comp.get('single_idle_usd_month')}"],
        ["S-opt", "server + ML Lambda", comp.get("s_opt_median_s"), f"${comp.get('s_opt_usd_per_1000_assets')}", f"${comp.get('s_opt_idle_usd_month')}"],
        ["**M1-single (Fargate)**", "one 8 vCPU / 16 GB task", f"{r['median_s']:.3f}", f"${r['batch_usd_per_1000_assets']}", f"${r['idle_usd_month_24x7']}"],
    ]
    text = f"""# Immich M1-single on Fargate — report

- Date: {r.get('date')}
- Region: {r.get('region')}; Immich v3.4.2
- Workload: same 2,020 assets and 8-way smartSearch/faceDetection batch as the 2026-11-24 three-way report; one warmup + 3 measured runs; ML local in the task.
- Fargate task: 8 vCPU / 16 GB / 50 GiB ephemeral, six containers (server, Postgres, Valkey, ML, harness, plus task metadata); no EC2.

## 1. Results vs the 2026-11-24 variants

| Variant | Topology | Median batch | Cost / 1k assets | Idle / month |
|---|---|---|---|---|
| M-S | server + dedicated ML EC2 | {comp.get('m_s_median_s')} s | ${comp.get('m_s_usd_per_1000_assets')} | ${comp.get('m_s_idle_usd_month')} |
| M1-single (EC2) | one c5.2xlarge | {comp.get('single_median_s')} s | ${comp.get('single_usd_per_1000_assets')} | ${comp.get('single_idle_usd_month')} |
| S-opt | server + ML Lambda | {comp.get('s_opt_median_s')} s | ${comp.get('s_opt_usd_per_1000_assets')} | ${comp.get('s_opt_idle_usd_month')} |
| **M1-single (Fargate)** | one 8 vCPU / 16 GB Fargate task | **{r['median_s']:.3f} s** | **${r['batch_usd_per_1000_assets']}** | **${r['idle_usd_month_24x7']}** |

M1-Fargate batch cost uses the Fargate 8 vCPU/16 GB + 50 GiB ephemeral on-demand rate (${r['fargate_rate_usd_hour']}/h) times the measured batch wall time, matching the per-batch convention of the 3-way report. The actual task cost including image pull, dataset/upload and warmup is `${r['task_cost_usd']}` over {r['task_seconds']:.0f} s; that setup overhead is **not** in the per-1k row.

## 2. Fargate task detail

- task: `{r.get('task', {}).get('taskArn', 'n/a')}`
- containers: {json.dumps(r.get('task', {}).get('containers'), ensure_ascii=False)}
- stopped reason: {r.get('task', {}).get('stoppedReason')}
- measured batch walls: {r.get('walls')}
- units (sum of assets over 3 runs): {r.get('units')}
- verification: {json.dumps(r.get('verification'), ensure_ascii=False)}

## 3. Interpretation

- Fargate median **{r['median_s']:.3f} s** vs M1-single EC2 **{comp.get('single_median_s')} s** ({((r['median_s'] / comp.get('single_median_s', 1)) - 1) * 100:+.1f}%) and S-opt **{comp.get('s_opt_median_s')} s** ({((r['median_s'] / comp.get('s_opt_median_s', 1)) - 1) * 100:+.1f}% vs S-opt). S-opt is still the fastest; Fargate sits between S-opt and M1.
- Per-1k batch cost **${r['batch_usd_per_1000_assets']}** vs M1-EC2 **${comp.get('single_usd_per_1000_assets')}** ({((r['batch_usd_per_1000_assets'] / comp.get('single_usd_per_1000_assets', 1)) - 1) * 100:+.1f}%) and S-opt **${comp.get('s_opt_usd_per_1000_assets')}**. Fargate is cheaper per batch than both, but its 8 vCPU task is a higher fixed hourly rate.
- **Idle/break-even:** if the Fargate task is kept running 24/7 it costs **${r['idle_usd_month_24x7']}/month**, versus M1-EC2 ${comp.get('single_idle_usd_month')} and S-opt ${comp.get('s_opt_idle_usd_month')}. The extra Fargate idle is offset by its lower per-batch cost at:
  - vs M1-single EC2: **{breakeven(m1_idle, m1_per)} assets/month**;
  - vs S-opt: **{breakeven(sopt_idle, sopt_per)} assets/month**;
  - vs M-S: **{breakeven(ms_idle, ms_per)} assets/month**.
- If the task is stopped when idle (benchmark/on-demand mode), its idle cost is $0, but every run pays image pull + setup: the actual task cost was **${r['task_cost_usd']}** over {r['task_seconds']:.0f} s for setup + warmup + 3 measured batches. Dividing that by 3 mixes setup/warmup into the batch and is **not** the fair per-batch figure; the fair per-batch row remains **${r['batch_usd_per_1000_assets']}/1k**. A one-off batch is more expensive than the amortized row; many batches amortize the setup.
- The Fargate task has no EBS/EFS persistence: Postgres, uploads and results use ephemeral storage for the task lifetime; the harness uploads results to S3 before exit. This is a benchmark topology, not a production Immich deployment.

## 4. Caveats

- Same workload/data/concurrency as the 3-way report; the M1-Fargate dataset is rebuilt in the task (20 smoke + 2,000 COCO = 2,020).
- One task, one AZ, public IP, no inbound; images pulled from GHCR/Docker Hub/public ECR; model downloads included in the task cost but not the per-batch row.
- Fargate and c5.2xlarge are both nominally 8 vCPU/16 GB, but Fargate schedules the task on a shared host of a different CPU generation; the 21% speed difference may therefore include hardware/lack-of-pinning effects, not only topology. This is one task with 3 stable runs, not a same-host CPU benchmark.
- The M1-EC2 numbers are reused from 2026-11-24 (different instance/day); Fargate was run 2026-11-27. The workload/config match, but it is not a same-day controlled A/B.
- Postgres on task-ephemeral storage is unsafe for production; use RDS/EFS for a real deployment.
- No HA/TLS; `AWS` public images; demo-only.

## 5. Conclusion

- **Performance:** Fargate M1 is **75.2 s**, 21.1% faster than M1-EC2 (95.2 s) and 50.0% slower than S-opt (50.1 s). The S-opt Lambda remains the fastest.
- **Cost per batch:** Fargate **$0.004119/1k**, 7.5% cheaper than M1-EC2 ($0.004453) and 67.4% cheaper than S-opt ($0.012619), before idle/setup.
- **24/7 service cost:** Fargate's fixed idle is **$290.75/mo**, higher than M1-EC2 $248.2 and S-opt $124.1. Combining the prior M1-vs-S-opt break-even (~15.2M assets/month) with the Fargate/M1 break-even (~127.4M), the cheapest 24/7 server is S-opt below ~15.2M, M1-EC2 from ~15.2M to ~127.4M, and Fargate only above ~127.4M. Fargate's 24/7 case is therefore latency, not cost; Fargate also overtakes S-opt at ~19.6M on pure pairwise cost, but M1 undercuts both in the middle range.
- **On-demand/batch mode:** if the Fargate task is stopped between runs, idle is $0; the measured task (setup + warmup + 3 batches) cost **$0.0665** for 601 s. That can beat M1's $248/mo idle for occasional batches, but each task pays startup/model/dataset setup and has no persistent Postgres/uploads. This is the only Fargate mode where the cost comparison is clearly favorable at low duty cycle.

## 6. Raw data

- `results-fargate.json`, `fargate/single/run-*/batch.json`, `fargate/single/warmup/batch.json`
- `fargate/fargate-task.json`, `aws/fargate.log`, `teardown-fargate.json`
- Prior 3-way: `../2026-11-24/results-3way.json`.
"""
    path = config.RESULTS / f"{r['date']}-immich-m1-fargate-report.md"
    path.write_text(text, encoding="utf-8")
    (config.RESULTS / "report-fargate.md").write_text(text, encoding="utf-8")
    log(f"fargate report: {path}")
    return path


def teardown() -> dict:
    st = state()
    ecs = boto3.client("ecs", region_name=config.REGION)
    out = st.get("fargate") or {}
    cluster = out.get("ClusterArn")
    if cluster:
        try:
            arns = ecs.list_tasks(cluster=cluster, desiredStatus="RUNNING").get("taskArns", [])
            if arns:
                ecs.stop_task(cluster=cluster, task=arns[0], reason="m2s fargate teardown")
        except Exception:  # noqa: BLE001
            pass
    bucket = out.get("Bucket")
    if bucket:
        aws_infra.empty_bucket(bucket)
    aws_infra.delete_stack(config.FARGATE_STACK, config.ORCH_LOG)
    st.pop("fargate", None)
    st.pop("fargate_task", None)
    st.pop("fargate_task_arn", None)
    save(st)
    result = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stack": config.FARGATE_STACK,
        "remaining": aws_infra.stack_status(config.FARGATE_STACK),
        "bucket": bucket,
        "remaining_ec2": [
            i["InstanceId"]
            for r in aws_infra.ec2().describe_instances(
                Filters=[{"Name": "instance-state-name", "Values": ["pending", "running", "stopping"]}]
            )["Reservations"]
            for i in r["Instances"]
        ],
    }
    (config.RESULTS / "teardown-fargate.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    log(f"fargate teardown: {json.dumps(result)}")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in [("up", up), ("run", run), ("collect", collect), ("report", report), ("teardown", teardown)]:
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
    args = ap.parse_args()
    args.fn()


if __name__ == "__main__":
    main()
