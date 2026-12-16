"""Freeze an existing face oracle and bind a new, independently built ASGI entry."""
import ast
import copy
from pathlib import Path
import shutil
import sys

from clip_team.contract import owned, require_new_workspace
from coord import packages
from face_team import discovery
import hybrid_contract as frozen
import image_artifacts as artifacts
import lambda_image as template
import lambda_local_judge as rie
import local_hybrid_judge as local
from local_hybrid_judge import read, write, require
from image_artifacts import digest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / 'examples/immich-face-local'
sys.path.insert(0, str(EXAMPLE))
import run_face as face
import run_face_client as client
from run_handoff import case_identity

CONFIG = 'storage/face_inputs.json'
BINDING = 'coord/face_inputs.json'
PLAN = 'storage/face_plan.json'
REVIEW = 'storage/face_review.json'
VALID = 'verification/face_validation.json'
RESULT = 'verification/face_team_result.json'
ENTRY = 'output/image_sources/face/face_app.py'
DEST = '/opt/face/face_app.py'
STUB = 'raise RuntimeError("Missing generated face entry")\n'
LIMITS = {'scope':'immich_face_local_generation', 'aws_validated':False,
          'full_immich_verified':False, 'performance_verified':False, 'legacy_pipeline_verified':False}


def render(doc):
    """Free deterministic implementation for the inferred, pinned adapter contract."""
    require(doc['parser'] == 'get_entries' and doc['field'] == 'entries', 'Unsupported parser')
    return f'''"""Generated from Immich {doc["selected"]} and its ML dependency."""
from fastapi import Form, HTTPException
from scope_rules import SCOPE, original, request_destination

app = original()
from immich_ml.main import get_entries


def selected_entries(entries: str = Form()):
    parsed = get_entries(entries)
    if request_destination(SCOPE, {doc["method"]!r}, {doc["path"]!r}, {{{doc["field"]!r}: entries}}) != 'migrate':
        raise HTTPException(422, 'Expected the complete face request')
    return parsed


app.dependency_overrides[get_entries] = selected_entries
'''


def validate_code(code):
    require(code.strip() and code.strip() != STUB.strip(), 'Generate the missing face entry')
    try:
        tree = ast.parse(code)
        compile(tree, 'face_app.py', 'exec')
    except SyntaxError as exc:
        raise ValueError('Invalid entry syntax: ' + str(exc)) from exc
    allowed = {'fastapi': {'Form','HTTPException'}, 'scope_rules': {'original','SCOPE','request_destination'},
               'immich_ml.main': {'get_entries'}}
    imports = set()
    for part in ast.walk(tree):
        require(not isinstance(part, ast.Import), 'Use direct imports from the supplied runtime API')
        if isinstance(part, ast.ImportFrom):
            names = {n.name for n in part.names}
            require(part.level == 0 and names <= allowed.get(part.module, set()) and
                    all(n.asname is None for n in part.names), 'Unexpected import or previous target')
            imports |= names
    require(imports == set.union(*allowed.values()), 'Incomplete runtime imports')
    calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    require({'get_entries','original','request_destination','HTTPException','Form'} <= calls
            and any(isinstance(n, ast.Constant) and n.value == 422 for n in ast.walk(tree))
            and any(isinstance(n, ast.Subscript) and ast.unparse(n) == 'app.dependency_overrides[get_entries]'
                    and isinstance(n.ctx, ast.Store) for n in ast.walk(tree)),
            'Use the official app, parser, 422 guard and dependency override')


def match_recipe(seed, actual):
    expected = copy.deepcopy(seed)
    row = one_entry(expected)
    row['sha256'] = one_entry(actual)['sha256']
    require(expected == actual, 'Only the generated entry hash may change')


def one_entry(recipe):
    return discovery.one((i for i in recipe['files'] if i['destination'] == DEST), 'face entry')


def prepare(ws, base):
    base = Path(base).absolute()
    old = artifacts.read_recipe(base)
    by_dest = {i['destination']:Path(i['source']) for i in old['files']}
    source = by_dest['/usr/src/immich_ml/main.py'].parents[2]
    inputs = by_dest['/opt/face-model/detection/model.onnx'].parent
    runtime = by_dest[template.ADAPTER_DESTINATION].parent
    ws = require_new_workspace(ws, [base, source, inputs, runtime, ROOT/'m2s-mcp-server', EXAMPLE])
    doc = discovery.inspect(source)
    require(discovery.scope(doc) == read(base / local.SCOPE), 'Inferred scope differs from the frozen baseline')
    require(face.check(base) == read(base / face.REPORT), 'Base face result is stale')
    expected = face.cases(inputs)
    require([case_identity(c) for c in read(base / local.CASES)] == [case_identity(c) for c in expected],
            'Base requests do not match pinned inputs')
    rie._rie(runtime / 'aws-lambda-rie', rie.RIE_SHA256)
    recipe = face.recipe(source, inputs, digest(base / local.CASES))
    for item in recipe['files']:
        require(digest(by_dest[item['destination']]) == item['sha256'], 'Unverified runtime or source')
    manifest = read(base / frozen.MANIFEST)
    baseline = manifest['baseline']
    paths = [local.CASES, local.SCOPE, frozen.MANIFEST, frozen.FACTS]
    paths += [baseline['run_dir'] + '/' + name for name in baseline['evidence']]
    for name in paths:
        src, dest = owned(base, name), owned(ws, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    require(frozen.check_frozen(ws)['status'] == 'PASS', 'Copied baseline is inconsistent')
    entry = owned(ws, ENTRY)
    entry.parent.mkdir(parents=True)
    entry.write_text(STUB, encoding='utf-8')
    recipe['files'].append({'source':str(entry), 'destination':DEST, 'sha256':digest(entry)})
    cmd = recipe['runtime']['command']
    pos = cmd.index('scope_rules:target')
    require(cmd[pos+1] == '--factory', 'Unexpected base command')
    cmd[pos:pos+2] = ['face_app:app']
    write(ws / artifacts.RECIPE, recipe)
    recipe = template.prepare_recipe(ws, runtime/'lambda-adapter', template.ADAPTER_SHA256)
    write(ws / artifacts.RECIPE, recipe)
    work = 'storage/work_packages.json'
    write(ws / work, {'impl_packages':{'face':{'artifact_type':'local-image','dir':'face','functions':['face-ml']}}})
    identity = packages.local_image_identity(ws)
    auth = packages.capture_image_inputs(ws, 'FACE-I1', identity, [])
    paths += [work, template.CONFIG]
    immutable = {i['source']:i['sha256'] for i in recipe['files'] if i['destination'] != DEST}
    for p in [runtime/'aws-lambda-rie', *(inputs / n for n in face.PINS['samples']),
              *(source / n for n in doc['evidence']), face.SHARED/'lambda_bridge.py',
              face.SHARED/'run_handoff.py', EXAMPLE/'run_face.py', EXAMPLE/'run_face_client.py',
              EXAMPLE/'official_face.cjs', EXAMPLE/'face_checks.py',
              *(Path(__file__).parent / n for n in ('runner.py','contract.py','discovery.py','offline.py'))]:
        immutable[str(p)] = digest(p)
    cfg = {'schema':1, 'source':str(source), 'base':str(base), 'inputs':str(inputs), 'runtime':str(runtime),
           'discovery':doc, 'model':face.PINS['model'], 'recipe':recipe, 'image_inputs_sha256':auth,
           'identity':identity, 'frozen':{n:digest(ws/n) for n in paths}, 'immutable':immutable,
           'old_entry':str(by_dest['/opt/face/scope_rules.py'])}
    write(ws / CONFIG, cfg)
    write(ws / BINDING, {'sha256':digest(ws/CONFIG)})
    write(ws / RESULT, {'status':'PREPARED', **LIMITS, 'real_agent_run':False})
    return {'status':'PREPARED', 'workspace':str(ws), 'model':cfg['model'], 'selected':doc['selected'],
            'groups':doc['groups'], 'frozen_cases':len(expected), 'generated':False}


def config(ws):
    require(read(owned(ws,BINDING)) == {'sha256':digest(owned(ws,CONFIG))}, 'Input binding differs')
    cfg = read(ws/CONFIG)
    require(cfg['schema'] == 1, 'Unsupported face schema')
    for name,sha in cfg['frozen'].items():
        require(digest(owned(ws,name)) == sha, 'Frozen input changed: ' + name)
    for name,sha in cfg['immutable'].items():
        path = Path(name)
        require(path.is_absolute() and not any(artifacts.linked(p) for p in (path,*path.parents))
                and digest(path) == sha, 'Pinned input changed: ' + path.name)
    return cfg


def plan_fields(cfg):
    doc = cfg['discovery']
    return {'decision':'proceed', 'model':cfg['model'], 'route':discovery.scope(doc)['routes'][0],
            'method_name':doc['selected'], 'dependencies':doc['dependencies'],
            'retain':[*doc['retained'],'partial','mixed','other-model','unknown'], 'target':'local-lambda-image',
            'evidence':doc['evidence']}


def check_plan(ws):
    cfg = config(ws)
    plan = read(owned(ws, PLAN))
    require(isinstance(plan, dict) and isinstance(plan.get('reason'), str) and plan['reason'].strip(),
            'Missing planning rationale')
    expected = plan_fields(cfg)
    require(plan == {**expected,'reason':plan['reason']}, 'Plan changes the inferred route, references or model')
    return cfg


def candidate(ws):
    cfg = check_plan(ws)
    match_recipe(cfg['recipe'], read(owned(ws, artifacts.RECIPE)))
    validate_code(owned(ws, ENTRY).read_text(encoding='utf-8'))
    return cfg


def build(ws):
    cfg = candidate(ws)
    packages.validate_managed_image_recipe(ws, 'FACE-I1', cfg['image_inputs_sha256'])
    match_recipe(cfg['recipe'], read(ws/artifacts.RECIPE))
    if artifacts.check(ws)['status'] != 'PASS':
        face.passed('face build', artifacts.build(ws))
    face.passed('face template', template.write_template(ws))
    write(owned(ws,face.FACE_TEMPLATE), face.face_template(ws))


def check_image(ws):
    candidate(ws)
    require(template.check(ws)['status'] == 'PASS', 'Generated image or SAM template differs')
    require(read(owned(ws,face.FACE_TEMPLATE)) == face.face_template(ws), 'Face template differs')


def client_checks(out, summary, image_id, doc):
    require(summary['status'] == 'PASS' and summary['image_id'] == image_id, 'Client image differs')
    hashes = summary['evidence']
    required = {'normal.json','outage.json','bridge.log','gateway.log','lambda.log','fixtures/official_face.cjs',
                'fixtures/official-repository.ts','fixtures/lambda_bridge.py'}
    require(required <= set(hashes), 'Missing client evidence')
    for name,sha in hashes.items():
        require(digest(owned(out,name)) == sha, 'Changed client evidence: ' + name)
    require(hashes['fixtures/official_face.cjs'] == digest(EXAMPLE/'official_face.cjs')
            and hashes['fixtures/lambda_bridge.py'] == digest(face.SHARED/'lambda_bridge.py')
            and hashes['fixtures/official-repository.ts'] == doc['evidence'][discovery.SOURCES['client']],
            'Client or bridge code differs')
    for name,sha in face.PINS['samples'].items():
        require(hashes['fixtures/' + name] == sha, 'Client sample changed')
    data = read(out/'normal.json')
    expected = [('astronaut.png',.7,1), ('coffee.png',.7,0), ('astronaut.png',1,0)]
    require(data['results'] == summary['cases'] == [
        {'file':name, 'minScore':score, 'count':count, 'equal':True} for name,score,count in expected],
        'Official client results differ')
    requests = data['requests']
    require(len(requests) == 6, 'Expected three comparisons')
    for a,b in zip(requests[::2], requests[1::2], strict=True):
        require(a['host']=='retain' and b['host']=='gateway' and a['status']==b['status']==200 and
                a['response_sha256']==b['response_sha256'], 'Official client response mismatch')
    require(summary['outage'] == read(out/'outage.json')['probes'] ==
            {'outage':502,'retained-inference':200,'ping':200}, 'Failure isolation differs')
    require(summary['boundary'] == data['probes'] == {'only-detection':400,'only-recognition':400,
            'other-model':400,'direct-rejection':422}, 'Direct or gateway boundary differs')
    client.verify_routes(data, *((out/(name+'.log')).read_text(encoding='utf-8')
                                 for name in ('gateway','bridge','lambda')))


def evidence(ws, token):
    cfg = candidate(ws)
    require(isinstance(token,str) and len(token)==32 and all(c in '0123456789abcdef' for c in token),
            'Invalid validation id')
    report = face.check(ws)
    require(report == read(owned(ws,face.REPORT)), 'Saved face result differs')
    require(report['http'] == {'cases_run':13,'migrated':5,'retained':8}
            and report['lambda_cases'] == 5, 'Incomplete candidate validation')
    out = owned(ws,'verification/face-client/' + token)
    summary = read(owned(out,'summary.json'))
    client_checks(out, summary, report['image_id'], cfg['discovery'])
    return {'token':token, 'status':'ACCEPTED', 'entry_sha256':digest(ws/ENTRY),
            'plan_sha256':digest(ws/PLAN), 'contract_sha256':digest(ws/BINDING),
            'client_sha256':digest(out/'summary.json'), 'client_cases':summary['cases'],
            'boundary':summary['boundary'], 'outage':summary['outage'], 'face':report,
            'verdict_sha256':{n:digest(ws/n) for n in (local.VERDICT, frozen.VERDICT, rie.VERDICT)}}


def check_validation(ws):
    saved = read(owned(ws,VALID))
    require(saved['status'] == 'ACCEPTED' and saved == evidence(ws,saved['token']),
            'Current validation is missing or stale')
    return saved


def verify(ws):
    import uuid
    import judge
    cfg = candidate(ws)
    runtime = Path(cfg['runtime'])
    token = uuid.uuid4().hex
    write(owned(ws, VALID), {'status':'RUNNING','token':token})
    # The baseline was frozen earlier. Only the new candidate is run here.
    if frozen.check(ws)['status'] != 'PASS':
        face.passed('generated HTTP', judge.run_judge(ws,mode='local-hybrid'))
    if rie.check(ws)['status'] != 'PASS':
        face.passed('generated Lambda', rie.run(ws, runtime/'aws-lambda-rie', rie.RIE_SHA256))
    write(owned(ws,face.REPORT), face.check(ws))
    out = owned(ws,'verification/face-client/' + token)
    client.run(ws,Path(cfg['source']),Path(cfg['inputs']),runtime,out)
    write(ws/VALID, evidence(ws,token))


def review_fields(ws):
    return {'decision':'accept', 'validation_sha256':digest(owned(ws,VALID)),
            'limitations':['local-only','no-aws','no-full-immich','no-performance-claim'], 'findings':[]}


def check_review(ws):
    review = read(owned(ws,REVIEW))
    require(review == review_fields(ws), 'Review has findings or refers to other evidence')
    return check_validation(ws)
