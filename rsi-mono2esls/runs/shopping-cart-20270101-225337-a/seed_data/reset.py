"""Reset an explicitly selected benchmark database. Never defaults to a shared table."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
from time import monotonic, sleep
from uuid import NAMESPACE_URL, uuid5

sys.dont_write_bytecode = True
from catalog import FIXTURE_ACCOUNT_PREFIX, LOAD_ACCOUNT_PREFIX, login_accounts, products

ROOT = Path(__file__).resolve().parents[1]
LOGICAL_TABLE = "shopping-cart-monolith"
REGION = "us-east-1"


class BackendUnavailable(RuntimeError):
    """No safely addressable compatible reset backend (not a failed purge)."""


def table_name(base_url=None):
    from rsi_mono2esls.aws_ops.snapshot_reset import resolve_table_name

    def mapped(mapping):
        if not isinstance(mapping, dict) or not all(isinstance(v, str) and v.strip() for v in mapping.values()):
            raise ValueError("DynamoDB table map must map logical names to nonempty strings")
        name = resolve_table_name(LOGICAL_TABLE, ":unmapped:", mapping)
        if name.startswith(":unmapped:"):
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", name):
            raise ValueError("invalid mapped DynamoDB physical table name")
        return name

    if raw := os.getenv("RSI_TABLE_MAP_JSON"):
        name = mapped(json.loads(raw))
        if name is None:
            raise BackendUnavailable(f"RSI_TABLE_MAP_JSON has no mapping for {LOGICAL_TABLE}")
        return name
    if explicit := os.getenv("DYNAMODB_TABLE_NAME"):
        return explicit
    if base_url:
        # Only adopt deployment outputs when their ALB matches the actual HTTP target.
        for filename in ("cdk_outputs.json", "stack_outputs.json", "cdk-outputs.json"):
            file = ROOT / "baseline_infra" / filename
            if not file.is_file():
                continue
            outputs = json.loads(file.read_text(encoding="utf-8"))
            for block in (outputs, *[v for v in outputs.values() if isinstance(v, dict)]):
                urls = [str(v).rstrip("/") for k, v in block.items() if str(k).lower() in ("alburl", "baseurl")]
                if base_url.rstrip("/") not in urls:
                    continue
                for key, raw_map in block.items():
                    if "tablesjson" in key.lower():
                        mapping = json.loads(raw_map) if isinstance(raw_map, str) else raw_map
                        if name := mapped(mapping):
                            return name
    raise BackendUnavailable("no explicit DynamoDB table/map for this target")


def synthetic_password():
    # Unprivileged test accounts only; never use the default on non-benchmark environments.
    return os.getenv("RSI_SEED_PASSWORD") or "Rsi-BenchmarkOnly-A2!2027"


def hash_fixture_password(password):
    # Werkzeug 3 PBKDF2 hash serialization; the application verifies via its standard library.
    salt = secrets.token_hex(8)
    rounds = 600_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), rounds).hex()
    return f"pbkdf2:sha256:{rounds}${salt}${digest}"


def ddb_reset(name, region, workers):
    import boto3
    from boto3.dynamodb.conditions import Attr
    from botocore.config import Config
    from botocore.exceptions import ClientError, NoCredentialsError
    from rsi_mono2esls.aws_ops.snapshot_reset import fast_purge_dynamodb_tables

    endpoint = os.getenv("RSI_DYNAMODB_ENDPOINT_URL")
    options = {"region_name": region, "endpoint_url": endpoint,
               "config": Config(retries={"mode": "standard", "total_max_attempts": 8})}
    session = boto3.Session()
    ddb = session.client("dynamodb", **options)
    try:
        shape = ddb.describe_table(TableName=name)["Table"]
    except NoCredentialsError as exc:
        raise BackendUnavailable("DynamoDB credentials are unavailable") from exc
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"ResourceNotFoundException", "AccessDenied", "AccessDeniedException"}:
            raise BackendUnavailable(f"mapped DynamoDB table is unavailable ({code})") from exc
        raise
    if ({k["KeyType"]: k["AttributeName"] for k in shape["KeySchema"]} != {"HASH": "pk", "RANGE": "sk"}
            or any(a["AttributeType"] != "S" for a in shape["AttributeDefinitions"] if a["AttributeName"] in {"pk", "sk"})):
        raise BackendUnavailable("mapped table is not the source pk/sk DynamoDB schema")

    tag = os.getenv("RSI_RUN_TAG", "")
    fast_deleted = 0
    # The in-region helper preserves both DETAIL and TOTAL under PRODUCT# and all
    # accounts under USER#. The exact pass removes TOTAL and benchmark-created accounts.
    if tag and not endpoint:
        result = fast_purge_dynamodb_tables([{"table_name": name, "key_names": ["pk", "sk"],
                                             "preserve_key_prefixes": ["PRODUCT#", "USER#"]}],
                                            run_tag=tag, region=region, max_workers=workers, boto_session=session)
        fast_deleted = result.get("total_deleted", 0)

    def table():
        # Each writer thread gets its own resource; boto3 resources are not thread-safe.
        return boto3.session.Session().resource("dynamodb", **options).Table(name)

    def scan(filter_expression, projection, names):
        current = {"FilterExpression": filter_expression, "ProjectionExpression": projection,
                   "ExpressionAttributeNames": names, "ConsistentRead": True}
        db_table = table()
        while True:
            page = db_table.scan(**current)
            yield from page.get("Items", [])
            if not page.get("LastEvaluatedKey"):
                break
            current["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    names = {"#p": "pk", "#s": "sk"}
    immovable = ((Attr("pk").begins_with("PRODUCT#") & Attr("sk").eq("DETAIL"))
                 | (Attr("pk").begins_with("USER#") & Attr("sk").eq("PROFILE")))
    mutable = (Attr("pk").begins_with("cart#") | Attr("pk").begins_with("user#")
               | (Attr("pk").begins_with("PRODUCT#") & Attr("sk").eq("TOTAL")))
    for prefix in (FIXTURE_ACCOUNT_PREFIX, LOAD_ACCOUNT_PREFIX, "rsi-functional-"):
        mutable |= Attr("pk").begins_with(f"USER#{prefix}") & Attr("sk").eq("PROFILE")
    to_delete = list(scan(mutable, "#p, #s", names))
    present = {(row["pk"], row["sk"]) for row in scan(immovable, "#p, #s", names)}
    # Product prices are already Decimal, not Python float. Never rewrite existing static rows.
    catalog = [{"pk": f"PRODUCT#{p['id']}", "sk": "DETAIL", **p} for p in products()]
    installs = [row for row in catalog if (row["pk"], row["sk"]) not in present]
    for creds in login_accounts(synthetic_password()):
        username = creds["username"]
        pk = f"USER#{username}"
        if (pk, "PROFILE") not in present:
            installs.append({"pk": pk, "sk": "PROFILE", "id": str(uuid5(NAMESPACE_URL, "rsi-shopping-cart:" + username)),
                             "username": username, "password": creds["password"], "email": None,
                             "created_at": datetime.now(timezone.utc).isoformat()})

    def batch(items, operation):
        with table().batch_writer() as writer:
            for item in items:
                if operation == "delete":
                    writer.delete_item(Key=item)
                else:
                    if "password" in item:
                        item = dict(item)
                        item["password_hash"] = hash_fixture_password(item.pop("password"))
                    writer.put_item(Item=item)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        for rows, operation in ((to_delete, "delete"), (installs, "put")):
            for _ in executor.map(partial(batch, operation=operation), (rows[i:i + 25] for i in range(0, len(rows), 25))):
                pass

    return {"backend": "dynamodb", "table": name, "deleted": fast_deleted + len(to_delete), "installed": len(installs)}


def pg_reset(url):
    from rsi_mono2esls.aws_ops.snapshot_reset import reset_postgres_via_sql

    tables = [name.strip() for name in os.getenv("RSI_RESET_PG_TABLES", "").split(",") if name.strip()]
    if not tables:
        raise BackendUnavailable("RSI_DATABASE_URL is set but RSI_RESET_PG_TABLES is missing")
    sql = os.getenv("RSI_PG_SEED_SQL")
    seed_path = Path(sql).resolve(strict=True) if sql else None
    try:
        result = reset_postgres_via_sql(url, tables, seed_sql_path=seed_path)
    except Exception as exc:
        raise RuntimeError(f"PostgreSQL reset could not run ({type(exc).__name__})") from None
    if not result.get("ok"):
        raise RuntimeError(f"PostgreSQL reset failed at {result.get('step', 'validation')}; check the remote DB setup")
    return {"backend": "postgresql", "truncated_tables": result["truncated_tables"], "seed_reloaded": result["seed_reloaded"]}


def ssm_reset(instance, region):
    import boto3
    from botocore.exceptions import ClientError

    directory = os.environ.get("RSI_RESET_SSM_REMOTE_DIR", "")
    env_file = os.environ.get("RSI_RESET_SSM_ENV_FILE", "")
    if not directory.startswith("/") or not env_file.startswith("/"):
        raise ValueError("SSM reset requires absolute Linux RSI_RESET_SSM_REMOTE_DIR and RSI_RESET_SSM_ENV_FILE")
    # The SSM request contains paths only. The URL/password remains on the remote host.
    command = (f"set -eu; cd {shlex.quote(directory)}; set -a; . {shlex.quote(env_file)}; set +a; "
               "python3 -B seed_data/reset.py --no-ssm")
    client = boto3.Session(region_name=region).client("ssm")
    sent = client.send_command(InstanceIds=[instance], DocumentName="AWS-RunShellScript",
                               Parameters={"commands": [command], "executionTimeout": ["540"]}, TimeoutSeconds=550)
    command_id = sent["Command"]["CommandId"]
    deadline = monotonic() + 560
    while monotonic() < deadline:
        try:
            inv = client.get_command_invocation(CommandId=command_id, InstanceId=instance)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvocationDoesNotExist":
                raise
        else:
            status = inv["Status"]
            if status == "Success":
                return {"backend": "ssm", "command_id": command_id}
            if status not in {"Pending", "InProgress", "Delayed", "Cancelling"}:
                raise RuntimeError(f"SSM reset {command_id} ended with {status}")
        sleep(2)
    raise TimeoutError(f"SSM reset {command_id} exceeded 560s")


def reset_snapshot(base_url=None, *, table=None, region=None, workers=8, no_ssm=False):
    region = region or os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or REGION
    if not no_ssm and (instance := os.getenv("RSI_RESET_SSM_INSTANCE_ID")):
        return ssm_reset(instance, region)
    if url := os.getenv("RSI_DATABASE_URL"):
        return pg_reset(url)
    return ddb_reset(table or table_name(base_url), region, workers)


def tenant_keys():
    raw = os.getenv("RSI_TENANT_KEYS_JSON", "{}")
    values = json.loads(raw)
    if not isinstance(values, dict):
        raise ValueError("RSI_TENANT_KEYS_JSON must be an object")
    # The native shopping cart has neither tenant keys nor a ping-key API. Adapters
    # can supply actual deployment keys without creating misleading placeholders.
    for field, variable in (("ping_key", "RSI_PING_KEY"), ("api_key", "RSI_API_KEY")):
        if field not in values and (value := os.getenv(variable)):
            values[field] = value
    return values


def write_private_json(path, payload):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{secrets.token_hex(6)}.tmp")
    try:
        with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("BASE_URL"))
    parser.add_argument("--table")
    parser.add_argument("--region")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--no-ssm", action="store_true")
    parser.add_argument("--keys-file")
    args = parser.parse_args(argv)
    if args.workers < 1 or (args.table and not re.fullmatch(r"[A-Za-z0-9_.-]+", args.table)):
        parser.error("invalid --table or --workers")
    result = reset_snapshot(args.base_url, table=args.table, region=args.region, workers=args.workers, no_ssm=args.no_ssm)
    if args.keys_file:
        write_private_json(args.keys_file, tenant_keys())
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
