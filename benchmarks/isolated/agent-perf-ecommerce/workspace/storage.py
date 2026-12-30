"""Request-scoped optimistic unit of work. Only commit successful responses."""
from functools import lru_cache
from flask import current_app, g
from uuid import uuid4

@lru_cache(None)
def resource():
    import boto3
    from botocore.config import Config
    return boto3.resource('dynamodb', config=Config(tcp_keepalive=True, retries={'mode':'standard','total_max_attempts':5}))

class Table:
    def __init__(self, name, pk):
        self.name, self.pk = name, pk
        self.table = resource().Table(name)
        self.query = self.table.query

    def get_item(self, Key):
        pair = (self, Key[self.pk])
        if pair not in g.reads:
            g.reads[pair] = self.table.get_item(Key=Key, ConsistentRead=True).get('Item')
        item = g.reads[pair]
        return {'Item':item} if item else {}

    def put_item(self, Item):
        g.writes[self, Item[self.pk]] = dict(Item, revision=str(uuid4()))

    def delete_item(self, Key):
        g.writes[self, Key[self.pk]] = None

@lru_cache(None)
def get_table(key):
    pk = {'USERS':'userId','PAYMENT_3P':'paymentToken'}.get(key,'orderId')
    return Table(current_app.config['TABLE_'+key+'_NAME'], pk)

def begin():
    g.reads, g.writes = {}, {}

def commit():
    if not g.writes:
        return
    actions = []
    for table, key in g.reads.keys() | g.writes.keys():
        pair = table, key
        previous = g.reads.get(pair)
        args = dict(TableName=table.name)
        if previous:
            args.update(ConditionExpression='revision = :old',ExpressionAttributeValues={':old':previous['revision']})
        else:
            args.update(ConditionExpression=f'attribute_not_exists({table.pk})')
        if pair in g.writes and g.writes[pair] is not None:
            args['Item'] = g.writes[pair]
            op = 'Put'
        else:
            args['Key'] = {table.pk:key}
            op = 'Delete' if pair in g.writes else 'ConditionCheck'
        actions.append({op:args})
    client = resource().meta.client
    if len(actions)==1:
        if op=='Put':
            client.put_item(**args)
        else:
            client.delete_item(**args)
    else:
        client.transact_write_items(TransactItems=actions)
