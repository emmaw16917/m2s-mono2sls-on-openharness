import json, uuid, time, http.client
from pathlib import Path
url=globals().get('endpoint') or Path('url.txt').read_text()
c=http.client.HTTPSConnection(url.split('//')[1],timeout=40)
count=0
def call(path,token=None,data=None,status=200,method=None):
    global count
    headers={'Content-Type':'application/json'}
    if token: headers['Authorization']='Bearer '+token
    method=method or ('POST' if data is not None else 'GET')
    c.request(method,'/api/'+path,None if data is None else json.dumps(data),headers)
    r=c.getresponse()
    body=r.read()
    assert r.status==status,(method,path,r.status,body[:400])
    count+=1
    return json.loads(body)
def post(path,data,status=200):
    return call(path,None,data,status)
def login(role):
    return post('auth/login',dict(email=role+'@example.com',password=role+'123'))['accessToken']
def eventually(test):
    for _ in range(30):
        if test(): return
        time.sleep(.1)
    raise AssertionError('index did not converge')
assert call('unknown',status=404)=={'message':'Resource not found'}
assert call('orders',status=401)['msg']=='Missing Authorization Header'
call('auth/me','junk',status=422)
assert post('auth/register',{},400)['message']=='Missing email or password'
post('auth/register',dict(email='invalid',password='x'),400)
account=dict(email=uuid.uuid4().hex+'@example.com',password='test1234')
uid=post('auth/register',account,201)['userId']
assert post('auth/register',account,400)['message']=='Email already registered'
post('auth/login',dict(account,password='bad'),401)
tokens=post('auth/login',account)
u=call('auth/refresh',tokens['refreshToken'],{})['accessToken']
call('auth/refresh',u,{},422)
call('auth/me',tokens['refreshToken'],status=422)
assert call('auth/me',u)['user']['userId']==uid
w,d,a,b=map(login,['warehouse','delivery','admin','user'])
W='warehouse/packaging-requests'
D='delivery/deliveries'
for root,wrong,right,actions in [(W,d,w,['start','complete','fail','products']),(D,w,d,['start','complete','fail'])]:
    for path in [root,root+'/missing']+[root+'/missing/'+x for x in actions]:
        method='GET' if path in [root,root+'/missing'] else 'PUT' if path.endswith('products') else 'POST'
        for token,status in [(None,401),(wrong,403),(u,403)]:
            call(path,token,status=status,method=method)
    call(root,a)
    call(root+'/missing',right,status=404)
for path,method in [('orders','POST'),('orders/x','PUT'),('orders/x','GET'),('orders/x','DELETE'),('payment/validate','POST'),('orders/delivery-pricing','POST')]:
    call(path,status=401,method=method)
p=call('products')['products']
assert len(p)==5 and len(call('products?limit=2')['products'])==2
product=p[0]
assert isinstance(product['price'],str) and isinstance(product['package']['weight'],str)
pid=product['productId']
assert call('products/'+pid)['product']==product
assert len(call('products/category/Electronics')['products'])==2
assert call('products/missing',status=404)=={'message':'Product not found'}
P='payment-3p/'
for action in ['preauth','check','updateAmount','processPayment','cancelPayment']:
    post(P+action,{},400)
def pay(amount):
    return post(P+'preauth',dict(cardNumber='4111111111111111',amount=amount))
t=pay(500)
post(P+'updateAmount',dict(**t,amount=501),400)
assert post(P+'updateAmount',dict(**t,amount=250))['ok']
assert not post(P+'check',dict(**t,amount=251))['ok']
assert post(P+'processPayment',t)['ok']
post(P+'processPayment',t,500)
assert post(P+'cancelPayment',t)['ok']
call('payment/validate',u,{},400)
call('orders/delivery-pricing',u,{},400)
basket=dict(products=[product],address={'country':'US','city':'Boston'})
fee=call('orders/delivery-pricing',u,basket)['pricing']
assert fee==1500
assert call('orders/delivery-pricing',u,dict(basket,address={'country':'SE'}))['pricing']==0
total=fee+int(product['price'])
call('orders',u,{},400)
call('orders',u,dict(**basket,deliveryPrice=fee+1),400)
call('orders',u,dict(**basket,deliveryPrice=fee,paymentToken='missing'),400)
call('orders',u,dict(products=[dict(product,price=0)]),400)
for mode in ['complete','delete','packfail','deliveryfail']:
    t=pay(total)
    assert call('payment/validate',u,dict(**t,total=total))['ok']
    oid=call('orders',u,dict(**basket,**t,deliveryPrice=fee),201)['order']['orderId']
    o='orders/'+oid
    wh=W+'/'+oid
    dl=D+'/'+oid
    assert call(o,u)['order']['status']=='NEW'
    if mode=='complete':
        for method in ['GET','PUT','DELETE']:
            for other in [b,a]:
                assert call(o,other,status=403,method=method)['message']=='Access denied'
        eventually(lambda: any(x['orderId']==oid for x in call('orders',u)['orders']))
        eventually(lambda: oid in call(W,w)['packagingRequestIds'])
        call(o,u,basket,method='PUT')
        assert call(wh,w)['packagingRequest']['status']=='NEW'
        call(wh+'/complete',w,{},400)
    if mode=='delete':
        call(o,u,method='DELETE')
        call(o,u,status=404)
        call(wh,w,status=404)
    elif mode=='packfail':
        call(wh+'/fail',w,{'reason':'stock'})
        assert call(o,u)['order']['status']=='PACKAGING_FAILED'
    else:
        call(wh+'/start',w,{})
        call(wh+'/start',w,{},400)
        call(wh+'/products',w,dict(productId=pid,quantity=1),method='PUT')
        call(wh+'/complete',w,{})
        assert call(dl,d)['delivery']['status']=='NEW'
        eventually(lambda: any(x['orderId']==oid for x in call(D,d)['deliveries']))
        call(dl+'/complete',d,{},400)
        call(dl+'/start',d,{})
        assert call(o,u)['order']['status']=='IN_TRANSIT'
        call(o,u,basket,400,'PUT')
        call(o,u,status=400,method='DELETE')
        call(dl+('/complete' if mode=='complete' else '/fail'),d,{'reason':'test'})
        assert call(o,u)['order']['status']==('COMPLETED' if mode=='complete' else 'DELIVERY_FAILED')
    assert ('PROCESSED' if mode=='complete' else 'CANCELLED') in post(P+'check',dict(**t,amount=total))['message']
print('PASS',count,'HTTP checks',url)
