import json, subprocess, secrets, zipfile, hashlib, sys
from pathlib import Path
stack='agent-perf-ecommerce'
bucket=stack+'-882112174488-build'
tags={'benchmark:run':stack}
def aws(*args):
    return subprocess.check_output(['aws','--region','us-east-1',*args],text=True).strip()

def invoke(payload,output):
    Path(output+'.event').write_text(json.dumps(payload))
    meta=json.loads(aws('lambda','invoke','--cli-read-timeout','110','--function-name',stack,'--payload','fileb://'+output+'.event',output,'--output','json'))
    print(Path(output).read_text())
    if meta.get('FunctionError'):
        raise RuntimeError(meta['FunctionError'])
    return json.loads(Path(output).read_text())

def schema(*keys):
    return [dict(AttributeName=k,KeyType=t) for k,t in zip(keys,['HASH','RANGE'])]

def deploy():
    if '--fresh' in sys.argv:
        aws('s3api','create-bucket','--bucket',bucket)
        aws('s3api','put-bucket-tagging','--bucket',bucket,'--tagging','TagSet=[{Key=benchmark:run,Value='+stack+'}]')
    with zipfile.ZipFile('service.zip','w',zipfile.ZIP_DEFLATED) as z:
        def add(path,name):
            import marshal,importlib.util
            if str(name).endswith('.py') and sys.version_info[:2]==(3,12):
                code=compile(Path(path).read_bytes(),str(name),'exec')
                z.writestr(str(name)+'c',importlib.util.MAGIC_NUMBER+bytes(12)+marshal.dumps(code))
            else:
                z.write(path,name)
        for p in Path('vendor').rglob('*'):
            if p.is_file(): add(p,p.relative_to('vendor'))
        for p in [*Path('app').rglob('*.py'),'config.py','storage.py','handler.py','users.json','catalog.json','benchmark.py','verify.py']:
            add(p,p)
    key=hashlib.sha256(Path('service.zip').read_bytes()).hexdigest()+'.zip'
    aws('s3api','put-object','--bucket',bucket,'--key',key,'--body','service.zip','--tagging','benchmark%3Arun='+stack)
    resources={}
    env={'JWT_SECRET_KEY':{'Ref':'Secret'},'SECRET_KEY':{'Ref':'Secret'}}
    arns=[]
    for name,pk in [('Users','userId'),('Orders','orderId'),('Warehouse','orderId'),('Delivery','orderId'),('Payment','paymentToken')]:
        props=dict(BillingMode='PAY_PER_REQUEST',KeySchema=schema(pk),Tags=[dict(Key='benchmark:run',Value=stack)])
        keys=[pk]
        if pk=='orderId':
            keys+=['userId' if name=='Orders' else 'isNew','createdDate']
            props['GlobalSecondaryIndexes']=[dict(IndexName='user-index' if name=='Orders' else 'pending',KeySchema=schema(*keys[1:]),Projection=dict(ProjectionType='KEYS_ONLY' if name=='Warehouse' else 'ALL'))]
        props['AttributeDefinitions']=[dict(AttributeName=k,AttributeType='S') for k in keys]
        resources[name]=dict(Type='AWS::DynamoDB::Table',Properties=props)
        env['TABLE_'+('PAYMENT_3P' if name=='Payment' else name.upper())+'_NAME']={'Ref':name}
        arns.extend([{'Fn::GetAtt':[name,'Arn']},{'Fn::Sub':'${'+name+'.Arn}/index/*'}])
    resources['Logs']=dict(Type='AWS::Logs::LogGroup',Properties=dict(LogGroupName='/aws/lambda/'+stack,RetentionInDays=1,Tags=[dict(Key='benchmark:run',Value=stack)]))
    resources['Api']=dict(Type='AWS::Serverless::Function',DependsOn='Logs',Properties=dict(
        FunctionName=stack,Runtime='python3.12',Architectures=['arm64'],Handler='handler.handler',Timeout=90,MemorySize=1536,
        CodeUri=dict(Bucket=bucket,Key=key),Environment=dict(Variables=env),Tags=tags,PropagateTags=True,
        FunctionUrlConfig=dict(AuthType='NONE'),Policies=[dict(Statement=[dict(Effect='Allow',Action=['dynamodb:'+a for a in ['GetItem','PutItem','Query','DeleteItem','ConditionCheckItem']],Resource=arns)])]))
    template=dict(Transform='AWS::Serverless-2016-10-31',Resources=resources,Parameters=dict(Secret=dict(Type='String',NoEcho=True)),Outputs=dict(URL=dict(Value={'Fn::GetAtt':['ApiUrl','FunctionUrl']})))
    Path('template.json').write_text(json.dumps(template,indent=2))
    params=['--parameter-overrides','Secret='+secrets.token_hex(48)] if '--fresh' in sys.argv else []
    print(aws('cloudformation','deploy','--stack-name',stack,'--template-file','template.json','--capabilities','CAPABILITY_IAM','--tags','benchmark:run='+stack,*params))
    url=aws('cloudformation','describe-stacks','--stack-name',stack,'--query','Stacks[0].Outputs[0].OutputValue','--output','text').rstrip('/')
    Path('url.txt').write_text(url)
    print(url)
    for result in invoke({'seed':True},'seed-result.json'):
        user=json.loads(result)
        if not user['success'] and user['message']!='Email already registered':
            raise RuntimeError(result)

if __name__=='__main__':
    deploy()
