"""Concurrent clients exercising the live email and state transition guards."""
from concurrent.futures import ThreadPoolExecutor
import http.client,json,uuid,threading,ssl
context=ssl.create_default_context()
from pathlib import Path

host=Path('url.txt').read_text().split('//')[1]
def request(path,body,token='',barrier=None):
    c=http.client.HTTPSConnection(host,timeout=25,context=context)
    headers={'Content-Type':'application/json'}
    if token:
        headers['Authorization']='Bearer '+token
    c.connect()
    if barrier: barrier.wait(30)
    c.request('POST','/api/'+path,json.dumps(body),headers)
    r=c.getresponse()
    result=r.status,json.loads(r.read())
    c.close()
    return result

def race(path,body,expected,token=''):
    barrier=threading.Barrier(6)
    with ThreadPoolExecutor(6) as pool:
        responses=list(pool.map(lambda _:request(path,body,token,barrier),range(6)))
    print(path,[r[0] for r in responses])
    assert sorted(r[0] for r in responses)==[expected]+[400]*5
    return next(r[1] for r in responses if r[0]==expected)
account=dict(email=uuid.uuid4().hex+'@example.com',password='example123')
uid=race('auth/register',account,201)['userId']
assert request('auth/login',account)[1]['user']['userId']==uid
t=request('payment-3p/preauth',dict(cardNumber='4111111111111111',amount=500))[1]
race('payment-3p/updateAmount',dict(**t,amount=501),400)
# Payment capture has a distinct business failure status.
barrier=threading.Barrier(6)
with ThreadPoolExecutor(6) as pool:
    results=list(pool.map(lambda _:request('payment-3p/processPayment',t,barrier=barrier),range(6)))
assert sorted(r[0] for r in results)==[200]+[500]*5,results
assert all('PROCESSED' in r[1]['message'] for r in results if r[0]==500)
print('PASS single capture and unique account')
