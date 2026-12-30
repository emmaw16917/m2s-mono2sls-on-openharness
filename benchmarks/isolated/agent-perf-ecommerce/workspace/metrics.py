from deploy import aws,stack
import json,time,sys
query="""filter @type = 'REPORT'
| filter @duration < 5000
| stats count(*) as requests, count(@initDuration) as cold, avg(@billedDuration) as meanBilledMs, pct(@duration, 95) as p95ms, pct(@duration,99) as p99ms, max(@initDuration) as maxInitMs by bin(1m)"""
qid=aws('logs','start-query','--log-group-name','/aws/lambda/'+stack,'--start-time',str(int(time.time())-int(sys.argv[1])*60),'--end-time',str(int(time.time())),'--query-string',query,'--query','queryId','--output','text')
while True:
    res=json.loads(aws('logs','get-query-results','--query-id',qid))
    if res['status']=='Complete': break
    if res['status'] not in ['Running','Scheduled']: raise ValueError(res)
    time.sleep(2)
rows=[{p['field']:p['value'] for p in r} for r in res['results']]
print(json.dumps(rows,indent=2))
open('metrics.json','w').write(json.dumps(rows,indent=2))
