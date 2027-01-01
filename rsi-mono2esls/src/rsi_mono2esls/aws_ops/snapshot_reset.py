"""Seed data snapshot resetter before each formal load point (A2 / Q1.2 / E3 / V8-OPT-3).

Ships reusable helpers so A2 never hand-writes slow 1-row-at-a-time DynamoDB deletes or
hardcodes DynamoDB-only assumptions on PostgreSQL applications:
  - ``batch_delete_dynamodb_table``: true 25-item ``batch_write_item`` deletes with UnprocessedItems retry
  - ``reset_postgres_via_sql``: ``TRUNCATE ... RESTART IDENTITY CASCADE`` + optional seed SQL reload
  - Standard env contract for heterogeneous artifacts: ``RSI_TABLE_MAP_JSON``, ``RSI_DATABASE_URL``
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any


def batch_delete_dynamodb_table(
    table_name: str,
    key_names: list[str],
    *,
    region: str = "us-east-1",
    boto_session: Any | None = None,
    dynamodb_client: Any | None = None,
    max_retries: int = 8,
    max_workers: int = 1,
) -> int:
    """V8-OPT-3: Delete all items in ``table_name`` using 25-item ``batch_write_item`` batches.

    Set ``max_workers > 1`` (e.g. 4–8) to flush 25-item delete batches concurrently on large tables.
    """
    import concurrent.futures

    if dynamodb_client is None:
        import boto3

        sess = boto_session or boto3.Session(region_name=region)
        ddb = sess.client("dynamodb")
    else:
        ddb = dynamodb_client

    proj_expr = ", ".join(f"#k{i}" for i in range(len(key_names)))
    expr_names = {f"#k{i}": k for i, k in enumerate(key_names)}

    deleted = 0
    pending: list[dict[str, Any]] = []
    batches: list[list[dict[str, Any]]] = []
    scan_kwargs: dict[str, Any] = {
        "TableName": table_name,
        "ProjectionExpression": proj_expr,
        "ExpressionAttributeNames": expr_names,
    }

    def _flush(reqs: list[dict[str, Any]]) -> int:
        if not reqs:
            return 0
        unprocessed = {table_name: reqs}
        attempt = 0
        while unprocessed.get(table_name):
            resp = ddb.batch_write_item(RequestItems=unprocessed)
            unprocessed = resp.get("UnprocessedItems") or {}
            if unprocessed.get(table_name):
                attempt += 1
                if attempt > max_retries:
                    raise RuntimeError(
                        f"batch_delete_dynamodb_table({table_name}) exceeded max_retries with "
                        f"{len(unprocessed[table_name])} unprocessed items"
                    )
                time.sleep(min(2.0, 0.05 * (2 ** attempt)))
        return len(reqs)

    while True:
        resp = ddb.scan(**scan_kwargs)
        for item in resp.get("Items") or []:
            key = {k: item[k] for k in key_names if k in item}
            if len(key) == len(key_names):
                pending.append({"DeleteRequest": {"Key": key}})
                if len(pending) == 25:
                    if int(max_workers) > 1:
                        batches.append(pending)
                    else:
                        deleted += _flush(pending)
                    pending = []
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key

    if pending:
        if int(max_workers) > 1:
            batches.append(pending)
        else:
            deleted += _flush(pending)

    if batches:
        workers = max(1, min(int(max_workers), len(batches)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for n in pool.map(_flush, batches):
                deleted += n
    return deleted


def fast_recreate_dynamodb_table(
    table_name: str,
    *,
    region: str = "us-east-1",
    boto_session: Any | None = None,
    dynamodb_client: Any | None = None,
    poll_s: float = 2.0,
    max_wait_s: float = 180.0,
) -> dict[str, Any]:
    """V10.6: Fast-reset a bloated DynamoDB table via delete+recreate while preserving schema, GSIs, and tags.

    Turns 15–30 min sequential ``batch_write_item`` deletes on 100k+ item tables into ~15–35 s.
    """
    if dynamodb_client is None:
        import boto3

        sess = boto_session or boto3.Session(region_name=region)
        ddb = sess.client("dynamodb")
    else:
        ddb = dynamodb_client

    t0 = time.monotonic()
    desc = ddb.describe_table(TableName=table_name)["Table"]
    tags: list[dict[str, str]] = []
    if desc.get("TableArn"):
        try:
            tags = list(ddb.list_tags_of_resource(ResourceArn=desc["TableArn"]).get("Tags") or [])
        except Exception:
            tags = []

    gsis: list[dict[str, Any]] = []
    for g in desc.get("GlobalSecondaryIndexes") or []:
        g_spec: dict[str, Any] = {
            "IndexName": g["IndexName"],
            "KeySchema": g["KeySchema"],
            "Projection": g["Projection"],
        }
        if (desc.get("BillingModeSummary") or {}).get("BillingMode") == "PROVISIONED" and g.get("ProvisionedThroughput"):
            pt = g["ProvisionedThroughput"]
            g_spec["ProvisionedThroughput"] = {
                "ReadCapacityUnits": pt["ReadCapacityUnits"],
                "WriteCapacityUnits": pt["WriteCapacityUnits"],
            }
        gsis.append(g_spec)

    billing = (desc.get("BillingModeSummary") or {}).get("BillingMode") or "PAY_PER_REQUEST"
    ddb.delete_table(TableName=table_name)
    max_attempts = max(1, int(max_wait_s / max(poll_s, 0.1)))
    ddb.get_waiter("table_not_exists").wait(TableName=table_name, WaiterConfig={"Delay": poll_s, "MaxAttempts": max_attempts})

    create_kwargs: dict[str, Any] = {
        "TableName": table_name,
        "KeySchema": desc["KeySchema"],
        "AttributeDefinitions": desc["AttributeDefinitions"],
        "BillingMode": billing,
    }
    if billing == "PROVISIONED" and desc.get("ProvisionedThroughput"):
        pt = desc["ProvisionedThroughput"]
        create_kwargs["ProvisionedThroughput"] = {
            "ReadCapacityUnits": pt["ReadCapacityUnits"],
            "WriteCapacityUnits": pt["WriteCapacityUnits"],
        }
    if gsis:
        create_kwargs["GlobalSecondaryIndexes"] = gsis
    if tags:
        create_kwargs["Tags"] = tags
    ddb.create_table(**create_kwargs)
    ddb.get_waiter("table_exists").wait(TableName=table_name, WaiterConfig={"Delay": poll_s, "MaxAttempts": max_attempts})

    deadline = t0 + max_wait_s
    while time.monotonic() < deadline:
        st = ddb.describe_table(TableName=table_name)["Table"]
        g_states = [g.get("IndexStatus") for g in (st.get("GlobalSecondaryIndexes") or [])]
        if st.get("TableStatus") == "ACTIVE" and all(s == "ACTIVE" for s in g_states):
            return {
                "ok": True,
                "table_name": table_name,
                "billing_mode": billing,
                "gsis_preserved": [g["IndexName"] for g in gsis],
                "tags_preserved": len(tags),
                "elapsed_s": round(time.monotonic() - t0, 2),
            }
        time.sleep(poll_s)

    raise TimeoutError(f"fast_recreate_dynamodb_table({table_name}) timed out waiting for ACTIVE status")


def reset_postgres_via_sql(
    database_url: str,
    tables_to_truncate: list[str],
    *,
    seed_sql_path: Path | None = None,
    runner: Any | None = None,
) -> dict[str, Any]:
    """V8-OPT-3: Reset PostgreSQL seed state via TRUNCATE ... RESTART IDENTITY CASCADE + optional seed SQL."""
    safe_tables = [t.strip() for t in tables_to_truncate if t and t.strip()]
    if not safe_tables:
        return {"ok": False, "error": "tables_to_truncate is empty"}
    for t in safe_tables:
        if not all(ch.isalnum() or ch in ("_", ".") for ch in t):
            raise ValueError(f"Unsafe table identifier: {t!r}")

    quoted = ", ".join(safe_tables)
    sql = f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE;"
    cmd = ["psql", database_url, "-v", "ON_ERROR_STOP=1", "-c", sql]
    exec_fn = runner or subprocess.run
    proc = exec_fn(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or proc.stdout).strip(), "step": "truncate"}

    if seed_sql_path and seed_sql_path.is_file():
        seed_cmd = ["psql", database_url, "-v", "ON_ERROR_STOP=1", "-f", str(seed_sql_path)]
        sproc = exec_fn(seed_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if sproc.returncode != 0:
            return {"ok": False, "error": (sproc.stderr or sproc.stdout).strip(), "step": "seed"}

    return {"ok": True, "truncated_tables": safe_tables, "seed_reloaded": bool(seed_sql_path and seed_sql_path.is_file())}


def _lookup_table_map(mapping: dict[str, Any], logical_name: str) -> str | None:
    """V10.7.2: Match table keys exactly, case-insensitively, or across singular/plural variants."""
    if logical_name in mapping and mapping[logical_name]:
        return str(mapping[logical_name])
    target_l = logical_name.strip().lower()
    variants = {target_l, target_l.rstrip("s"), f"{target_l}s"}
    for k, v in mapping.items():
        if not v:
            continue
        kl = str(k).strip().lower()
        if kl in variants or kl.rstrip("s") == target_l.rstrip("s"):
            return str(v)
    return None


def resolve_table_name(logical_name: str, table_prefix: str = "", table_map: dict[str, str] | None = None) -> str:
    """V8-OPT-3 / V10.7.2: Resolve heterogeneous artifact table name via explicit map, RSI_TABLE_MAP_JSON, or prefix."""
    if table_map:
        hit = _lookup_table_map(table_map, logical_name)
        if hit is not None:
            return hit
    raw_env = os.environ.get("RSI_TABLE_MAP_JSON", "").strip()
    if raw_env:
        try:
            env_map = json.loads(raw_env)
            if isinstance(env_map, dict):
                hit = _lookup_table_map(env_map, logical_name)
                if hit is not None:
                    return hit
        except Exception:
            pass
    return f"{table_prefix}{logical_name}" if table_prefix else logical_name


def fast_purge_dynamodb_tables(
    tables: list[str | dict[str, Any]],
    *,
    run_tag: str = "",
    region: str = "us-east-1",
    prefer_in_region_lambda: bool = True,
    max_workers: int = 8,
    boto_session: Any | None = None,
    dynamodb_client: Any | None = None,
    lambda_client: Any | None = None,
) -> dict[str, Any]:
    """V11.2: Fast multi-table DynamoDB purge using the in-region `rsi-loadprobe` Lambda (<2ms RTT),
    with transparent fallback to local multi-threaded ``batch_delete_dynamodb_table``.

    ``tables`` accepts either table name strings or dicts:
    ``{"table_name": "...", "key_names": [...], "preserve_key_prefixes": [...], "preserve_values": [...]}``.
    Automatically picks up ``RSI_RUN_TAG`` from environment when ``run_tag`` is omitted.
    """
    if not tables:
        return {"ok": True, "execution_location": "noop", "total_deleted": 0, "tables": {}}

    eff_tag = (run_tag or os.environ.get("RSI_RUN_TAG", "")).strip()
    if prefer_in_region_lambda and (eff_tag or lambda_client is not None) and dynamodb_client is None:
        try:
            from rsi_mono2esls.aws_ops.in_region_loadgen import purge_dynamodb_tables_in_region

            res = purge_dynamodb_tables_in_region(
                eff_tag or "default",
                tables,
                region=region,
                lambda_client=lambda_client,
            )
            if isinstance(res, dict) and res.get("ok"):
                return res
        except Exception as exc:
            fallback_reason = f"{type(exc).__name__}: {exc}"
        else:
            fallback_reason = "in_region_lambda_returned_not_ok"
    else:
        fallback_reason = "local_requested"

    t0 = time.perf_counter()
    if dynamodb_client is None:
        import boto3

        sess = boto_session or boto3.Session(region_name=region)
        ddb = sess.client("dynamodb")
    else:
        ddb = dynamodb_client

    out_tables: dict[str, Any] = {}
    total_deleted = 0
    ok_all = True
    for spec in tables:
        ts = time.perf_counter()
        if isinstance(spec, str):
            spec = {"table_name": spec}
        tname = str(spec["table_name"])
        key_names = list(spec.get("key_names") or [])
        if not key_names:
            try:
                desc = ddb.describe_table(TableName=tname)["Table"]
                key_names = [ks["AttributeName"] for ks in (desc.get("KeySchema") or [])]
            except Exception as exc:
                ok_all = False
                out_tables[tname] = {"ok": False, "error": str(exc), "deleted": 0}
                continue
        preserve_prefixes = [str(p) for p in (spec.get("preserve_key_prefixes") or []) if p]
        preserve_values = {str(v) for v in (spec.get("preserve_values") or []) if v}
        if preserve_prefixes or preserve_values:
            # Filtered local delete preserving static seed keys
            proj_expr = ", ".join(f"#k{i}" for i in range(len(key_names)))
            expr_names = {f"#k{i}": k for i, k in enumerate(key_names)}
            kw: dict[str, Any] = {
                "TableName": tname,
                "ProjectionExpression": proj_expr,
                "ExpressionAttributeNames": expr_names,
            }
            to_del: list[dict[str, Any]] = []
            preserved = 0
            while True:
                resp = ddb.scan(**kw)
                for item in resp.get("Items") or []:
                    key = {k: item[k] for k in key_names if k in item}
                    if len(key) != len(key_names):
                        continue
                    av = key[key_names[0]]
                    pk_str = str(av.get("S") or av.get("N") or av.get("B") or "") if isinstance(av, dict) else ""
                    if pk_str in preserve_values or any(pk_str.startswith(pf) for pf in preserve_prefixes):
                        preserved += 1
                        continue
                    to_del.append({"DeleteRequest": {"Key": key}})
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
                kw["ExclusiveStartKey"] = lek
            deleted = 0
            for i in range(0, len(to_del), 25):
                chunk = to_del[i : i + 25]
                unproc = {tname: chunk}
                for att in range(8):
                    r = ddb.batch_write_item(RequestItems=unproc)
                    unproc = r.get("UnprocessedItems") or {}
                    if not unproc.get(tname):
                        break
                    time.sleep(min(2.0, 0.05 * (2 ** att)))
                deleted += len(chunk)
            total_deleted += deleted
            out_tables[tname] = {
                "ok": True,
                "mode": "local_filtered_batch_delete",
                "deleted": deleted,
                "preserved": preserved,
                "elapsed_s": round(time.perf_counter() - ts, 3),
            }
        else:
            deleted = batch_delete_dynamodb_table(
                tname,
                key_names,
                region=region,
                boto_session=boto_session,
                dynamodb_client=ddb,
                max_workers=max(1, int(max_workers)),
            )
            total_deleted += deleted
            out_tables[tname] = {
                "ok": True,
                "mode": "local_parallel_batch_delete",
                "deleted": deleted,
                "preserved": 0,
                "elapsed_s": round(time.perf_counter() - ts, 3),
            }

    return {
        "ok": ok_all,
        "execution_location": "local_fallback",
        "fallback_reason": fallback_reason,
        "total_deleted": total_deleted,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "tables": out_tables,
    }


def reset_seed_state(
    strategy: str,
    reset_script: Path | None = None,
    s3_bucket_to_clear: str | None = None,
    s3_prefix: str = "uploads/",
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Reset application data to the frozen A2 seed snapshot prior to a formal load point."""
    actions_taken: list[str] = []

    if strategy == "annotated_delta":
        return {"ok": True, "strategy": strategy, "actions": ["annotated_delta_only"]}

    if reset_script and reset_script.is_file():
        proc = subprocess.run(
            [str(reset_script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
        if proc.returncode != 0:
            return {"ok": False, "strategy": strategy, "error": proc.stderr.strip()}
        actions_taken.append(f"ran:{reset_script.name}")

    if s3_bucket_to_clear:
        import boto3

        sess = boto_session or boto3.Session()
        s3 = sess.client("s3")
        paginator = s3.get_paginator("list_objects_v2")
        deleted = 0
        for page in paginator.paginate(Bucket=s3_bucket_to_clear, Prefix=s3_prefix):
            objs = [{"Key": o["Key"]} for o in (page.get("Contents") or [])]
            if objs:
                s3.delete_objects(Bucket=s3_bucket_to_clear, Delete={"Objects": objs})
                deleted += len(objs)
        actions_taken.append(f"s3_deleted:{deleted}")

    return {"ok": True, "strategy": strategy, "actions": actions_taken}
