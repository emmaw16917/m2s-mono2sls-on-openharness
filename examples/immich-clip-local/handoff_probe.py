"""Stdlib HTTP probe executed inside the isolated handoff network."""
import base64
import http.client
import json
from pathlib import Path
import sys


def request(host,port,req):
    conn=http.client.HTTPConnection(host,port,timeout=180)
    try:
        conn.request(req['method'],req['path'],body=base64.b64decode(req['body_b64'],validate=True),headers=req['headers'])
        response=conn.getresponse();body=response.read(6*1024*1024+1)
        if len(body)>6*1024*1024: raise ValueError('Response exceeds declared limit')
        return {'status':response.status,'headers':{'content-type':response.getheader('content-type')},
                'body_b64':base64.b64encode(body).decode()}
    finally: conn.close()


if __name__=='__main__':
    value=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    if value['host'] not in ('gateway','retain'): raise ValueError('Unexpected local destination')
    print(json.dumps(request(value['host'],value['port'],value['request'])))
