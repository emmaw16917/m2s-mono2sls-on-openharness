"""Bookstore reset for dedicated benchmark resources. Never guesses physical table names."""
import argparse
import json
import os
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True
from catalog import catalog

WS = Path(__file__).resolve().parents[1]
KEYS = {
    'Books': ['id'], 'Cart': ['customerId', 'bookId'], 'Orders': ['customerId', 'orderId'],
    'Users': ['userId'], 'Bestsellers': ['bookId'],
}
INDEXES = {'Books': ('category-index', 'category'), 'Users': ('email-index', 'email')}
DYNAMIC_EMAIL = re.compile(r'^a2\.(?:functional|traffic|point)\.[a-z0-9.-]+@example\.com$')


def region():
    return os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or 'us-east-1'


def mapped_tables(mapping):
    if not isinstance(mapping, dict):
        raise ValueError('RSI_TABLE_MAP_JSON must be a JSON object')
    result = {}
    for name in KEYS:
        aliases = {name.lower(), ('Bookstore-' + name).lower(), (name + '_TABLE').lower()}
        values = {v for k, v in mapping.items() if k.lower() in aliases and isinstance(v, str) and v}
        if len(values) > 1:
            raise ValueError(f'ambiguous DynamoDB mapping for {name}')
        if values:
            result[name] = values.pop()
    return result if set(result) == set(KEYS) and len(set(result.values())) == len(KEYS) else {}


def discover_table_map(base_url):
    if os.getenv('RSI_TABLE_MAP_JSON'):
        return mapped_tables(json.loads(os.environ['RSI_TABLE_MAP_JSON'], parse_float=Decimal))
    if not base_url:
        return {}
    from rsi_mono2esls.aws_ops.stage_a_accel import discover_baseline_outputs
    found = discover_baseline_outputs(WS)
    if found.get('base_url', '').rstrip('/') != base_url.rstrip('/'):
        return {}
    return mapped_tables(found.get('dynamodb_table_map') or {})


class DynamoReset:
    def __init__(self, table_map, aws_region=None):
        import boto3
        self.region = aws_region or region()
        self.tables = table_map
        self.session = boto3.Session(region_name=self.region)

    @classmethod
    def connect(cls, base_url=None):
        """Return None for absent, non-native or inaccessible layouts, before any write."""
        tables = discover_table_map(base_url)
        if not tables:
            return None
        from botocore.exceptions import BotoCoreError, ClientError
        db = cls(tables)

        def native(name):
            desc = db.ddb.describe_table(TableName=tables[name])['Table']
            schema = [(x['KeyType'], x['AttributeName']) for x in desc['KeySchema']]
            required = list(zip(('HASH', 'RANGE'), KEYS[name]))
            types = {x['AttributeName']: x['AttributeType'] for x in desc['AttributeDefinitions']}
            if dict(schema) != dict(required) or any(types.get(k) != 'S' for k in KEYS[name]):
                return False
            if name in INDEXES:
                index, key = INDEXES[name]
                return types.get(key) == 'S' and any(
                    g['IndexName'] == index and g['KeySchema'] == [{'AttributeName': key, 'KeyType': 'HASH'}]
                    and g['Projection']['ProjectionType'] == 'ALL'
                    for g in desc.get('GlobalSecondaryIndexes', ()))
            return True

        try:
            # Boto clients may be shared between threads; Session/resource objects may not.
            db.ddb = db.session.client('dynamodb')
            with ThreadPoolExecutor(max_workers=len(KEYS)) as ex:
                return db if all(list(ex.map(native, KEYS))) else None
        except (BotoCoreError, ClientError):
            return None

    def owns_user(self, user_id, email):
        """Bind a verified table layout to the actual target identity before writing."""
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            row = self.ddb.get_item(TableName=self.tables['Users'], ConsistentRead=True,
                                    Key={'userId': {'S': user_id}}, ProjectionExpression='email')
            return row.get('Item', {}).get('email', {}).get('S') == email
        except (BotoCoreError, ClientError):
            return False

    def _table(self, name):
        import boto3
        return boto3.Session(region_name=self.region).resource('dynamodb').Table(self.tables[name])

    def write(self, name, rows, workers=8):
        rows = list(rows)
        if not rows:
            return 0
        n = min(workers, (len(rows) + 24) // 25)

        def shard(idx):
            table = self._table(name)
            with table.batch_writer(overwrite_by_pkeys=KEYS[name]) as batch:
                for row in rows[idx::n]:
                    batch.put_item(Item=row)

        with ThreadPoolExecutor(max_workers=n) as ex:
            list(ex.map(shard, range(n)))
        return len(rows)

    def seed_catalog(self, visible_ids=None):
        desired = list(catalog())
        if visible_ids is None:
            existing = set()
            for page in self.ddb.get_paginator('scan').paginate(
                    TableName=self.tables['Books'], ProjectionExpression='id', ConsistentRead=True):
                existing.update(x['id']['S'] for x in page.get('Items', []))
        else:
            existing = set(visible_ids)
        return self.write('Books', (x for x in desired if x['id'] not in existing))

    def clean_dynamic_users(self):
        found = []
        for page in self.ddb.get_paginator('scan').paginate(
                TableName=self.tables['Users'], ProjectionExpression='userId, email', ConsistentRead=True):
            found.extend(x['userId']['S'] for x in page.get('Items', [])
                         if DYNAMIC_EMAIL.fullmatch(x.get('email', {}).get('S', '')))
        n = min(8, max(1, (len(found) + 24) // 25))

        def shard(idx):
            table = self._table('Users')
            with table.batch_writer(overwrite_by_pkeys=KEYS['Users']) as batch:
                for user_id in found[idx::n]:
                    batch.delete_item(Key={'userId': user_id})

        if found:
            with ThreadPoolExecutor(max_workers=n) as ex:
                list(ex.map(shard, range(n)))
        return len(found)

    def reset(self, *, prefer_in_region=True):
        from rsi_mono2esls.aws_ops.snapshot_reset import fast_purge_dynamodb_tables
        targets = [{'table_name': self.tables[k], 'key_names': KEYS[k]} for k in ('Cart', 'Orders', 'Bestsellers')]
        result = fast_purge_dynamodb_tables(targets, run_tag=os.environ.get('RSI_RUN_TAG', ''),
                                            region=self.region, prefer_in_region_lambda=prefer_in_region,
                                            max_workers=8, boto_session=self.session)
        if not result.get('ok'):
            raise RuntimeError('DynamoDB benchmark reset failed; inspect table configuration and permissions')
        return {'backend': 'dynamodb', 'purge': result, 'dynamic_users_removed': self.clean_dynamic_users()}


def postgres_tables(value=None):
    names = [x.strip() for x in (value or os.getenv('RSI_POSTGRES_TABLES', '')).split(',') if x.strip()]
    if not names or any(not re.fullmatch(r'[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?', x) for x in names):
        raise ValueError('set RSI_POSTGRES_TABLES to the dedicated mutable PostgreSQL tables')
    if any(x.rsplit('.', 1)[-1] in ('books', 'users', 'catalog') for x in names):
        raise ValueError('static users/catalog tables must not be truncated')
    return names


def postgres_local():
    from rsi_mono2esls.aws_ops.snapshot_reset import reset_postgres_via_sql
    dsn = os.environ['RSI_DATABASE_URL']
    seed = os.getenv('RSI_POSTGRES_SEED_SQL')
    result = reset_postgres_via_sql(dsn, postgres_tables(), seed_sql_path=Path(seed) if seed else None)
    if not result.get('ok'):
        raise RuntimeError('PostgreSQL reset failed; inspect the private execution host')
    return {'backend': 'postgres', **result}


def postgres_ssm(instance_id):
    """Run a pre-staged copy on Linux with SSM connectivity. The DSN never enters the command payload."""
    import boto3
    from botocore.exceptions import ClientError
    if not re.fullmatch(r'i-[0-9a-f]{8,17}|mi-[0-9a-f]{17}', instance_id):
        raise ValueError('invalid SSM managed node id')
    root = os.environ.get('RSI_SSM_WORKDIR', '/opt/rsi/bookstore')
    env_file = os.environ.get('RSI_SSM_ENV_FILE', '/etc/rsi/bookstore-reset.env')
    if not all(PurePosixPath(x).is_absolute() for x in (root, env_file)):
        raise ValueError('SSM working directory and environment file must be absolute POSIX paths')
    ssm = boto3.client('ssm', region_name=region())
    shell = ('set -eu; cd ' + shlex.quote(root) + '; set -a; . ' + shlex.quote(env_file)
             + '; set +a; exec python3 -B seed_data/reset.py --postgres-local')
    cmd = ssm.send_command(InstanceIds=[instance_id], DocumentName='AWS-RunShellScript', TimeoutSeconds=300,
                           Parameters={'commands': [shell], 'executionTimeout': ['540']})['Command']['CommandId']
    until = time.monotonic() + 570
    while time.monotonic() < until:
        try:
            state = ssm.get_command_invocation(CommandId=cmd, InstanceId=instance_id)['Status']
        except ClientError as exc:
            if exc.response.get('Error', {}).get('Code') != 'InvocationDoesNotExist':
                raise
            state = 'Pending'
        if state == 'Success':
            return {'backend': 'postgres', 'execution_location': 'ssm', 'command_id': cmd, 'ok': True}
        if state not in ('Pending', 'InProgress', 'Delayed', 'Cancelling'):
            raise RuntimeError(f'Private reset command {cmd} ended with {state}')
        time.sleep(2)
    raise TimeoutError(f'Private reset command {cmd} did not finish')


def reset_postgres_from_env():
    if os.getenv('RSI_SSM_INSTANCE_ID'):
        return postgres_ssm(os.environ['RSI_SSM_INSTANCE_ID'])
    return postgres_local() if os.getenv('RSI_DATABASE_URL') else None


def exported_keys():
    # Bookstore has no ping_key/API-key columns. Portability for explicit per-target handoff.
    return {field: os.environ[variable] for field, variable in
            (('ping_key', 'RSI_PING_KEY'), ('api_key', 'RSI_API_KEY')) if os.getenv(variable)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-url', default=os.getenv('BASE_URL'))
    p.add_argument('--postgres-local', action='store_true')
    p.add_argument('--no-in-region', action='store_true')
    p.add_argument('--keys-file', type=Path, help='optional explicit secret handoff path; do not commit it')
    args = p.parse_args(argv)
    if args.postgres_local:
        result = postgres_local()
    else:
        result = reset_postgres_from_env()
        if result is None:
            db = DynamoReset.connect(args.base_url)
            if db is None:
                p.error('no verified native benchmark table layout; pass RSI_TABLE_MAP_JSON or use prepare_point HTTP fallback')
            result = db.reset(prefer_in_region=not args.no_in_region)
            result['catalog_rows_inserted'] = db.seed_catalog()
    if args.keys_file:
        args.keys_file.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(args.keys_file.read_text(encoding='utf-8')) if args.keys_file.is_file() else {}
        data.update(exported_keys())
        with os.fdopen(os.open(args.keys_file, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(data, indent=2) + '\n')
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
