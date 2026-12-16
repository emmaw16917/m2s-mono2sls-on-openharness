"""Read the pinned Immich client, Python endpoint and ML graph without executing them."""
import ast
import hashlib
from pathlib import Path
import re

ML = 'machine-learning/immich_ml/'
SOURCES = {'client': 'server/src/repositories/machine-learning.repository.ts',
           'main': ML + 'main.py', 'pipeline': ML + 'pipeline.py',
           'recognition': ML + 'models/facial_recognition/recognition.py'}


def one(matches, label):
    items = list(matches)
    if len(items) != 1:
        raise ValueError('Missing or ambiguous ' + label)
    return items[0]


def node(tree, name):
    return one((n for n in tree.body if getattr(n, 'name', None) == name), name)


def client_calls(ts):
    # Deliberately limited to the checked-out Repository methods, not a TS parser.
    def enum(name):
        text = one(re.findall(r'enum\s+' + name + r'\s*\{([^}]*)\}', ts), name)
        return dict(re.findall(r"(\w+)\s*=\s*'([^']+)'", text))
    groups, slots = enum('ModelTask'), enum('ModelType')
    path, method = one(re.findall(r"fetch\(new URL\('([^']+)', url\), \{ method: '(\w+)', body: formData", ts),
                       'prediction transport')
    field = one(re.findall(r"formData.append\('([^']+)', JSON.stringify\(config\)\)", ts), 'selector')
    calls = {}
    for name, body in re.findall(r'^  async (\w+)\([^\n]*\{(.*?)^  \}', ts, re.M | re.S):
        if 'this.predict<' not in body:
            continue
        request = one(re.findall(r'const request\s*=\s*(.*?);', body, re.S), name)
        group = one(re.findall(r'\[ModelTask\.(\w+)\]', request), name + ' group')
        types = re.findall(r'\[ModelType\.(\w+)\]', request)
        if not types or group not in groups or any(t not in slots for t in types) or name in calls:
            raise ValueError('Unknown or ambiguous client request ' + name)
        calls[name] = {'group': groups[group], 'slots': [slots[t] for t in types]}
        if name == 'detectFaces' and ('minScore' not in request or '{ imagePath }, request' not in body
                                      or "formData.append('image'," not in ts):
            raise ValueError('Face options or image transport differ')
    return calls, groups, slots, (method, '/' + path, field)


def endpoint(text):
    tree = ast.parse(text)
    predict = node(tree, 'predict')
    route = one((n for n in predict.decorator_list if isinstance(n, ast.Call) and
                 isinstance(n.func, ast.Attribute) and ast.unparse(n.func.value) == 'app'), 'FastAPI route')
    defaults = dict(zip([a.arg for a in predict.args.args][::-1], predict.args.defaults[::-1]))
    dep, image = defaults.get('entries'), defaults.get('image')
    if (not isinstance(dep, ast.Call) or ast.unparse(dep.func) != 'Depends' or len(dep.args) != 1
            or not isinstance(image, ast.Call) or ast.unparse(image.func) != 'File' or not route.args):
        raise ValueError('Entry parser or image contract differs')
    parser = node(tree, ast.unparse(dep.args[0]))
    if len(parser.args.args) != 1 or not parser.args.defaults or ast.unparse(parser.args.defaults[0]) != 'Form()':
        raise ValueError('Expected multipart task field')
    return (route.func.attr.upper(), ast.literal_eval(route.args[0]), parser.args.args[0].arg), parser.name


def pipeline(text):
    request = node(ast.parse(text), 'PipelineRequest')
    names = {}
    for field in request.body:
        if isinstance(field, ast.AnnAssign):
            aliases = [ast.literal_eval(k.value) for k in ast.walk(field.annotation)
                       if isinstance(k, ast.keyword) and k.arg == 'alias']
            name = field.target.id
            names[name] = one(aliases, 'request alias') if aliases else name
    groups = {}
    for part in ast.walk(node(request, 'entries')):
        if not isinstance(part, ast.NamedExpr):
            continue
        access = ast.unparse(part.value).split('.')
        if len(access) != 3 or access[0] != 'self' or access[1] not in names:
            raise ValueError('Unknown pipeline slot')
        group = names[access[1]]
        groups.setdefault(group, []).append(access[2])
    return groups


def analyze(src):
    calls, enums, kinds, wire = client_calls(src['client'])
    route, parser = endpoint(src['main'])
    groups = pipeline(src['pipeline'])
    if wire != route or route != ('POST', '/predict', 'entries') or parser != 'get_entries':
        raise ValueError('Server and ML endpoint do not match the supported contract')
    requested = {}
    for call in calls.values():
        requested.setdefault(call['group'], []).extend(call['slots'])
    if ({g:sorted(s) for g,s in requested.items()} != {g:sorted(s) for g,s in groups.items()}
            or set(groups) != {'clip','ocr','facial-recognition'}):
        raise ValueError('Server calls and ML pipeline disagree')
    recognizer = node(ast.parse(src['recognition']), 'FaceRecognizer')
    attrs = {ast.unparse(n.targets[0]): n.value for n in recognizer.body if isinstance(n, ast.Assign)}

    def identity(value):
        if not isinstance(value, ast.Tuple) or len(value.elts) != 2:
            raise ValueError('Missing recognition identity')
        a, b = (ast.unparse(n) for n in value.elts)
        return kinds.get(a.removeprefix('ModelType.')), enums.get(b.removeprefix('ModelTask.'))

    task, group = identity(attrs.get('identity'))
    deps = attrs.get('depends')
    dependency, upstream = identity(one(getattr(deps, 'elts', []), 'dependency'))
    selected = one((name for name, c in calls.items() if c['group'] == group), 'paired call')
    if (group != upstream or group != 'facial-recognition' or selected != 'detectFaces'
            or [dependency, task] != ['detection','recognition']
            or calls[selected]['slots'] != [dependency, task]):
        raise ValueError('Cannot safely split the face dependency')
    return {'groups':groups, 'calls':calls, 'selected':selected, 'parser':parser,
            'method':wire[0], 'path':wire[1], 'field':wire[2], 'dependencies':{task:[dependency]},
            'retained':sorted(set(groups) - {group}), 'selection_basis':'paired call with local face model and oracle required'}


def inspect(source):
    texts, evidence = {}, {}
    for key, name in SOURCES.items():
        path = Path(source) / name
        data = path.read_bytes()
        texts[key] = data.decode('utf-8')
        evidence[name] = hashlib.sha256(data).hexdigest()
    return {**analyze(texts), 'evidence':evidence}


def scope(doc):
    call = doc['calls'][doc['selected']]
    return {'version':1, 'default_action':'retain', 'retained_service':'original-immich-ml',
            'routes':[{'id':'face', 'method':doc['method'], 'path':doc['path'],
                       'selector':{'body_field':doc['field'], 'encoding':'json',
                                   'allowed_tasks':[[call['group'], s] for s in call['slots']]}}]}
