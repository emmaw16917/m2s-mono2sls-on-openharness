"""Source-bound joint plan, routing contract and deterministic ASGI generation."""
import inspect
import json
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from clip_team.contract import owned, require_new_workspace
from face_team import discovery
from local_hybrid_judge import read, require, write, strict_json, HEX
from image_artifacts import digest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT/'examples/immich-joint-local'
sys.path.insert(0, str(EXAMPLE))
import run_joint as joint
import joint_gateway as template

CONFIG = 'storage/joint_inputs.json'
BIND = 'coord/joint_inputs.json'
PLAN = 'storage/joint_plan.json'
ROUTES = 'output/joint/routes.json'
ENTRY = 'output/joint/joint_gateway.py'
VALID = 'verification/joint_validation.json'
REVIEW = 'storage/joint_review.json'
RESULT = 'verification/joint_result.json'
LIMITS = {'execution': 'offline-generator', 'real_agent_run': False, 'reported_tokens': 0,
          'scope': 'joint_local_http', 'aws_validated': False, 'full_immich_verified': False,
          'legacy_pipeline_verified': False, 'performance_verified': False}


def clip_scope():
    return read(joint.CLIP/'migration_scope.json')


def plan(cfg):
    doc = cfg['doc']
    require((doc['method'], doc['path'], doc['field']) == ('POST', '/predict', 'entries'),
            'Unknown wire format')
    require(doc['dependencies'] == {'recognition': ['detection']} and doc['selected'] == 'detectFaces',
            'Face tasks must stay together')
    require(set(cfg['images']) == {'clip', 'face'} and len(set(cfg['images'].values())) == 2,
            'Two distinct accepted images are required')
    calls = doc['calls']
    selected, used = {}, set()
    for role, scope in [('clip', clip_scope()), ('face', read(joint.FACE/'migration_scope.json'))]:
        route, = scope['routes']
        select = route['selector']
        group, *others = [g for g, _ in select['allowed_tasks']]
        slots = [s for _, s in select['allowed_tasks']]
        require(all(g == group for g in others) and doc['groups'][group] == slots and
                (route['method'], route['path'], select['body_field']) ==
                (doc['method'], doc['path'], doc['field']), 'Source and target scope disagree')
        names = sorted(name for name, call in calls.items() if call['group'] == group)
        if role == 'clip':
            require(names == ['encodeImage', 'encodeText'] and
                    [calls[n]['slots'] for n in names] == [[s] for s in slots], 'Ambiguous CLIP calls')
        else:
            require(names == [doc['selected']] and calls[names[0]]['slots'] == slots, 'Incomplete face call')
        selected[role] = names
        used.update(names)
    keep = sorted(set(calls) - used)
    require(keep == ['ocr'] and calls['ocr']['group'] == 'ocr', 'Unexpected calls in pinned client')
    return {'calls': selected, 'keep': keep, 'default': 'retain', 'mixed': 'retain',
            'dependencies': doc['dependencies'], 'evidence': doc.get('evidence', {})}


def routes(cfg, proposal):
    require(proposal == plan(cfg), 'Unverified plan')
    doc = cfg['doc']
    targets = {}
    for role, names in proposal['calls'].items():
        calls = [doc['calls'][n] for n in names]
        targets[role] = {'image': cfg['images'][role], 'group': calls[0]['group'],
                         'model': cfg['models'][role], 'slots': [s for call in calls for s in call['slots']],
                         'paired': role == 'face'}
    return {**{k: doc[k] for k in ('method', 'path', 'field')}, 'targets': targets,
            'default': proposal['default'], 'mixed': proposal['mixed']}


def validate_routes(cfg, proposal, value):
    require(json.dumps(value, sort_keys=True) == json.dumps(routes(cfg, proposal), sort_keys=True),
            'Routes do not implement the approved source plan')


def inputs(clip, face):
    """Accept previous receipts and inspect the exact source behind both runs."""
    args = {'clip': clip, 'face': face}
    meta = {}
    for role, (cfg, binding) in {'clip': ('clip_team_inputs', 'clip_team_inputs_binding'),
                                 'face': ('face_inputs', 'face_inputs')}.items():
        ws = args[role]
        meta[role] = joint.checked(ws/f'storage/{cfg}.json', read(ws/f'coord/{binding}.json')['sha256'])
    source = Path(meta['clip']['source'])
    require(source.resolve() == Path(meta['face']['source']).resolve(), 'Different source trees')
    doc = discovery.inspect(source)
    require(doc == meta['face']['discovery'], 'Source changed after face acceptance')
    pins = {r: read(p/'pins.json') for r, p in [('clip', joint.CLIP), ('face', joint.FACE)]}
    for role, pin in pins.items():
        require(pin['source_tag'] == 'v3.4.2' and pin['source_commit'] == meta['clip']['source_commit']
                and pin['model'] == meta[role]['model'], 'Image source or model mismatch')
    images = {name: joint.accepted(ws, name)[0] for name, ws in args.items()}
    return {'workspaces': {k: str(v) for k, v in args.items()}, 'source': str(source),
            'inputs': meta['face']['inputs'], 'doc': doc, 'images': images,
            'models': {r: p['model'] for r, p in pins.items()},
            'receipts': {k: digest(v/f'verification/{k}_team_result.json') for k, v in args.items()}}


def tool_hashes():
    files = [Path(__file__).with_name(n) for n in ('contract.py', 'worker.py', 'runner.py')]
    files += [Path(m.__file__) for m in (joint, template, discovery)]
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in files}


def prepare(ws, clip, face):
    cfg = inputs(clip.resolve(), face.resolve())
    ws = require_new_workspace(ws, [ROOT, clip, face, cfg['source'], cfg['inputs']])
    plan(cfg)
    ws.mkdir(parents=True)
    for name in ('coord', 'storage/stage_reports', 'output/joint', 'verification'):
        (ws/name).mkdir(parents=True, exist_ok=True)
    write(ws/CONFIG, {**cfg, 'tools': tool_hashes(), 'id': uuid.uuid4().hex})
    write(ws/BIND, {'sha256': digest(ws/CONFIG)})
    write(ws/RESULT, {'status': 'PREPARED', **LIMITS})
    return read(ws/RESULT)


def config(ws):
    cfg = joint.checked(owned(ws, CONFIG), read(owned(ws, BIND))['sha256'])
    require(cfg['tools'] == tool_hashes(), 'Joint generator or local judge changed')
    require(discovery.inspect(cfg['source']) == cfg['doc'], 'Pinned source changed')
    for name, folder in cfg['workspaces'].items():
        require(digest(Path(folder)/f'verification/{name}_team_result.json') == cfg['receipts'][name],
                'Upstream receipt changed')
    return cfg


def check_plan(ws):
    cfg = config(ws)
    require(read(owned(ws, PLAN)) == plan(cfg), 'Plan no longer matches source calls')
    return cfg


def check_routes(ws):
    cfg = check_plan(ws)
    validate_routes(cfg, read(ws/PLAN), read(owned(ws, ROUTES)))
    return cfg


def render(routes_sha):
    """Generate policy and bind its JSON. Reuse only the tested HTTP transport function."""
    require(HEX.fullmatch(routes_sha), 'Invalid route digest')
    return '''"""Generated Immich gateway. Run next to its bound routes.json."""
import hashlib
import http.client
import json
from pathlib import Path
from clip_runtime import validate_tasks

source = Path(__file__)
data = source.with_name("routes.json").read_bytes()
digest = hashlib.sha256(data).hexdigest()
if digest != "%s":
    raise ValueError("Route configuration changed")
rules = json.loads(data)
print(json.dumps({"joint_entry": hashlib.sha256(source.read_bytes()).hexdigest(), "routes": digest}), flush=True)


def choose(face, clip_scope, model, method, path, fields):
    default = rules["default"]
    if method != rules["method"] or path != rules["path"] or not fields:
        return default
    raw = fields.get(rules["field"])
    if not isinstance(raw, str):
        return default
    try:
        entries = json.loads(raw)
        if not isinstance(entries, dict) or len(entries) != 1:
            return rules["mixed"]
        for role, spec in rules["targets"].items():
            if spec["group"] not in entries:
                continue
            slots = entries[spec["group"]]
            allowed = set(spec["slots"])
            if not isinstance(slots, dict) or not set(slots) <= allowed:
                return default
            if spec["paired"]:
                if set(slots) == allowed and face.PINS["model"] == spec["model"] and (
                        face.request_destination(face.SCOPE, method, path, fields) == "migrate"):
                    return role
            elif model == spec["model"] and face.policy.request_destination(
                    clip_scope, method, path, fields) == "migrate":
                validate_tasks(raw, model)
                return role
    except (ValueError, RecursionError):
        return default
    return default


''' % routes_sha + inspect.getsource(template.gateway)


def build(ws):
    check_routes(ws)
    code = render(digest(ws/ROUTES))
    compile(code, ENTRY, 'exec')
    owned(ws, ENTRY).write_text(code, encoding='utf8', newline='\n')


def check_entry(ws):
    cfg = check_routes(ws)
    require(owned(ws, ENTRY).read_bytes() == render(digest(ws/ROUTES)).encode(), 'Different gateway entry')
    return cfg


def check_boot(log, entry, routes_hash):
    markers = [strict_json(line) for line in log.splitlines() if line.startswith('{"joint_entry":')]
    require(markers == [{'joint_entry': entry, 'routes': routes_hash}],
            'Container did not load exactly this generated gateway and routing configuration')


def audit_rows(rows):
    expected = {'image': 'clip', 'text': 'clip', 'clip-error': 'clip', 'astronaut': 'clip',
                'person': 'face', 'no-face': 'face', 'face-error': 'face',
                'mixed': 'retain', 'malformed': 'retain', 'ocr-error': 'retain', 'health': 'retain'}
    keys = {('normal', name) for name in expected} | {
        (down, name) for down in ('clip', 'face') for name in ('image', 'person', 'mixed')}
    require(len(rows) == len(keys) and {(r['phase'], r['id']) for r in rows} == keys,
            'Joint cases are incomplete or duplicated')
    for row in rows:
        name = row['id']
        route = expected[name]
        status = 422 if name.endswith('-error') or name == 'malformed' else 200
        require(row['route'] == route and row['status'] == (502 if row['phase'] == route else status),
                'Unexpected joint response: ' + name)
        if row['status'] != 200:
            continue
        if name in ('image', 'text', 'mixed'):
            require(0 <= row['clip_max_abs_diff'] <= 1e-6, 'CLIP comparison failed')
        if name in ('person', 'mixed'):
            require(row['count'] == 1 and 0 <= row['embedding_max_abs_diff'] <= 1e-6
                    and 0 <= row['score_max_abs_diff'] <= 1e-6, 'Face comparison failed')
        if name == 'no-face':
            require(row['count'] == 0, 'Unexpected face')


def binding(ws):
    return {name: digest(owned(ws, name)) for name in (CONFIG, PLAN, ROUTES, ENTRY)}


def verify(ws):
    """Use the existing HTTP oracle against a new gateway. Never launch the example gateway."""
    cfg = check_entry(ws)
    before = binding(ws)
    runs = {name: joint.accepted(Path(path), name) for name, path in cfg['workspaces'].items()}
    images = {name: target['image'] for name, target in read(ws/ROUTES)['targets'].items()}
    require(images == {name: item[0] for name, item in runs.items()}, 'Accepted images changed')
    inputs_dir = Path(cfg['inputs'])
    batches, baseline = joint.samples(runs['clip'][1], runs['face'][1], inputs_dir)
    token = uuid.uuid4().hex
    out = owned(ws, 'verification/joint-runs/' + token)
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        joint.prepare_files(root, batches, inputs_dir)
        for name in (ROUTES, ENTRY):
            dest = root/'gateway'/Path(name).name
            shutil.copyfile(ws/name, dest)
            require(digest(dest) == before[name], 'Staged candidate differs')
        run, results, logs = joint.execute(images, root, out)
    check_boot(logs['gateway'], before[ENTRY], before[ROUTES])
    rows = joint.evaluate(batches, baseline, results, logs)
    audit_rows(rows)
    require(binding(ws) == before, 'Candidate changed during verification')
    log_hashes = {role: digest(out/(role+'.log')) for role in (*joint.ROLES, 'gateway')}
    write(owned(ws, VALID), {'token': token, 'run': run, 'status': 'ACCEPTED', 'binding': before,
                             'logs': log_hashes, 'checks': rows, 'images': images, **LIMITS})


def check_validation(ws):
    cfg = check_entry(ws)
    valid = read(owned(ws, VALID))
    require(valid['status'] == 'ACCEPTED' and valid['binding'] == binding(ws)
            and valid['images'] == cfg['images'] and all(valid[k] == v for k, v in LIMITS.items()),
            'Joint evidence is not bound to this candidate')
    require(re.fullmatch('[0-9a-f]{32}', valid['token']), 'Invalid validation ID')
    folder = 'verification/joint-runs/' + valid['token'] + '/'
    logs = {}
    for role in (*joint.ROLES, 'gateway'):
        path = owned(ws, folder + role + '.log')
        require(digest(path) == valid['logs'][role], 'Changed ' + role + ' log')
        logs[role] = path.read_text(encoding='utf8')
    check_boot(logs['gateway'], digest(ws/ENTRY), digest(ws/ROUTES))
    audit_rows(valid['checks'])
    events = joint.local.events_from(logs['gateway'])
    for row in valid['checks']:
        suffix = 'joint=' + row['phase'] + '-' + row['id']
        matches = [e for e in events if e['path'].endswith(suffix)]
        require(len(matches) == 1, 'Missing or duplicate event: ' + suffix)
        event = matches[0]
        require(event['m2s_route'] == row['route'] and all(event[k] == row[k] for k in
                ('status', 'request_sha256', 'response_sha256')), 'Inconsistent gateway event')
        for role in joint.ROLES:
            hits = [int(code) for _, path, code in joint.ACCESS.findall(logs[role]) if path == event['path']]
            expected = [row['status']] if role == row['route'] and row['status'] != 502 else []
            require(hits == expected, 'Inconsistent backend evidence: ' + suffix)
    return valid


def review(ws):
    valid = check_validation(ws)
    return {'decision': 'accept', 'validation_sha256': digest(ws/VALID), 'token': valid['token'],
            'requests': len(valid['checks']), 'binding': valid['binding'], **LIMITS}


def check_review(ws):
    require(read(owned(ws, REVIEW)) == review(ws), 'Review missing or bound to another candidate')
