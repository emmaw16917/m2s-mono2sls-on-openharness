import base64
import json
import random
import time
from botocore.exceptions import ClientError
from app import create_app
from storage import begin, commit

app = create_app('production')
client = app.test_client(use_cookies=False)

def handler(event, context):
    if 'requestContext' not in event:
        if event.get('seed'):
            with open('users.json') as f:
                return [serve('POST','/api/auth/register',json=user)['body'] for user in json.load(f)]
        if event.get('verify'):
            import runpy
            result = runpy.run_module('verify',init_globals={'endpoint':event['url']})
            return {'passed':result['count'],'url':result['url']}
        import benchmark
        return benchmark.run(**event)
    body = event.get('body') or ''
    if event.get('isBase64Encoded'):
        body = base64.b64decode(body)
    return serve(event['requestContext']['http']['method'],event['rawPath'],
                 query_string=event.get('rawQueryString',''),data=body,headers=event['headers'],
                 base_url='https://'+event['headers']['host'])

def serve(method,path,**kwargs):
    for attempt in range(5):
        with app.app_context():
            begin()
            response = client.open(path,method=method,**kwargs)
            if response.status_code < 400:
                try:
                    commit()
                except ClientError as exc:
                    if attempt==4 or exc.response['Error']['Code'] not in (
                        'ConditionalCheckFailedException','TransactionCanceledException','TransactionConflictException'):
                        raise
                    time.sleep(random.uniform(.002,.01)*2**attempt)
                    continue
            return dict(statusCode=response.status_code,headers=dict(response.headers),body=response.get_data(as_text=True))
