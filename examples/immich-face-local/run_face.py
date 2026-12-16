"""Build and check a local Immich face split with the standard M2S artifact tools."""
import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SHARED = ROOT.parent / 'immich-clip-local'
sys.path[:0] = [str(ROOT.parents[1] / 'm2s-mcp-server'), str(SHARED)]
import hybrid_contract as contract
import image_artifacts as artifacts
import judge
import lambda_image as template
import lambda_local_judge as rie
import local_hybrid_judge as local
import wrap_m2s
from smoke import multipart
from face_policy import PINS
from face_checks import check_faces

FACE_TEMPLATE = 'output/face/template.yaml'
REPORT = 'verification/face_result.json'
# Expected (face count, minimum score) for the fixed public samples.
EXPECT = {'positive': (1, .7), 'no-face': (0, .7), 'high-threshold': (0, 1.0),
          'mixed-empty-group': (1, .7)}


def cases(inputs):
    for name, expected in PINS['samples'].items():
        local.require(artifacts.digest(inputs / name) == expected, 'Sample differs: ' + name)
    result = []

    def add(cid, dest, entries=None, sample=None, status=200, path='/predict'):
        raw, headers, expect = b'', {}, {'status': status}
        if entries is not None:
            text = entries if isinstance(entries, str) else json.dumps(entries)
            raw, mime = multipart({'entries': text}, inputs / sample if sample else None)
            headers['Content-Type'] = mime
        if sample and status == 200:
            w, h = (600, 400) if sample == 'coffee.png' else (512, 512)
            expect['fields'] = {'imageWidth': w, 'imageHeight': h}
        result.append({'id': cid, 'destination': dest, 'expect': expect, 'request': {
            'method': 'POST' if entries is not None else 'GET', 'path': path + '?m2s_case=' + cid,
            'headers': headers, 'body_b64': base64.b64encode(raw).decode('ascii')}})

    slot = {'modelName': PINS['model']}

    def pair(score):
        detection = {**slot, 'options': {'minScore': score}}
        return {'facial-recognition': {'detection': detection, 'recognition': slot}}

    add('positive', 'migrate', pair(.7), 'astronaut.png')
    add('no-face', 'migrate', pair(.7), 'coffee.png')
    add('high-threshold', 'migrate', pair(1.0), 'astronaut.png')
    add('missing-image', 'migrate', pair(.7), status=400)
    add('bad-options', 'migrate', pair('bad'), status=422)
    add('mixed-empty-group', 'retain', {**pair(.7), 'ocr': {}}, 'astronaut.png')
    invalid = {'modelName': []}
    add('bad-clip', 'retain', {'clip': {'visual': invalid}}, status=422)
    add('bad-ocr', 'retain', {'ocr': {'detection': invalid}}, status=422)
    add('mixed-invalid', 'retain', {**pair(.7), 'clip': {'visual': invalid}}, status=422)
    add('invalid-json', 'retain', '{', status=422)
    add('empty-tasks', 'retain', {}, status=422)
    add('health', 'retain', path='/ping')
    add('not-found', 'retain', status=404, path='/does-not-exist')
    return result


def recipe(source, inputs, cases_sha):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(source), *args], encoding='utf-8').strip()

    local.require(git('rev-parse', 'HEAD') == PINS['source_commit'], 'Immich revision differs')
    git('diff', '--exit-code', 'HEAD', '--', 'machine-learning/immich_ml', 'LICENSE')
    files = []

    def add(src, dest, expected=None):
        sha = artifacts.digest(src)
        local.require(expected is None or sha == expected, 'Model hash differs: ' + src.name)
        files.append({'source': str(src), 'destination': dest, 'sha256': sha})

    package = git('ls-files', 'machine-learning/immich_ml').splitlines()
    local.require('machine-learning/immich_ml/main.py' in package, 'Missing Immich source')
    for name in package:
        add(source / name, '/usr/src/' + name.removeprefix('machine-learning/'))
    add(source / 'LICENSE', '/opt/face/IMMICH-LICENSE')
    for item in PINS['files']:
        model = Path(item['path']).parts[0] + '.onnx'
        add(inputs / model, '/opt/face-model/' + item['path'], item['sha256'])
    add(ROOT / 'face_policy.py', '/opt/face/scope_rules.py')
    add(ROOT / 'pins.json', '/opt/face/pins.json')
    for name in ('clip_runtime.py', 'hybrid_app.py'):
        add(SHARED / name, '/opt/face/' + name)

    def command(factory, port=3003):
        return ['python', '-m', 'uvicorn', 'scope_rules:' + factory, '--factory',
                '--host', '0.0.0.0', '--port', str(port), '--workers', '1']

    env = {'PYTHONPATH': '/opt/face:/usr/src', 'MACHINE_LEARNING_CACHE_FOLDER': '/tmp/immich-face',
           'MACHINE_LEARNING_MODEL_REVISION': 'main', 'MACHINE_LEARNING_REQUEST_THREADS': '1',
           'HF_HUB_OFFLINE': '1', 'HF_HUB_DISABLE_TELEMETRY': '1', 'HF_HOME': '/tmp/hf',
           'TRANSFORMERS_CACHE': '/tmp/hf', 'CUDA_CACHE_PATH': '/tmp/jit/cuda',
           'AMD_COMGR_CACHE_DIR': '/tmp/jit/comgr', 'NEO_CACHE_DIR': '/tmp/jit/neo'}
    scope, policy = '/opt/face/migration_scope.json', '/opt/face/m2s_scope.py'
    return {'version': 1, 'platform': 'linux/amd64', 'base_image': PINS['image'], 'files': files,
            'runtime': {'user': '10001:10001', 'workdir': '/opt/face',
                        'command': command('target'), 'env': env},
            'scope_destination': scope, 'policy_destination': policy,
            'local_hybrid': {'version': 1, 'cases_sha256': cases_sha,
                'commands': {'migrate': [], 'retain': command('original'), 'gateway': command('gateway', 3004)},
                'ports': {'migrate': 3003, 'retain': 3003, 'gateway': 3004},
                'gateway_env': {'M2S_FACE_URL': 'http://migrate:3003', 'M2S_RETAINED_URL': 'http://retain:3003'},
                'image_scope_path': scope, 'image_policy_path': policy}}


def prepare(ws, source, inputs, runtime):
    local.require(not ws.exists(), 'Use a new workspace to preserve prior evidence')
    tests = cases(inputs)
    ws.mkdir(parents=True)
    local.write(ws / local.CASES, tests)
    (ws / 'storage').mkdir()
    (ws / local.SCOPE).write_bytes((ROOT / 'migration_scope.json').read_bytes())
    local.write(ws / artifacts.RECIPE, recipe(source, inputs, artifacts.digest(ws / local.CASES)))
    adapted = template.prepare_recipe(ws, runtime / 'lambda-adapter', template.ADAPTER_SHA256)
    local.write(ws / artifacts.RECIPE, adapted)
    wrap_m2s.analyze(str(source / 'machine-learning'), str(ws))
    print('Source analysis and case preparation complete', flush=True)


def passed(name, result):
    local.require(result['status'] == 'PASS', name + ' failed: ' +
                  str(result.get('error', result.get('failures', 'see workspace verdict'))))
    print(name, 'PASS', flush=True)
    return result


def face_template(ws):
    # Keep the shared generator's receipt intact. Change only the example name and references.
    doc = local.read(ws / template.TEMPLATE)
    doc['Description'] = 'Immich face image. ECR binding and AWS deployment unverified.'
    doc['Resources']['FaceFunction'] = doc['Resources'].pop('ClipFunction')
    for key, logical_id in [('FunctionArn', 'FaceFunction'), ('FunctionUrl', 'FaceFunctionUrl')]:
        doc['Outputs'][key]['Value']['Fn::GetAtt'][0] = logical_id
    return doc


def check_pins(ws, built):
    """Reject evidence from a different example, model or earlier route policy."""
    local.require(built['base_image'] == PINS['image'], 'Immich image differs')
    local.require(local.read(ws / local.SCOPE) == local.read(ROOT / 'migration_scope.json'),
                  'Selected tasks differ')
    actual = {item['destination']: item['sha256'] for item in built['files']}
    expected = {'/opt/face/scope_rules.py': artifacts.digest(ROOT / 'face_policy.py'),
                '/opt/face/pins.json': artifacts.digest(ROOT / 'pins.json')}
    expected.update({'/opt/face-model/' + f['path']: f['sha256'] for f in PINS['files']})
    for name, digest in expected.items():
        local.require(actual.get(name) == digest, 'Face bundle differs: ' + name)


def check(ws):
    check_pins(ws, artifacts.read_recipe(ws))
    passed('image template', template.check(ws))
    local.require(local.read(ws / FACE_TEMPLATE) == face_template(ws), 'Face SAM template differs')
    verdict = passed('frozen HTTP', contract.check(ws))
    passed('Lambda evidence', rie.check(ws))
    baseline = local.read(ws / contract.MANIFEST)['baseline']

    def rows(report):
        return {r['id']: r for r in local.read(ws / report['run_dir'] / 'responses/raw.json')}

    def payload(row):
        return local.strict_json(local.decode(row['body_b64']))

    original = rows(baseline)
    http = rows(local.read(ws / local.VERDICT))
    events = rows(local.read(ws / rie.VERDICT))
    comparisons = {}
    for cid, (count, score) in EXPECT.items():
        ref = payload(original[cid]['original'])
        comparisons[cid] = {'http': check_faces(payload(http[cid]), ref, count, score)}
        if cid != 'mixed-empty-group':
            out = payload(rie._response(events[cid]))
            comparisons[cid]['lambda'] = check_faces(out, ref, count, score)
    return {'status': 'PASS', 'scope': 'local_immich_face_pair', 'cloud_ready': False,
            'model': PINS['model'], 'image_id': local.read(ws / local.CONFIG)['image_id'],
            'http': {key: verdict[key] for key in ('cases_run', 'migrated', 'retained')},
            'lambda_cases': len(events), 'comparisons': comparisons,
            'face_template_sha256': artifacts.digest(ws / FACE_TEMPLATE)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['all', 'prepare', 'build', 'baseline', 'bound', 'lambda', 'check'])
    parser.add_argument('--workspace', required=True, type=Path)
    for name in ('source', 'inputs', 'runtime'):
        parser.add_argument('--' + name, type=Path)
    args = parser.parse_args()
    ws = args.workspace.absolute()
    stage = args.stage
    if stage in ('all', 'prepare'):
        if not all([args.source, args.inputs, args.runtime]):
            parser.error('prepare requires --source, --inputs and --runtime')
        prepare(ws, args.source.absolute(), args.inputs.absolute(), args.runtime.absolute())
    artifacts.safe_workspace(ws)
    for name in (FACE_TEMPLATE, REPORT):
        artifacts.owned(ws, ws / name)
    if stage != 'check' and (ws / REPORT).exists():
        local.write(ws / REPORT, {'status': 'INCOMPLETE', 'stage': stage, 'cloud_ready': False})
    if stage in ('all', 'build'):
        passed('build', artifacts.build(ws))
        passed('SAM', template.write_template(ws))
        local.write(ws / FACE_TEMPLATE, face_template(ws))
    if stage in ('all', 'baseline'):
        passed('baseline HTTP', judge.run_judge(ws, mode='local-hybrid'))
        passed('freeze', contract.freeze(ws))
    if stage in ('all', 'bound'):
        passed('bound HTTP', judge.run_judge(ws, mode='local-hybrid'))
        passed('contract', contract.check(ws))
    if stage in ('all', 'lambda'):
        if not args.runtime:
            parser.error('lambda requires --runtime')
        passed('local Lambda', rie.run(ws, args.runtime.absolute() / 'aws-lambda-rie', rie.RIE_SHA256))
    if stage in ('all', 'lambda', 'check'):
        result = check(ws)
        if stage == 'check':
            local.require(result == local.read(ws / REPORT), 'Saved face result differs')
        else:
            local.write(ws / REPORT, result)
        print(json.dumps(result))


if __name__ == '__main__':
    main()
