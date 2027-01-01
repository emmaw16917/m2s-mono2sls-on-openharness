#!/usr/bin/env python3
"""Reset only a verified, isolated benchmark backend and restore its deterministic fixture state."""
import argparse
import concurrent.futures as cf
import json
import os
import re
import shlex
import sys
import tempfile
import time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

sys.dont_write_bytecode = True
from fixtures import STAMP, credentials, generate, static_bookings, static_loyalty

WS = Path(__file__).resolve().parents[1]
ROLES = {'flight': 'id', 'booking': 'id', 'loyalty': 'id', 'users': 'sub'}


def table_names(raw):
    if not isinstance(raw, dict):
        raise ValueError('table mapping must be an object')
    result = {}
    for logical, physical in raw.items():
        if isinstance(physical, dict):
            physical = physical.get('table_name') or physical.get('name')
        normalized = re.sub(r'[^a-z]', '', logical.lower())
        role = next((r for r in ROLES if normalized in {r, r + 'table', r + 'tablename'}
                     or re.fullmatch(r'airline[-_]'+r+r'(?:[-_][a-z0-9_-]+)?', logical.lower())), None)
        if role and isinstance(physical, str) and physical:
            if role in result and result[role] != physical:
                raise ValueError(f'ambiguous mapping for {role}')
            result[role] = physical
    if set(result) != set(ROLES) or len(set(result.values())) != len(ROLES):
        return None  # e.g. single-table schema: do not guess physical tables or keys
    return result


def discover_tables(base_url):
    supplied = os.getenv('RSI_TABLE_MAP_JSON')
    if supplied:
        mapped_url = os.getenv('RSI_TABLE_MAP_BASE_URL')
        if mapped_url and (not base_url or mapped_url.rstrip('/') != base_url.rstrip('/')):
            raise ValueError('RSI_TABLE_MAP_BASE_URL does not match the requested target; refusing to reset')
        return table_names(json.loads(supplied))
    direct = {r: os.getenv(r.upper() + '_TABLE_NAME') for r in ROLES}
    if all(direct.values()):
        return table_names(direct)
    if base_url:
        # Only bind discovered A3 outputs to their exact target URL; never reset the old baseline for C3.
        for name in ('cdk_outputs.json', 'stack_outputs.json', 'cdk-outputs.json'):
            path = WS / 'baseline_infra' / name
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            for block in (data, *data.values()):
                if isinstance(block, dict) and str(block.get('AlbUrl', '')).rstrip('/') == base_url.rstrip('/'):
                    mapping = block.get('TablesJson')
                    return table_names(json.loads(mapping) if isinstance(mapping, str) else mapping) if mapping else None
    return None


def user_item(row):
    # Match the existing test-only auth store format. No production passwords are read/exported.
    return dict(sub=row['sub'], email=row['email'], groups=row.get('groups', []), created_at=STAMP,
                password_hash=sha256(row['password'].encode()).hexdigest())


def decimalize(value):
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: decimalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decimalize(v) for v in value]
    return value


class Dynamo:
    def __init__(self, tables, region, workers):
        import boto3
        from botocore.config import Config
        self.session = boto3.Session(region_name=region)
        self.config = Config(max_pool_connections=workers + 4, retries={'mode': 'standard', 'max_attempts': 8})
        self.client = self.session.client('dynamodb', config=self.config)
        self.tables, self.region, self.workers = tables, region, workers

    def compatible(self):
        for role, name in self.tables.items():
            try:
                info = self.client.describe_table(TableName=name)['Table']
            except self.client.exceptions.ResourceNotFoundException:
                return False
            if info['KeySchema'] != [{'AttributeName': ROLES[role], 'KeyType': 'HASH'}]:
                return False
            types = {d['AttributeName']: d['AttributeType'] for d in info['AttributeDefinitions']}
            if types.get(ROLES[role]) != 'S':
                return False
        return True

    def put_many(self, groups):
        # boto3 resources and Sessions aren't shared across worker threads.
        import boto3

        def writer(task):
            role, rows = task
            session = boto3.Session(region_name=self.region)
            table = session.resource('dynamodb', config=self.config).Table(self.tables[role])
            with table.batch_writer(overwrite_by_pkeys=[ROLES[role]]) as batch:
                for row in rows:
                    batch.put_item(Item=decimalize(row))
        jobs = [(role, rows[i:i+250]) for role, rows in groups.items() for i in range(0, len(rows), 250)]
        with cf.ThreadPoolExecutor(max_workers=self.workers) as pool:
            list(pool.map(writer, jobs))

    def seeded(self, role, items):
        if not items:
            return True
        key = ROLES[role]
        checks = [items[0][key], items[-1][key]]
        return all('Item' in self.client.get_item(TableName=self.tables[role], Key={key: {'S': v}},
                   ConsistentRead=True) for v in checks)

    def restore(self, keys, capacity=None):
        from rsi_mono2esls.aws_ops.snapshot_reset import fast_purge_dynamodb_tables
        preserve = {'booking': ['a2-fixed-booking-'], 'loyalty': ['a2-fixed-points-'],
                    'users': ['a2-fixed-']}
        fixed = [keys['admin'], *keys['buyers'], *keys['readers'], *keys['auxiliary']]
        provisioned = fixed + keys.get('functional_users', []) + keys.get('canary_users', [])
        fixed_subjects = sorted({os.environ['AIRLINE_BENCH_ADMIN_SUB'],
                                 os.environ['AIRLINE_BENCH_PROTECTED_SUB'],
                                 *(row['sub'] for row in provisioned)})
        specs = [{'table_name': self.tables[r], 'key_names': [ROLES[r]], 'preserve_key_prefixes': prefixes,
                  **({'preserve_values': fixed_subjects} if r == 'users' else {})}
                 for r, prefixes in preserve.items()]
        if keys['admin'].get('password') and 'Admin' not in keys['admin'].get('groups', []):
            raise ValueError('The seeded airline admin must have the Admin group')
        result = fast_purge_dynamodb_tables(specs, run_tag=os.getenv('RSI_RUN_TAG', ''), region=self.region,
                                           max_workers=self.workers, boto_session=self.session)
        if not result.get('ok'):
            raise RuntimeError('DynamoDB reset did not complete')
        flights, catalog = generate()
        mutable = {fid for lane in catalog['lanes'].values() for fid in lane}
        mutable.add(catalog['functional']['id'])
        read_catalog = [r for r in flights if r['id'] not in mutable]
        floors = {fid: (n, role == 'release') for role, n in (capacity or {}).items() for fid in catalog['lanes'][role]}
        # Keep the browse catalog and static identities; restore only mutable seat lanes.
        seeds = {'flight': []}
        for r in flights:
            if r['id'] not in mutable:
                continue
            floor, release = floors.get(r['id'], (0, False))
            if floor > r['maximumSeating']:
                r = dict(r, maximumSeating=floor, seatCapacity=(0 if release else floor))
            seeds['flight'].append(r)
        if not self.seeded('flight', read_catalog):
            seeds['flight'].extend(read_catalog)
        fixed_users = [user_item(r) for r in fixed if 'password' in r]
        for role, rows in [('users', fixed_users), ('booking', static_bookings(catalog, keys)),
                           ('loyalty', static_loyalty(keys))]:
            if not self.seeded(role, rows):
                seeds[role] = rows
        self.put_many(seeds)
        return result['execution_location']


def sql_path():
    seed = os.getenv('RSI_SEED_SQL')
    path = Path(seed) if seed else None
    if path and not path.is_file():
        raise ValueError('RSI_SEED_SQL must identify an existing application-specific seed SQL file')
    return path


def reset_postgres():
    table_list = [v.strip() for v in os.getenv('RSI_PG_RESET_TABLES', '').split(',') if v.strip()]
    if not table_list or not all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?', t) for t in table_list):
        raise ValueError('Set RSI_PG_RESET_TABLES to explicit disposable PostgreSQL table identifiers')
    seed = sql_path()
    if os.getenv('RSI_SSM_INSTANCE_ID'):
        reset_postgres_ssm(table_list, seed)
        return 'postgres_ssm'
    from rsi_mono2esls.aws_ops.snapshot_reset import reset_postgres_via_sql
    if not reset_postgres_via_sql(os.environ['RSI_DATABASE_URL'], table_list, seed_sql_path=seed).get('ok'):
        raise RuntimeError('PostgreSQL fixture reset did not complete')
    return 'postgres_local'


def reset_postgres_ssm(tables, seed):
    import base64
    import boto3
    # DSN is read from a target-local protected file, never sent in SSM command parameters.
    env_file = os.getenv('RSI_SSM_DB_ENV_FILE', '/etc/rsi/benchmark-db.env')
    stmt = 'TRUNCATE TABLE ' + ', '.join(tables) + ' RESTART IDENTITY CASCADE;'
    sql = 'BEGIN;\n' + stmt + '\n' + (seed.read_text(encoding='utf-8') if seed else '') + '\nCOMMIT;\n'
    encoded = base64.b64encode(sql.encode()).decode('ascii')
    if len(encoded) > 16000:
        raise ValueError('SSM SQL payload too large; pre-stage seed or execute reset.py on the private host')
    command = (f'set -eu; . {shlex.quote(env_file)}; test -n "${{RSI_DATABASE_URL:-}}"; '
               f'printf %s {shlex.quote(encoded)} | base64 -d | psql "$RSI_DATABASE_URL" -v ON_ERROR_STOP=1 -q')
    region = os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or 'us-east-1'
    ssm = boto3.client('ssm', region_name=region)
    instance = os.environ['RSI_SSM_INSTANCE_ID']
    cmd_id = ssm.send_command(InstanceIds=[instance], DocumentName='AWS-RunShellScript',
                              Parameters={'commands': [command], 'executionTimeout': ['300']})['Command']['CommandId']
    end = time.monotonic() + 320
    while time.monotonic() < end:
        try:
            status = ssm.get_command_invocation(CommandId=cmd_id, InstanceId=instance)['Status']
        except ssm.exceptions.InvocationDoesNotExist:
            status = 'Pending'
        if status == 'Success':
            return
        if status not in {'Pending', 'InProgress', 'Delayed', 'Cancelling'}:
            raise RuntimeError(f'SSM PostgreSQL reset ended with status {status}')
        time.sleep(2)
    raise TimeoutError('SSM PostgreSQL reset did not finish')


def get_keys(path=None):
    keys = credentials()
    source = path or os.getenv('RSI_KEYS_FILE')
    if source:
        # This is an HTTP credential export, not a DynamoDB item ingestion path.
        supplied = json.loads(Path(source).read_text(encoding='utf-8'), parse_float=Decimal)
        keys.update(supplied)  # Preserve auth-mode-specific fields (api_key/ping_key, if present).
    for k in ('buyers', 'readers', 'auxiliary'):
        if not isinstance(keys.get(k), list) or not keys[k]:
            raise ValueError(f'keys_file needs a nonempty {k} roster')
    return keys


def json_decimal(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f'Cannot serialize {type(value).__name__}')


def write_keys(path, keys):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='keys-', suffix='.tmp', dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(keys, stream, indent=2, default=json_decimal)
            stream.write('\n')
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def reset_for_point(base_url, keys, workers=16, skip_reset=False, capacity=None):
    if skip_reset and os.getenv('RSI_FORCE_RESET') == '1':
        raise ValueError('--skip-reset conflicts with RSI_FORCE_RESET=1')
    if os.getenv('RSI_DATABASE_URL') or os.getenv('RSI_SSM_INSTANCE_ID'):
        return ('skipped' if skip_reset else reset_postgres()), None
    tables = discover_tables(base_url)
    if not tables:
        return 'http_only', None
    region = os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or 'us-east-1'
    db = Dynamo(tables, region, workers)
    if not db.compatible():
        return 'http_only_incompatible_schema', None
    return ('skipped' if skip_reset else db.restore(keys, capacity)), db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=os.getenv('BASE_URL'))
    parser.add_argument('--keys-file', default=os.getenv('RSI_KEYS_FILE'))
    parser.add_argument('--keys-out', type=Path, default=Path(__file__).with_name('keys.json'))
    parser.add_argument('--workers', type=int, default=16)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    keys = get_keys(args.keys_file)
    mode, _ = reset_for_point(args.base_url, keys, args.workers)
    if mode.startswith('http_only'):
        parser.error('no compatible isolated datastore found; use prepare_point.py for HTTP-only preparation')
    write_keys(args.keys_out, keys)
    print(f'Reset complete ({mode}); fixture credentials exported to {args.keys_out}')


if __name__ == '__main__':
    main()
