import time, json, threading, concurrent.futures, http.client, sys
from urllib.parse import urlsplit
local=threading.local()
def run(url,rate=20,seconds=10,workers=96):
    host=urlsplit(url).netloc
    def request(path,body=None,token=None,method=None):
        if not hasattr(local,'conn'):
            local.conn=http.client.HTTPSConnection(host,timeout=12)
        headers={'Content-Type':'application/json'}
        if token: headers['Authorization']='Bearer '+token
        local.conn.request(method or ('GET' if body is None else 'POST'),'/api/'+path,None if body is None else json.dumps(body),headers)
        r=local.conn.getresponse()
        data=r.read()
        if r.status>=400: raise ValueError((r.status,data[:120]))
        return json.loads(data)
    def login(role):
        return request('auth/login',dict(email=role+'@example.com',password=role+'123'))['accessToken']
    u,w,d=map(login,['user','warehouse','delivery'])
    product=request('products')['products'][0]
    address={'country':'US'}
    basket=dict(products=[product],address=address)
    price=request('orders/delivery-pricing',basket,u)['pricing']
    total=int(product['price'])+int(price)
    def job(i,due):
        kind='login' if i%40==8 else 'browse' if i%10!=9 else 'cancel' if i%40==39 else 'checkout'
        try:
            if kind=='browse': request('products' if i%2 else 'products/'+product['productId'])
            elif kind=='login': login('user')
            else:
                pay=request('payment-3p/preauth',dict(cardNumber='4111111111111111',amount=total))
                assert request('payment/validate',dict(**pay,total=total),u)['ok']
                oid=request('orders',dict(**basket,**pay,deliveryPrice=price),u)['order']['orderId']
                if i%40!=9:
                    request('orders/'+oid,basket,u,'PUT')
                if kind=='cancel':
                    request('orders/'+oid,None,u,'DELETE')
                    assert 'CANCELLED' in request('payment-3p/check',dict(**pay,amount=total))['message']
                    return kind,(time.monotonic()-due)*1000,None
                for path,token in [('warehouse/packaging-requests/',w),('delivery/deliveries/',d)]:
                    for action in ['/start','/complete']: request(path+oid+action,{},token)
                assert request('orders/'+oid,None,u)['order']['status']=='COMPLETED'
                assert 'PROCESSED' in request('payment-3p/check',dict(**pay,amount=total))['message']
            return kind,(time.monotonic()-due)*1000,None
        except Exception as exc:
            if hasattr(local,'conn'): local.conn.close()
            return kind,0,str(exc)
    jobs=[]
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        start=time.monotonic()
        for i in range(rate*seconds):
            due=start+i/rate
            time.sleep(max(0,due-time.monotonic()))
            jobs.append(pool.submit(job,i,due))
    results=[f.result() for f in jobs]
    errors=[e for _,_,e in results if e]
    report=dict(rate=rate,seconds=seconds,elapsed=time.monotonic()-start,errors=len(errors),examples=errors[:3])
    for kind in ['browse','login','checkout','cancel']:
        a=sorted(t for k,t,e in results if kind==k and not e)
        if a: report[kind]=dict(n=len(a),**{'p'+str(p):round(a[(len(a)*p-1)//100],2) for p in [50,95,99]})
    return report
if __name__=='__main__':
    from deploy import invoke,Path
    invoke(dict(url=Path('url.txt').read_text(),rate=int(sys.argv[1]),seconds=int(sys.argv[2])),sys.argv[3])
