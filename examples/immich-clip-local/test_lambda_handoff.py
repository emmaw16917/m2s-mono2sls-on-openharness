import base64
import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


def bridge():
    return importlib.import_module('lambda_bridge')


def test_binary_request_query_and_cookies_survive_event():
    b=bridge(); raw=b'--boundary\r\n\x00\xff'+ '图片'.encode()
    value=json.loads(b.make_event('POST','/predict?x=a%2Bb&x=c', [('Content-Type','multipart/form-data; boundary=boundary'),('Cookie','a=1'),('Cookie','b=2')],raw,'run-1'))
    assert base64.b64decode(value['body']) == raw
    assert value['rawPath']=='/predict' and value['rawQueryString']=='x=a%2Bb&x=c'
    assert value['headers']['content-type'].endswith('boundary=boundary')
    assert value['cookies']==['a=1','b=2']
    assert value['requestContext']['http']['method']=='POST'


def test_base64_envelope_limit_checked_before_network(monkeypatch):
    b=bridge()
    monkeypatch.setattr(b,'exchange',lambda *a:pytest.fail('must not send oversized request'))
    with pytest.raises(b.BridgeError) as ex:
        b.invoke('http://lambda:8080','POST','/predict',[],b'x'*(5*1024*1024),'large')
    assert ex.value.status==413


def test_business_errors_and_binary_response_are_preserved():
    b=bridge()
    raw=json.dumps({'statusCode':422,'headers':{'content-type':'application/octet-stream','connection':'x-private','x-private':'gone'},'cookies':['a=1','b=2'],'body':'AP8=','isBase64Encoded':True}).encode()
    status,headers,data=b.decode_reply(200,[],raw)
    assert status==422 and data==b'\0\xff'
    assert ('set-cookie','a=1') in headers and ('set-cookie','b=2') in headers
    assert not any(k in ('connection','x-private') for k,v in headers)


@pytest.mark.parametrize('payload',[b'{}',b'not-json',b'{"statusCode":true}',b'{"statusCode":200,"statusCode":500,"body":"x"}',json.dumps({'statusCode':200,'headers':{'x':'a\r\ninjected:1'},'body':'ok'}).encode()])
def test_invalid_runtime_reply_is_visible_502(payload):
    b=bridge()
    with pytest.raises(b.BridgeError) as ex: b.decode_reply(200,[],payload)
    assert ex.value.status==502


@pytest.mark.parametrize('status,headers',[(500,[]),(200,[('Lambda-Runtime-Function-Error-Type','Unhandled')])])
def test_runtime_failure_never_becomes_business_success(status,headers):
    b=bridge()
    with pytest.raises(b.BridgeError) as ex: b.decode_reply(status,headers,b'{"statusCode":200,"body":"ok"}')
    assert ex.value.status==502


def test_invoke_exactly_once_and_no_fallback(monkeypatch):
    b=bridge(); calls=[]
    def unavailable(*args):
        calls.append(args); raise OSError('unavailable')
    monkeypatch.setattr(b,'exchange',unavailable)
    with pytest.raises(b.BridgeError) as ex: b.invoke('http://lambda:8080','POST','/predict',[],b'a','one')
    assert ex.value.status==502 and len(calls)==1


def test_only_local_runtime_origin_is_accepted():
    b=bridge()
    for url in ['https://abc.lambda-url.us-east-1.on.aws','http://example.com','http://lambda:8080/path','http://user:pass@lambda:8080']:
        with pytest.raises(ValueError): b.runtime_origin(url)


def test_small_error_cannot_hide_oversized_runtime_response():
    b=bridge()
    with pytest.raises(b.BridgeError) as ex: b.decode_reply(200,[],b' '*(b.MAX_BODY+1))
    assert ex.value.status==502


def handoff():
    return importlib.import_module('run_handoff')


def test_output_requires_new_unlinked_directory(tmp_path):
    h=handoff(); existing=tmp_path/'existing'; existing.mkdir()
    (existing/'summary.json').write_text('previous proof')
    with pytest.raises(ValueError): h.new_output(existing)
    assert (existing/'summary.json').read_text()=='previous proof'
    assert h.new_output(tmp_path/'new') == (tmp_path/'new').absolute()


def test_chain_cannot_pass_without_actual_runtime_invocation():
    h=handoff()
    c={'id':'c','destination':'migrate','request':{'method':'POST','path':'/predict?c=1','headers':{},'body_b64':'eA=='},'expect':{'status':200}}
    response={'status':200,'headers':{'content-type':'text/plain'},'body_b64':'b2s='}
    row={'id':'c',**response,'original':response}
    sha=lambda x:__import__('hashlib').sha256(x).hexdigest()
    event={'m2s_route':'migrate','method':'POST','path':'/predict?c=1','request_sha256':sha(b'x'),'response_sha256':sha(b'ok'),'status':200}
    with pytest.raises(ValueError,match='bridge'):
        h.validate_chain([c],[row],json.dumps(event),'','')
    log={**event,'m2s_lambda_bridge':'one','event_sha256':'a'*64};log.pop('m2s_route')
    with pytest.raises(ValueError,match='RIE'):
        h.validate_chain([c],[row],json.dumps(event),json.dumps(log),'')
    result=h.validate_chain([c],[row],json.dumps(event),json.dumps(log),'INVOKE RTDONE(status: success')
    assert result['status']=='PASS'


def test_client_wire_must_match_bridge_not_just_vector_report():
    h=handoff()
    data={'status':'PASS','requests':[{'label':'hybrid','method':'POST','path':'/predict','request_sha256':'a','response_sha256':'b','status':200}]}
    with pytest.raises(ValueError): h.validate_client_routes(data,'')


def test_fault_requires_unavailable_clip_and_healthy_retained():
    h=handoff()
    with pytest.raises(ValueError): h.validate_fault({'status':200},{'status':200})
    with pytest.raises(ValueError): h.validate_fault({'status':502},{'status':502})
    assert h.validate_fault({'status':502},{'status':200})['status']=='PASS'


def test_host_port_publication_must_be_absent():
    h=handoff()
    with pytest.raises(ValueError): h.verify_no_ports([{'HostConfig':{'PortBindings':{'3004/tcp':[{'HostIp':'127.0.0.1','HostPort':'1234'}]}},'NetworkSettings':{'Ports':{}}}])
    h.verify_no_ports([{'HostConfig':{'PortBindings':{}},'NetworkSettings':{'Ports':{'3004/tcp':None}}}])


def test_pinned_official_source_rejected_before_calls(tmp_path):
    import shutil, subprocess
    node=shutil.which('node')
    if node is None: pytest.skip('Node is not installed')
    bad=tmp_path/'bad.ts';bad.write_text('not the official source')
    config=tmp_path/'config.json';config.write_text(json.dumps({'repository':str(bad)}))
    result=subprocess.run([node,str(Path(__file__).with_name('official_client.cjs')),str(config)],capture_output=True,text=True)
    assert result.returncode!=0 and 'source hash' in result.stderr


def test_equivalent_multipart_boundaries_do_not_change_case_identity():
    h=handoff()
    from smoke import multipart
    def case(text):
        body,mime=multipart({'entries':'{}','text':text})
        return {'id':'one','request':{'method':'POST','path':'/predict','headers':{'Content-Type':mime},'body_b64':base64.b64encode(body).decode()},'destination':'retain','expect':{'status':422}}
    assert h.case_identity(case('图片'))==h.case_identity(case('图片'))
    assert h.case_identity(case('图片'))!=h.case_identity(case('changed'))


def test_handoff_profile_fixes_temp_space_without_changing_base(tmp_path):
    h=handoff();ws=tmp_path/'base';out=tmp_path/'out';out.mkdir()
    template={'Description':'old','Metadata':{'M2S':{'local_image_id':'sha256:example'}},'Parameters':{'ImageUri':{'Description':'Match Metadata.M2S.local_image_id'}},'Resources':{'ClipFunction':{'Type':'AWS::Serverless::Function','Properties':{'EphemeralStorage':{'Size':2048},'MemorySize':6144,'FunctionUrlConfig':{'AuthType':'AWS_IAM'}}}}}
    source=ws/'output/lambda/template.yaml';source.parent.mkdir(parents=True);source.write_text(json.dumps(template))
    original=source.read_bytes()
    result=h.prepare_profile(ws,out)
    derived=json.loads((out/'template.yaml').read_text())
    props=derived['Resources']['ClipFunction']['Properties']
    assert props['EphemeralStorage']['Size']==4096==result['ephemeral_storage_mib']
    assert props['MemorySize']==6144 and props['FunctionUrlConfig']['AuthType']=='AWS_IAM'
    assert source.read_bytes()==original
    assert result['aws_validated'] is False
    assert 'Metadata.M2SHandoff.local_image_id' in derived['Parameters']['ImageUri']['Description']
