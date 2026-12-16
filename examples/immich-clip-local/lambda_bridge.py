"""Local-only HTTP -> official Lambda RIE bridge; not a cloud gateway.

The existing hybrid router selects CLIP. This process only translates transport;
it has no retained backend, retries, credentials, or model implementation.
"""
import argparse
import base64
import binascii
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import time
from urllib.parse import urlsplit
import uuid

MAX_BODY = 6 * 1024 * 1024
INVOKE = '/2015-03-31/functions/function/invocations'
HOP = {'connection','keep-alive','proxy-authenticate','proxy-authorization','te','trailer','transfer-encoding','upgrade'}


class BridgeError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def runtime_origin(url):
    p = urlsplit(url)
    if (p.scheme != 'http' or p.hostname not in ('lambda','localhost','127.0.0.1','::1')
            or p.username is not None or p.password is not None or p.path not in ('','/')
            or p.query or p.fragment or not p.port):
        raise ValueError('An explicit local HTTP RIE origin with port is required')
    return p


def end_to_end(headers):
    blocked = HOP.copy()
    for k,v in headers:
        if not isinstance(k,str) or not isinstance(v,str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+",k) or any(c in v for c in '\r\n\0'):
            raise ValueError('Invalid HTTP header')
        k.encode('ascii'); v.encode('latin-1')
        if k.lower() == 'connection': blocked.update(s.strip().lower() for s in v.split(','))
    return [(k.lower(),v) for k,v in headers if k.lower() not in blocked | {'content-length'}]


def make_event(method,target,headers,body,request_id):
    path = urlsplit(target)
    if not target.startswith('/') or target.startswith('//') or path.fragment:
        raise BridgeError(400,'Expected an origin-form request target')
    values = {}; cookies = []
    for k,v in end_to_end(headers):
        if k == 'cookie': cookies.append(v)
        else: values[k] = values[k]+','+v if k in values else v
    values['host'] = 'local.invalid'
    event = {'version':'2.0','routeKey':'$default','rawPath':path.path,'rawQueryString':path.query,
             'headers':values,'body':base64.b64encode(body).decode(),'isBase64Encoded':True,
             'requestContext':{'accountId':'local','apiId':'local','domainName':'local.invalid','domainPrefix':'local',
                               'http':{'method':method,'path':path.path,'protocol':'HTTP/1.1','sourceIp':'127.0.0.1','userAgent':'m2s-clip-bridge'},
                               'requestId':request_id,'routeKey':'$default','stage':'$default','timeEpoch':int(time.time()*1000)}}
    if cookies: event['cookies']=cookies
    raw = json.dumps(event,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>MAX_BODY: raise BridgeError(413,'Lambda event exceeds 6 MiB including base64 and envelope')
    return raw


def _unique(pairs):
    result={}
    for k,v in pairs:
        if k in result: raise ValueError('Duplicate JSON key')
        result[k]=v
    return result


def decode_reply(status,headers,raw):
    try:
        if status != 200 or any(k.lower() in ('lambda-runtime-function-error-type','x-amz-function-error') for k,v in headers):
            raise ValueError('Lambda runtime failed')
        if len(raw)>MAX_BODY: raise ValueError('Lambda response envelope exceeds 6 MiB')
        value=json.loads(raw,object_pairs_hook=_unique)
        if (not isinstance(value,dict) or type(value.get('statusCode')) is not int
                or not 200<=value['statusCode']<=599 or not isinstance(value.get('body'),str)
                or type(value.get('isBase64Encoded',False)) is not bool):
            raise ValueError('Invalid Lambda response')
        hdr=value.get('headers',{})
        if not isinstance(hdr,dict) or len({k.lower() for k in hdr})!=len(hdr) or value.get('multiValueHeaders',{})!={}:
            raise ValueError('Ambiguous Lambda response headers')
        cookies=value.get('cookies',[])
        if not isinstance(cookies,list) or not all(isinstance(v,str) for v in cookies): raise ValueError('Invalid response cookies')
        response_headers=end_to_end(list(hdr.items())+[('set-cookie',v) for v in cookies])
        body=base64.b64decode(value['body'],validate=True) if value.get('isBase64Encoded',False) else value['body'].encode()
        return value['statusCode'],response_headers,body
    except (ValueError,TypeError,UnicodeError,binascii.Error,AttributeError) as exc:
        raise BridgeError(502,str(exc)) from exc


def exchange(origin,payload):
    p=runtime_origin(origin)
    conn=http.client.HTTPConnection(p.hostname,p.port,timeout=180)
    try:
        conn.request('POST',INVOKE,body=payload,headers={'Content-Type':'application/json'})
        response=conn.getresponse()
        return response.status,response.getheaders(),response.read(MAX_BODY+1)
    finally: conn.close()


def invoke(origin,method,target,headers,body,request_id):
    runtime_origin(origin)
    payload=make_event(method,target,headers,body,request_id)
    try:
        result=decode_reply(*exchange(origin,payload))
    except (OSError,http.client.HTTPException) as exc:
        raise BridgeError(502,'Local Lambda runtime unavailable') from exc
    print(json.dumps({'m2s_lambda_bridge':request_id,'method':method,'path':target,
                      'request_sha256':hashlib.sha256(body).hexdigest(),'event_sha256':hashlib.sha256(payload).hexdigest(),
                      'status':result[0],'response_sha256':hashlib.sha256(result[2]).hexdigest()}),flush=True)
    return result


def handler(origin):
    runtime_origin(origin)
    class Handler(BaseHTTPRequestHandler):
        # Serial HTTPServer matches RIE's single-concurrency local runtime.
        def setup(self):
            super().setup(); self.connection.settimeout(190)

        def dispatch(self):
            request_id=uuid.uuid4().hex
            try:
                lengths=self.headers.get_all('Content-Length',[])
                if self.headers.get('Transfer-Encoding') or len(lengths)!=1 or not lengths[0].isdigit():
                    raise BridgeError(411,'A single Content-Length is required')
                size=int(lengths[0])
                if size>MAX_BODY: raise BridgeError(413,'Request body too large')
                raw=self.rfile.read(size)
                if len(raw)!=size: raise BridgeError(400,'Truncated body')
                status,headers,body=invoke(origin,self.command,self.path,list(self.headers.raw_items()),raw,request_id)
            except BridgeError as exc:
                status=exc.status; headers=[('content-type','application/json')]
                body=json.dumps({'detail':str(exc)}).encode()
                print(json.dumps({'m2s_lambda_bridge_error':request_id,'path':self.path,'status':status}),flush=True)
            except (OSError,ValueError,http.client.HTTPException):
                status=400; headers=[('content-type','application/json')]; body=b'{"detail":"Invalid HTTP request"}'
            self.send_response_only(status)
            for k,v in headers: self.send_header(k,v)
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            if self.command!='HEAD' and status not in (204,304): self.wfile.write(body)

        do_GET=do_POST=do_PUT=do_PATCH=do_DELETE=do_HEAD=do_OPTIONS=dispatch
        def log_message(self,*args): pass
    return Handler


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rie',default='http://lambda:8080')
    parser.add_argument('--port',type=int,default=8081)
    args=parser.parse_args()
    HTTPServer(('0.0.0.0',args.port),handler(args.rie)).serve_forever()
