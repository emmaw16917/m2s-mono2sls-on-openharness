"""Trusted-host only: seed the five validated, run-isolated native tables' catalog."""
import json
import os
import sys
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1]
REGION = 'us-east-1'
STACK = 'rsi-bookstore-20270101-225337-a-baseline'
TABLE_PREFIX = 'rsi-bookstore-20270101-225337-a-'


def main():
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(INFRA.parent / 'seed_data'))
    from catalog import CATALOG_SIZE, catalog
    from reset import DynamoReset, KEYS

    outputs = json.loads((INFRA / 'cdk_outputs.json').read_text(encoding='utf-8'))[STACK]
    tables = json.loads(outputs['TablesJson'])
    expected = {f'Bookstore-{name}': f'{TABLE_PREFIX}Bookstore-{name}' for name in KEYS}
    if tables != expected:
        raise SystemExit('Unexpected DynamoDB outputs; refusing to write to unmapped tables')
    os.environ['RSI_TABLE_MAP_JSON'] = json.dumps(tables)
    os.environ['AWS_REGION'] = REGION
    db = DynamoReset.connect()
    if db is None:
        raise SystemExit('DynamoDB connection or native key/index validation failed; no seed writes made')
    for table_name in db.tables.values():
        desc = db.ddb.describe_table(TableName=table_name)['Table']
        if (desc['TableStatus'] != 'ACTIVE' or desc['BillingModeSummary']['BillingMode'] != 'PAY_PER_REQUEST'
                or any(x['IndexStatus'] != 'ACTIVE' for x in desc.get('GlobalSecondaryIndexes', []))):
            raise SystemExit(f'Table or index not active/on-demand: {table_name}')

    inserted = db.seed_catalog()
    desired = {row['id'] for row in catalog()}
    actual = set()
    for page in db.ddb.get_paginator('scan').paginate(TableName=db.tables['Books'], ProjectionExpression='id',
                                                     ConsistentRead=True):
        actual.update(row['id']['S'] for row in page.get('Items', []))
    if len(desired) != CATALOG_SIZE or CATALOG_SIZE != 384 or not desired <= actual:
        raise SystemExit('Catalog seed verification failed')
    print(json.dumps({'ok': True, 'catalog_rows_inserted': inserted, 'catalog_seed_ids_verified': len(desired)}))


if __name__ == '__main__':
    main()
