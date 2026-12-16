"""Formal local acceptance: raw evidence, scope and backward compatibility."""
import base64
import copy
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import judge
import gates
from coord import packages

SCOPE = {"version": 1, "default_action": "retain", "retained_service": "original", "routes": [
    {"id": "clip", "method": "POST", "path": "/predict", "selector": {"body_field": "entries", "encoding": "json", "allowed_tasks": [["clip", "textual"]]}}]}


def api():
    assert importlib.util.find_spec("local_hybrid_judge"), "formal local hybrid verifier has not been implemented"
    return importlib.import_module("local_hybrid_judge")


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def b64(value):
    return base64.b64encode(value).decode()


def sample():
    body = b'entries=%7B%22clip%22%3A%7B%22textual%22%3A%7B%22modelName%22%3A%22x%22%7D%7D%7D&text=hi'
    cases = [{"id": "text", "request": {"method": "POST", "path": "/predict?case=text", "headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body_b64": b64(body)}, "destination": "migrate", "expect": {"status": 200, "vector": {"field": "clip", "dimension": 2, "values": [1., 0.], "atol": 1e-6}}},
             {"id": "retain", "request": {"method": "POST", "path": "/predict?case=retain", "headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body_b64": b64(b'entries=invalid')}, "destination": "retain", "expect": {"status": 422}}]
    raw, events = [], []
    for c, payload in zip(cases, [b'{"clip":"[1.0,0.0]"}', b'{"detail":"invalid"}']):
        observation = {"id": c["id"], "status": c["expect"]["status"], "body_b64": b64(payload), "headers": {"content-type": "application/json"}, "elapsed_ms": 1.0}
        observation["original"] = copy.deepcopy({k:v for k,v in observation.items() if k in ("status","body_b64","headers")})
        raw.append(observation)
        events.append({"m2s_route": c["destination"], "method": c["request"]["method"], "path": c["request"]["path"], "request_sha256": hashlib.sha256(base64.b64decode(c["request"]["body_b64"])).hexdigest(), "response_sha256": hashlib.sha256(payload).hexdigest(), "status": c["expect"]["status"]})
    return cases, raw, events


def workspace(tmp_path):
    cases, raw, events = sample()
    dump(tmp_path / "storage/migration_scope.json", SCOPE)
    dump(tmp_path / "judge/local_hybrid_cases.json", cases)
    config = {"version": 1, "cases_sha256": hashlib.sha256((tmp_path / "judge/local_hybrid_cases.json").read_bytes()).hexdigest(), "image_id": "sha256:" + "a"*64,
              "commands": {"migrate": [], "retain": ["python", "original.py"], "gateway": ["python", "router.py"]}, "ports": {"migrate": 3003, "retain": 3003, "gateway": 3004}, "gateway_env": {}, "image_scope_path": "/opt/scope.json", "image_policy_path": "/opt/scope_rules.py"}
    dump(tmp_path / "storage/local_hybrid.json", config)
    return tmp_path, cases, raw, events


def test_judge_explicit_mode_does_not_fall_into_sam(tmp_path, monkeypatch):
    ws, *_ = workspace(tmp_path)
    monkeypatch.setattr(judge, "_judge_job", lambda *a, **k: pytest.fail("must not run SAM"))
    m = api()
    monkeypatch.setattr(m, "run", lambda path: {"status": "PASS", "scope": "local_hybrid_only"})
    assert judge.run_judge(ws, mode="local-hybrid")["scope"] == "local_hybrid_only"
    assert not (ws / "verification/verdict_judge.json").exists()


@pytest.mark.parametrize("kwargs", [{"ref":"HEAD"}, {"cases":["text"]}, {"functions":["clip"]}])
def test_local_judge_rejects_inapplicable_filters(tmp_path, kwargs):
    ws, *_ = workspace(tmp_path)
    result = judge.run_judge(ws, mode="local-hybrid", **kwargs)
    assert result.get("code") == "LOCAL_HYBRID_ARGUMENTS"


def test_inputs_validate_scope_and_contract(tmp_path):
    ws, *_ = workspace(tmp_path)
    assert len(api().read_inputs(ws)[1]) == 2


@pytest.mark.parametrize("change", ["empty", "wrong-destination", "missing-task", "bad-vector", "loose-tolerance", "duplicate", "nonfinite", "wrong-hash"])
def test_bad_contracts_rejected(tmp_path, change):
    ws, cases, *_ = workspace(tmp_path)
    if change == "empty": cases.clear()
    elif change == "wrong-destination": cases[0]["destination"] = "retain"
    elif change == "missing-task": cases.pop(0)
    elif change == "bad-vector": cases[0]["expect"]["vector"]["values"] = [True,0]
    elif change == "loose-tolerance": cases[0]["expect"]["vector"]["atol"] = 1
    elif change == "duplicate": cases.append(copy.deepcopy(cases[0]))
    elif change == "nonfinite": cases[0]["expect"]["vector"]["values"] = [float("nan"),0]
    else: cases[0]["id"] = "changed"
    dump(ws / "judge/local_hybrid_cases.json", cases)
    if change != "wrong-hash":
        cfg = json.loads((ws / "storage/local_hybrid.json").read_text())
        cfg["cases_sha256"] = hashlib.sha256((ws / "judge/local_hybrid_cases.json").read_bytes()).hexdigest()
        dump(ws / "storage/local_hybrid.json", cfg)
    with pytest.raises(ValueError): api().read_inputs(ws)


def test_recompute_real_observations_not_passed_flag():
    cases, raw, events = sample()
    result = api().evaluate(cases, raw, events)
    assert result["status"] == "PASS"
    assert result["max_abs_diff"] == 0
    assert result["migrated"] == result["retained"] == 1


@pytest.mark.parametrize("problem", ["missing", "duplicate", "wrong-route", "response-hash", "wrong-vector", "wrong-dimension", "nan-vector", "zero-vector", "changed-original", "unrelated-field", "wrong-status", "wrong-type", "header", "missing-observation"])
def test_raw_evidence_failures(problem):
    cases, raw, events = sample()
    if problem == "missing": events.pop()
    elif problem == "duplicate": events.append(events[0])
    elif problem == "wrong-route": events[0]["m2s_route"] = "retain"
    elif problem == "response-hash": events[0]["response_sha256"] = "0"*64
    elif problem == "changed-original": raw[1]["original"]["body_b64"] = b64(b'{}')
    elif problem == "wrong-status": raw[0]["status"] = 500
    elif problem == "header": raw[0]["headers"]["content-type"] = "text/plain"
    elif problem == "missing-observation": raw.pop()
    else:
        payload = {"clip": {"wrong-vector":"[0.9,0.1]", "wrong-dimension":"[1]", "nan-vector":"[NaN,0]", "zero-vector":"[0,0]", "wrong-type":[1,0]}.get(problem, "[1,0]")}
        if problem == "unrelated-field": payload["unexpected"] = True
        blob=json.dumps(payload).encode(); raw[0]["body_b64"]=b64(blob); events[0]["response_sha256"]=hashlib.sha256(blob).hexdigest()
    assert api().evaluate(cases, raw, events)["status"] == "FAIL"


def test_gate_refuses_a_fabricated_pass_summary(tmp_path):
    ws, *_ = workspace(tmp_path)
    dump(ws / "verification/verdict_local_hybrid.json", {"status": "PASS"})
    assert api().check_evidence(ws)["status"] != "PASS"
    assert gates.check_local_hybrid(ws)[0]["severity"] == "ERROR"


def test_no_config_keeps_old_gate_unchanged(tmp_path):
    assert gates.check_local_hybrid(tmp_path) == []


def test_final_still_requires_deployment_verification(tmp_path):
    ws, *_ = workspace(tmp_path)
    assert judge.run_judge(ws)["code"] == "PARTIAL_MIGRATION_UNSUPPORTED"


def test_docker_failure_overwrites_previous_pass(tmp_path, monkeypatch):
    ws, *_ = workspace(tmp_path)
    dump(ws / "verification/verdict_local_hybrid.json", {"status":"PASS"})
    def unavailable(*a, **kw): raise RuntimeError("docker unavailable")
    monkeypatch.setattr(api(), "execute", unavailable)
    assert api().run(ws)["status"] == "ERROR"
    assert json.loads((ws / "verification/verdict_local_hybrid.json").read_text())["status"] == "ERROR"

def test_multipart_scope_decodes_actual_bytes():
    request = sample()[0][0]["request"].copy()
    request["headers"] = {"Content-Type": "multipart/form-data; boundary=x"}
    raw = b'--x\r\nContent-Disposition: form-data; name="entries"\r\n\r\n{"clip":{"textual":{"modelName":"x"}}}\r\n--x--\r\n'
    request["body_b64"] = b64(raw)
    assert api().fields_of(request)["entries"].startswith('{"clip"')
    request["body_b64"] = b64(raw[:-8])
    assert api().fields_of(request) is None


def make_evidence(ws, cases, raw, events):
    """Unit fixture only. Real tests separately run all three Docker services."""
    m = api(); out = ws / "verification/local-hybrid/unit"
    cfg = m.read(ws / m.CONFIG)
    dump(out / "responses/raw.json", raw)
    (out / "gateway.log").write_text("\n".join(json.dumps(x) for x in events), encoding="utf-8")
    dump(out / "network.json", [{"Internal":True,"Id":"network-id"}])
    dump(out / "image.inspect.json", [{"Id":cfg["image_id"],"Config":{"Cmd":["python","target.py"],"Entrypoint":None}}])
    for role in ("migrate","retain"):
        lines=[]
        for c in cases:
            count=(1 if c['destination']=='migrate' else 0) if role=='migrate' else (1 if c['destination']=='migrate' else 2)
            lines.extend([f'INFO: 127.0.0.1:1 - "{c["request"]["method"]} {c["request"]["path"]} HTTP/1.1" {c["expect"]["status"]} OK']*count)
        (out/(role+'.log')).write_text('\n'.join(lines))
    dump(out / "image-inputs.json", [m.sha((ws / m.SCOPE).read_bytes()), m.sha((Path(m.__file__).parent / "coord/packages.py").read_bytes())])
    for role in m.ROLES:
        dump(out / (role + ".inspect.json"), [{"Id":role+"-id", "Image":cfg["image_id"], "HostConfig":{"ReadonlyRootfs":True}, "State":{"Running":True,"OOMKilled":False,"Health":{"Status":"healthy"}},
            "NetworkSettings":{"Networks":{"private":{"NetworkID":"network-id","Aliases":[role]}}},
            "Config":{"Cmd":cfg["commands"][role] or ["python","target.py"],"Entrypoint":None,"Env":[]},
            "Mounts": [] if role != "gateway" else [{"Destination":"/m2s-checks","Source":str(out/'fixtures'),"RW":False,"Type":"bind"},{"Destination":"/m2s-results","Source":str(out/'responses'),"RW":True,"Type":"bind"}]}])
    names = ["responses/raw.json", "gateway.log", "migrate.log", "retain.log", "network.json", "image-inputs.json", "image.inspect.json"] + [r + ".inspect.json" for r in m.ROLES]
    doc = {**m.evaluate(cases,raw,events),"scope":"local_hybrid_only","pipeline_gate_released":False,"inputs":m.fingerprint(ws),"run_dir":out.relative_to(ws).as_posix(),"evidence":{n:m.sha((out/n).read_bytes()) for n in names}}
    dump(ws / m.VERDICT, doc)
    return out


def test_gate_replays_complete_evidence(tmp_path):
    ws, cases, raw, events = workspace(tmp_path)
    make_evidence(ws,cases,raw,events)
    assert api().check_evidence(ws)["status"] == "PASS"
    assert gates.check_local_hybrid(ws)[0]["severity"] == "INFO"


@pytest.mark.parametrize("change", ["config", "scope", "cases", "raw", "summary", "removed-config", "image", "external-network"])
def test_stale_or_changed_evidence_is_refused(tmp_path, change):
    ws, cases, raw, events = workspace(tmp_path)
    out = make_evidence(ws,cases,raw,events)
    if change in ("config", "scope", "cases"):
        path=ws / {"config":api().CONFIG,"scope":api().SCOPE,"cases":api().CASES}[change]
        path.write_text(path.read_text() + " ")
    elif change == "removed-config": (ws / api().CONFIG).unlink()
    elif change == "raw": dump(out / "responses/raw.json", [])
    elif change == "summary":
        doc=api().read(ws / api().VERDICT);doc["cases_run"]=1;dump(ws / api().VERDICT,doc)
    else:
        name = "network.json" if change == "external-network" else "gateway.inspect.json"
        data=api().read(out/name)
        if change == "external-network": data[0]["Internal"]=False
        else: data[0]["Image"]="sha256:" + "b"*64
        dump(out/name,data)
        doc=api().read(ws/api().VERDICT);doc["evidence"][name]=api().sha((out/name).read_bytes());dump(ws/api().VERDICT,doc)
    assert api().check_evidence(ws)["status"] != "PASS"
    assert gates.check_local_hybrid(ws)[0]["severity"] == "ERROR"


def test_formal_preparer_preserves_fixed_baseline_contract(tmp_path):
    root = Path(__file__).resolve().parents[2] / "examples/immich-clip-local"
    assert (root / "prepare_acceptance.py").exists(), "example must supply formal input preparation"
    sys.path.insert(0,str(root))
    import prepare_acceptance
    assert callable(prepare_acceptance.build_contract)


def test_start_failure_still_removes_own_resources(tmp_path, monkeypatch):
    ws,*_ = workspace(tmp_path);m=api();cfg=m.read(ws/m.CONFIG);out=tmp_path/'run';out.mkdir()
    calls=[]
    def fake(*args, **kwargs):
        calls.append(args)
        if args[:2] == ('context','inspect'): return json.dumps([{'Endpoints':{'docker':{'Host':'npipe://local'}}}])
        if args[:2] == ('image','inspect'): return json.dumps([{'Id':cfg['image_id']}])
        if args[:2] == ('network','create'): return 'own-network'
        if args[0] == 'create': return 'own-container'
        if args[0] == 'start': raise RuntimeError('start failed')
        if args[0] == 'inspect': return '[{}]'
        if args[:2] == ('network','inspect'): return '[{}]'
        return ''
    monkeypatch.delenv('DOCKER_HOST',raising=False)
    monkeypatch.setattr(m,'docker',fake)
    with pytest.raises(RuntimeError,match='start failed'): m.execute(ws,cfg,out)
    assert ('rm','--force','own-container') in calls
    assert ('network','rm','own-network') in calls

def test_formal_gate_reports_local_evidence_even_if_other_scope_assets_missing(tmp_path):
    ws,cases,raw,events=workspace(tmp_path)
    make_evidence(ws,cases,raw,events)
    result=gates.run_gate('code',str(ws))
    assert any(x['check_id']=='MS2L' and x['severity']=='INFO' for x in result['checks'])
    assert result['status']=='FAIL'  # Missing blueprint/facts remain blocking.

def test_preparer_builds_requests_with_original_bytes_and_fixed_vectors(tmp_path):
    root=Path(__file__).resolve().parents[2]/'examples/immich-clip-local'
    sys.path.insert(0,str(root))
    import prepare_acceptance as p
    config={'model':'test','images':[{'id':n,'file':n+'.bin','text':n,'width':2,'height':3} for n in ('cat','coffee','rocket')],'unicode_text':'一杯咖啡'}
    for image in config['images']: (tmp_path/image['file']).write_bytes(b'\0original-image\xff')
    keys=[i['id']+suffix for i in config['images'] for suffix in ('-image','-text')]+['unicode-text']
    reference={'vectors':{key:{'values':[0.5]*512} for key in keys}}
    cases=p.make_cases(config,reference,tmp_path)
    assert len(cases)==18
    assert sum(c['destination']=='migrate' for c in cases)==10
    assert sum('vector' in c['expect'] for c in cases)==9
    assert all(c['expect']['vector']['atol']==1e-6 for c in cases if 'vector' in c['expect'])
    assert b'\0original-image\xff' in base64.b64decode(cases[0]['request']['body_b64'])
    assert api().fields_of(next(c['request'] for c in cases if c['id']=='unicode-text'))['text']=='一杯咖啡'
    assert next(c for c in cases if c['id']=='mixed-invalid-slot')['destination']=='retain'


def test_preparer_never_overwrites_existing_workspace(tmp_path):
    root=Path(__file__).resolve().parents[2]/'examples/immich-clip-local';sys.path.insert(0,str(root))
    import prepare_acceptance
    marker=tmp_path/'existing.txt';marker.write_text('unchanged')
    with pytest.raises(ValueError,match='NEW workspace'):
        prepare_acceptance.prepare(tmp_path,tmp_path/'unused',tmp_path/'unused','unused')
    assert marker.read_text()=='unchanged'

@pytest.mark.parametrize('expected,payload',[({'width':512},{'width':2}),({'optional':None},{}),({'ok':1},{'ok':True})])
def test_declared_nonvector_fields_are_enforced(expected,payload):
    cases,raw,events=sample();cases[1]['expect']['fields']=expected
    blob=json.dumps(payload).encode();raw[1]['body_b64']=b64(blob);raw[1]['original']['body_b64']=b64(blob);events[1]['response_sha256']=hashlib.sha256(blob).hexdigest()
    assert api().evaluate(cases,raw,events)['status']=='FAIL'


def test_extra_nonobject_observations_cannot_be_hidden():
    cases,raw,events=sample();raw.append(None)
    assert api().evaluate(cases,raw,events)['status']=='FAIL'


def test_wrong_backend_receipt_cannot_pass(tmp_path):
    ws,cases,raw,events=workspace(tmp_path);out=make_evidence(ws,cases,raw,events)
    # Gateway claims migrate but only original receives the request twice.
    (out/'migrate.log').write_text('')
    (out/'retain.log').write_text('\n'.join(f'INFO: 127.0.0.1:1 - "{c["request"]["method"]} {c["request"]["path"]} HTTP/1.1" {c["expect"]["status"]} OK' for c in cases for _ in range(2)))
    doc=api().read(ws/api().VERDICT)
    for n in ('migrate.log','retain.log'): doc['evidence'][n]=api().sha((out/n).read_bytes())
    dump(ws/api().VERDICT,doc)
    assert api().check_evidence(ws)['status']!='PASS'


@pytest.mark.parametrize('problem',['same-container','wrong-network','wrong-command','wrong-alias','writable-fixtures','empty-inspect'])
def test_runtime_record_linkage(tmp_path,problem):
    ws,cases,raw,events=workspace(tmp_path);out=make_evidence(ws,cases,raw,events)
    name='gateway.inspect.json';data=api().read(out/name)
    if problem=='empty-inspect': data=[]
    elif problem=='same-container': data[0]['Id']='migrate-id'
    elif problem=='wrong-network': data[0]['NetworkSettings']={'Networks':{'other':{'NetworkID':'external','Aliases':['gateway']}}}
    elif problem=='wrong-command': data[0]['Config']={'Cmd':['python','original.py'],'Env':[]}
    elif problem=='wrong-alias': data[0]['NetworkSettings']={'Networks':{'private':{'NetworkID':'network-id','Aliases':['migrate']}}}
    elif problem=='writable-fixtures': data[0]['Mounts'][0]['RW']=True
    dump(out/name,data);doc=api().read(ws/api().VERDICT);doc['evidence'][name]=api().sha((out/name).read_bytes());dump(ws/api().VERDICT,doc)
    assert api().check_evidence(ws)['status']!='PASS'


def test_large_json_integer_returns_structured_error(tmp_path):
    ws,cases,*_=workspace(tmp_path);cases[0]['expect']['vector']['values'][0]=10**1000
    dump(ws/api().CASES,cases);cfg=api().read(ws/api().CONFIG);cfg['cases_sha256']=api().sha((ws/api().CASES).read_bytes());dump(ws/api().CONFIG,cfg)
    assert api().run(ws)['status']=='ERROR'
    assert gates.check_local_hybrid(ws)[0]['severity']=='ERROR'


def test_overlapping_runs_are_rejected_without_changing_active_verdict(tmp_path,monkeypatch):
    ws,*_=workspace(tmp_path);m=api();nested=[]
    def execute(*args):
        before=(ws/m.VERDICT).read_bytes()
        nested.append(m.run(ws))
        assert (ws/m.VERDICT).read_bytes()==before
        raise RuntimeError('outer intentionally stopped')
    # Prevent recursive fixture execution, while still entering a nested run once.
    count=[0]
    def limited(*args):
        count[0]+=1
        if count[0]>1: raise RuntimeError('second execution entered')
        return execute(*args)
    monkeypatch.setattr(m,'execute',limited)
    assert m.run(ws)['status']=='ERROR'
    assert nested[0].get('code')=='LOCAL_HYBRID_BUSY'
    assert count[0]==1


def test_shared_lock_validates_paths_before_creating_or_writing(tmp_path,monkeypatch):
    import image_artifacts
    ws,*_=workspace(tmp_path)
    def unsafe(*a):raise ValueError('linked output')
    monkeypatch.setattr(image_artifacts,'owned',unsafe)
    assert api().run(ws)['status']=='ERROR'
    assert not (ws/'verification').exists()


def test_container_output_mode_on_posix_is_scoped_and_sticky(tmp_path,monkeypatch):
    calls=[]
    monkeypatch.setattr(api().os,'chmod',lambda path,mode:calls.append((path,mode)))
    api().container_output(tmp_path/'owned',posix=True)
    assert calls==[(tmp_path/'owned',0o1777)]
    sentinel=tmp_path/'existing';sentinel.mkdir()
    with pytest.raises(FileExistsError):api().container_output(sentinel,posix=True)
    assert len(calls)==1
