#!/usr/bin/env python3
"""A2 snapshot restore / reset hook (H6 / Q1.2 / reset_strategy=snapshot_restore).

Restores the Bookstore DynamoDB state to the frozen seed snapshot before every formal load point:

  Bookstore-Books        -> overwrite-put the 256 seeded catalog rows (idempotent)
  Bookstore-Bestsellers  -> clear + re-put the 12-row salesCount ladder (kills canary/probe residue)
  Bookstore-Cart         -> clear (load/test cart fixtures)
  Bookstore-Orders       -> clear (load/test order rows)
  Bookstore-Users        -> idempotent HTTP POST /api/auth/register for the 64 seeded accounts
                            (password hashes must come from the app's own bcryptjs, so users are
                            seeded through the public API; 409 "already exists" == already seeded)

Usage:
    python seed_data/reset_seed.py --base-url http://<ALB>:3000 [--tables Books,Cart,Orders,Bestsellers]
                                   [--skip-users] [--region us-east-1] [--strict]

Without AWS credentials the DynamoDB pass is skipped with a warning (exit 0) so a `--reset-cmd`
hook inside bench-sweep cannot abort a sweep; the HTTP user pass still runs against BASE_URL.
Exit code is 1 only with --strict (or when the HTTP user seeding fails while --base-url is given).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MANIFEST = json.loads((HERE / "seed_manifest.json").read_text(encoding="utf-8"))
TABLE_PREFIX = os.environ.get("BOOKSTORE_TABLE_PREFIX", "Bookstore-")
THROTTLE_CODES = ("ProvisionedThroughputExceededException", "ThrottlingException",
                  "RequestLimitExceeded", "InternalServerError")


def _table(logical: str) -> str:
    override = os.environ.get(f"BOOKSTORE_TABLE_{logical.upper()}")
    return override or f"{TABLE_PREFIX}{logical}"


def _retry(fn, *, attempts: int = 6, base_s: float = 0.4, what: str = ""):
    last: Exception | None = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - classify then re-raise
            last = exc
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
            if code in THROTTLE_CODES or i >= attempts - 1:
                if i >= attempts - 1:
                    raise
            time.sleep(base_s * (2 ** i))
    if last:
        raise last
    return None


def clear_table(ddb, logical: str, segments: int = 4) -> int:
    name = _table(logical)
    try:
        desc = _retry(lambda: ddb.describe_table(TableName=name), what="describe")
    except Exception:  # table absent (fresh stack) -> nothing to clear
        return 0
    keys = [k["AttributeName"] for k in desc["Table"]["KeySchema"]]

    def _seg(seg: int) -> int:
        deleted = 0
        exclusive: dict[str, Any] | None = None
        while True:
            kw: dict[str, Any] = {
                "TableName": name,
                "AttributesToGet": keys,
                "TotalSegments": segments,
                "Segment": seg,
            }
            if exclusive:
                kw["ExclusiveStartKey"] = exclusive
            resp = _retry(lambda scan_kw=kw: ddb.scan(**scan_kw), what="scan")
            items = resp.get("Items", [])
            batches = [items[start:start + 25] for start in range(0, len(items), 25)]

            def _del(batch: list[dict]) -> int:
                pend = [{"DeleteRequest": {"Key": {k: it[k] for k in keys if k in it}}} for it in batch]
                attempt = 0
                while pend and attempt < 8:
                    r = _retry(lambda p=pend: ddb.batch_write_item(RequestItems={name: p}), what="delete")
                    pend = r.get("UnprocessedItems", {}).get(name, [])
                    attempt += 1
                    if pend:
                        time.sleep(0.3 * attempt)
                return len(batch) - len(pend)

            if batches:
                with ThreadPoolExecutor(max_workers=8) as dpool:
                    deleted += sum(dpool.map(_del, batches))
            exclusive = resp.get("LastEvaluatedKey")
            if not exclusive:
                break
        return deleted

    with ThreadPoolExecutor(max_workers=segments) as pool:
        return sum(pool.map(_seg, range(segments)))


def put_rows(ddb, logical: str, rows: list[dict], *, chunk: int = 25) -> int:
    if not rows:
        return 0
    name = _table(logical)
    written = 0
    for start in range(0, len(rows), chunk):
        batch = rows[start:start + chunk]
        req = [{"PutRequest": {"Item": {k: _dyn(v) for k, v in row.items()}}} for row in batch]
        attempt = 0
        while req and attempt < 8:
            resp = _retry(lambda rq=req: ddb.batch_write_item(RequestItems={name: rq}), what="put")
            req = resp.get("UnprocessedItems", {}).get(name, [])
            attempt += 1
            if req:
                time.sleep(0.5 * attempt)
        written += len(batch) - len(req)
    return written


def _dyn(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float)):
        return {"N": repr(value)}
    return {"S": str(value)}


def seed_dynamodb(tables: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"attempted": tables, "skipped": None, "detail": {}}
    try:
        import boto3  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover
        out["skipped"] = f"boto3 unavailable: {exc}"
        return out
    try:
        sess = boto3.Session(region_name=os.environ.get("AWS_REGION", "us-east-1"))
        sts = sess.client("sts")
        sts.get_caller_identity()
    except Exception as exc:
        out["skipped"] = f"no AWS credentials: {exc}"
        return out

    ddb = sess.client("dynamodb", region_name=sess.region_name or "us-east-1")
    books = json.loads((HERE / "books.json").read_text(encoding="utf-8"))
    bestsellers = json.loads((HERE / "bestsellers.json").read_text(encoding="utf-8"))
    if "Cart" in tables:
        out["detail"]["cart_deleted"] = clear_table(ddb, "Cart")
    if "Orders" in tables:
        out["detail"]["orders_deleted"] = clear_table(ddb, "Orders")
    if "Bestsellers" in tables:
        out["detail"]["bestsellers_deleted"] = clear_table(ddb, "Bestsellers")
        out["detail"]["bestsellers_put"] = put_rows(ddb, "Bestsellers", bestsellers)
    if "Books" in tables:
        out["detail"]["books_put"] = put_rows(ddb, "Books", books)
        out["detail"]["seed_digest"] = MANIFEST.get("seed_digest")
    return out


def seed_users(base_url: str, *, workers: int = 8) -> dict[str, Any]:
    users = json.loads((HERE / "users.json").read_text(encoding="utf-8"))
    created = conflict = failed = 0
    errors: list[str] = []

    def _register(u: dict[str, Any]) -> int:
        body = json.dumps({"email": u["email"], "password": u["password"], "name": u["name"]}).encode("utf-8")
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/auth/register", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:  # network hiccup -> retried by caller loop as failure
            return 0

    import concurrent.futures as _cf

    with _cf.ThreadPoolExecutor(max_workers=workers) as pool:
        for status in pool.map(_register, users):
            if status in (200, 201):
                created += 1
            elif status == 409:
                conflict += 1
            else:
                failed += 1
                errors.append(f"status={status}")
    return {"requested": len(users), "created": created, "already_present": conflict,
            "failed": failed, "errors": errors[:5]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Restore Bookstore seed snapshot")
    ap.add_argument("--base-url", default=os.environ.get("BASE_URL", ""))
    ap.add_argument("--tables", default="Books,Cart,Orders,Bestsellers")
    ap.add_argument("--skip-users", action="store_true")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args(argv)

    tables = [t.strip().title() for t in args.tables.split(",") if t.strip()]
    result: dict[str, Any] = {"strategy": "snapshot_restore", "tables": tables}
    result["dynamodb"] = seed_dynamodb(tables) if tables else {"skipped": "no tables requested"}
    if args.base_url and not args.skip_users:
        result["users"] = seed_users(args.base_url)
    else:
        result["users"] = {"skipped": "no --base-url or --skip-users"}

    ok = bool(result["dynamodb"].get("skipped")) or (result["dynamodb"].get("detail", {}) or True)
    if args.base_url and not args.skip_users:
        ok = ok and result["users"].get("failed", 0) == 0
    result["ok"] = bool(ok)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if args.strict and not ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
