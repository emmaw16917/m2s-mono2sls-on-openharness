"""Offline regression tests with small source inputs and fake receipts."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from face_team import discovery as d


def fixture():
    ts = """
export enum ModelTask {
  FACIAL_RECOGNITION = 'facial-recognition',
  OCR = 'ocr',
  SEARCH = 'clip',
}
export enum ModelType {
  DETECTION = 'detection',
  RECOGNITION = 'recognition',
  VISUAL = 'visual',
  TEXTUAL = 'textual',
}
  async detectFaces(imagePath: string) {
    const request = { [ModelTask.FACIAL_RECOGNITION]: {
       [ModelType.DETECTION]: { modelName, options: { minScore } },
       [ModelType.RECOGNITION]: { modelName } } };
    return this.predict<Face>({ imagePath }, request);
  }
  async encodeImage(imagePath: string) {
    const request = { [ModelTask.SEARCH]: { [ModelType.VISUAL]: { modelName } } };
    return this.predict<Image>({ imagePath }, request);
  }
  async encodeText(text: string) {
    const request = { [ModelTask.SEARCH]: { [ModelType.TEXTUAL]: { modelName } } };
    return this.predict<Text>({ text }, request);
  }
  async ocr(imagePath: string) {
    const request = { [ModelTask.OCR]: {
      [ModelType.DETECTION]: { modelName }, [ModelType.RECOGNITION]: { modelName } } };
    return this.predict<Ocr>({ imagePath }, request);
  }
    fetch(new URL('predict', url), { method: 'POST', body: formData });
    formData.append('entries', JSON.stringify(config));
    formData.append('image', file);
"""
    main = """def get_entries(entries: str = Form()): pass
@app.post("/predict")
async def predict(entries = Depends(get_entries), image = File(default=None)): pass
"""
    pipeline = """class PipelineRequest:
    clip: Clip = field()
    facial_recognition: Annotated[Face, Field(alias="facial-recognition")] = field()
    ocr: Ocr = field()
    def entries(self):
        if (d := self.facial_recognition.detection) is not None: yield d.entry(FaceDetector)
        if (r := self.facial_recognition.recognition) is not None: yield r.entry(FaceRecognizer)
        if (v := self.clip.visual) is not None: yield v.entry(Visual)
        if (t := self.clip.textual) is not None: yield t.entry(Text)
        if (o := self.ocr.detection) is not None: yield o.entry(TextDetector)
        if (x := self.ocr.recognition) is not None: yield x.entry(TextRecognizer)
"""
    recog = """class FaceRecognizer:
    depends = [(ModelType.DETECTION, ModelTask.FACIAL_RECOGNITION)]
    identity = (ModelType.RECOGNITION, ModelTask.FACIAL_RECOGNITION)
"""
    return {'client':ts,'main':main,'pipeline':pipeline,'recognition':recog}


def test_extracts_real_request_groups_and_dependency():
    doc = d.analyze(fixture())
    assert doc['groups'] == {'facial-recognition':['detection','recognition'],
                             'ocr':['detection','recognition'], 'clip':['visual','textual']}
    assert doc['calls']['detectFaces']['slots'] == ['detection','recognition']
    assert doc['calls']['encodeText']['slots'] == ['textual']
    assert doc['dependencies'] == {'recognition':['detection']}
    assert d.scope(doc)['routes'][0]['selector']['allowed_tasks'] == [
        ['facial-recognition','detection'], ['facial-recognition','recognition']]


@pytest.mark.parametrize('key,old,new', [
    ('client','[ModelType.RECOGNITION]:','[ModelType.VISUAL]:'),
    ('client',"new URL('predict'","new URL('different'"),
    ('client',"append('entries'","append('payload'"),
    ('client','minScore','otherScore'),
    ('main','Depends(get_entries)','Depends(other)'),
    ('main','@app.post','@app.get'),
    ('pipeline','self.facial_recognition.detection','self.ocr.detection'),
    ('pipeline','alias="facial-recognition"','alias="wrong"'),
    ('recognition','ModelType.DETECTION','ModelType.RECOGNITION'),
    ('recognition','ModelTask.FACIAL_RECOGNITION','ModelTask.OCR'),
])
def test_changed_evidence_refuses_generation(key,old,new):
    src = fixture()
    assert old in src[key]
    src[key] = src[key].replace(old,new,1)
    with pytest.raises(ValueError):
        d.analyze(src)


def test_candidate_starts_blank_and_rejects_delegation():
    from face_team import contract as c
    code = c.render(d.analyze(fixture()))
    c.validate_code(code)
    assert 'scope_rules:target' not in code and 'get_entries' in code
    for value in [c.STUB, '', 'def wrong(', 'from scope_rules import target\napp = target()',
                  code.replace('get_entries', 'other_parser'), code.replace('422', '200')]:
        with pytest.raises(ValueError):
            c.validate_code(value)


def test_generated_entry_uses_source_route_and_preserves_parser(monkeypatch):
    from face_team import contract as c
    import sys
    parser = lambda entries: [entries]
    app = SimpleNamespace(dependency_overrides={})
    def classify(scope, method, path, body):
        assert (method,path) == ('POST','/predict')
        return 'migrate' if body.get('entries') == 'pair' else 'retain'
    class Rejected(Exception): pass
    for name, module in {'immich_ml.main':SimpleNamespace(get_entries=parser),
                         'fastapi':SimpleNamespace(Form=lambda:None, HTTPException=Rejected),
                         'scope_rules':SimpleNamespace(original=lambda:app, request_destination=classify, SCOPE={})}.items():
        monkeypatch.setitem(sys.modules, name, module)
    fixture_code = c.render(d.analyze(fixture()))
    # Only the local deterministic test compiler runs in this unit test.
    exec(fixture_code, {})
    handler = app.dependency_overrides[parser]
    assert handler('pair') == ['pair']
    with pytest.raises(Rejected):
        handler('other')


def test_only_entry_hash_may_change():
    from face_team import contract as c
    seed = {'runtime':{'command':['face_app:app']}, 'files':[
        {'source':'fixed','destination':'/opt/face/pins.json','sha256':'1'},
        {'source':'owned','destination':c.DEST,'sha256':'placeholder'}]}
    candidate = json.loads(json.dumps(seed))
    candidate['files'][1]['sha256'] = 'generated'
    c.match_recipe(seed, candidate)
    for alter in ('command','source','pin','extra'):
        bad = json.loads(json.dumps(candidate))
        if alter == 'command': bad['runtime']['command'] = ['scope_rules:target']
        if alter == 'source': bad['files'][1]['source'] = 'outside'
        if alter == 'pin': bad['files'][0]['sha256'] = 'different'
        if alter == 'extra': bad['files'].append(bad['files'][0])
        with pytest.raises(ValueError):
            c.match_recipe(seed, bad)


def test_model_mode_requires_grant(monkeypatch):
    from face_team import runner as r
    monkeypatch.setenv('M2S_AWS','0')
    assert r.execution(False, None) == 'offline-generator'
    assert r.execution(True, 5000) == 'model-backed'
    for allowed,budget in [(False,100),(True,None),(True,0),(True,-1)]:
        with pytest.raises(ValueError):
            r.execution(allowed,budget)
    monkeypatch.setenv('M2S_AWS','1')
    with pytest.raises(ValueError):
        r.execution(False,None)


def test_mode_cannot_change_on_resume(tmp_path):
    from face_team import runner as r
    tmp = tmp_path/'mode.json'
    tmp.write_text('{"execution":"offline-generator"}',encoding='utf-8')
    r.bind_mode(tmp,'offline-generator')
    with pytest.raises(ValueError):
        r.bind_mode(tmp,'model-backed')


def test_monitor_counts_all_agent_attempts(tmp_path):
    from face_team import runner as r
    for task, cost in [('FACE-P1-a1',10),('FACE-I1-a1',30),('FACE-I1-a2',15),('FACE-R1-a1',5)]:
        directory = tmp_path/'run'/task
        directory.mkdir(parents=True)
        usage = {'usage':{'input_tokens':cost,'output_tokens':2}}
        (directory/'stream.jsonl').write_text(json.dumps(usage)+'\n{"incomplete"',encoding='utf-8')
    assert r.usage(tmp_path) == (68,32)


def test_plain_review_progress_and_actual_usage(tmp_path):
    from face_team import runner as r
    root = tmp_path/'run'/'FACE-R1-a1'
    root.mkdir(parents=True)
    stream = root/'stream.jsonl'
    stream.write_text('image template PASS\nfrozen HTTP PASS\nLambda evidence PASS\n{"ok":true}\n',
                      encoding='utf-8')
    assert r.usage(tmp_path) == (0,0)
    with stream.open('a',encoding='utf-8') as out:
        out.write('{"usage":{"input_tokens":13,"output_tokens":8}}\n')
    assert r.usage(tmp_path) == (21,21)


@pytest.mark.parametrize('line',['{"usage":invalid}\n','{"usage":{"output_tokens":-3}}\n',
                                '{"usage":{"input_tokens":"bad"}}\n'])
def test_corrupt_usage_is_not_ignored(tmp_path,line):
    from face_team import runner as r
    root = tmp_path/'run'/'FACE-I1-a2'
    root.mkdir(parents=True)
    (root/'stream.jsonl').write_text(line,encoding='utf-8')
    with pytest.raises(ValueError):
        r.usage(tmp_path)


def test_task_layout_and_permissions():
    from face_team import contract as c, runner as r
    cfg = {'identity':{'package':'face','dir':'face','functions':['face-ml']},'image_inputs_sha256':'a'*64}
    tasks = r.tasks(cfg).tasks
    assert [s.id for s in tasks] == ['FACE-'+k for k in ('P1','I1','BUILD','VERIFY','R1','DONE')]
    for i,spec in enumerate(tasks):
        assert spec.deps == ((tasks[i-1].id,) if i else ())
        if spec.runner == 'agent':
            assert all(not p.startswith(('judge/', 'coord/', 'verification/')) for p in spec.scope)
            assert spec.mode == 'local-image-shared'
    assert tasks[1].scope == (c.ENTRY,'storage/stage_reports/FACE-I1.json')


def test_previous_result_cannot_replace_current_review(monkeypatch):
    from face_team import contract as c
    monkeypatch.setattr(c, 'owned', lambda ws, name:name)
    monkeypatch.setattr(c, 'digest', lambda path:'new')
    monkeypatch.setattr(c, 'read', lambda path:{'decision':'accept','validation_sha256':'old'})
    with pytest.raises(ValueError):
        c.check_review(None)


@pytest.fixture
def face_brief_job(tmp_path_factory, monkeypatch):
    from face_team import runner as r
    from coord.workers import WorkerJob

    # Keep synthetic files short even when Windows gives pytest a deep temp path.
    tmp_path = tmp_path_factory.mktemp('fb')
    ws = tmp_path / '人脸 验收'
    source = tmp_path / 'src'
    monkeypatch.setattr(d, 'SOURCES', {key: key for key in d.SOURCES})
    source.mkdir()
    evidence = {}
    for key, name in d.SOURCES.items():
        path = source / name
        path.write_text(''.join(f'{key} line {i}\n' for i in range(1, 241)), encoding='utf-8')
        evidence[name] = r.c.digest(path)
    cfg = {'source':str(source), 'discovery':{**d.analyze(fixture()), 'evidence':evidence},
           'model':'buffalo_s', 'inputs':'inputs', 'runtime':'runtime', 'base':'base', 'old_entry':'old',
           'identity':{'package':'face','dir':'face','functions':['face-ml']}, 'image_inputs_sha256':'a'*64}
    monkeypatch.setattr(r.c, 'config', lambda path:cfg)
    (ws/'storage').mkdir(parents=True)
    (ws/'verification').mkdir()
    (ws/r.c.PLAN).write_text('{"reason":"paired call"}',encoding='utf-8')
    (ws/r.c.VALID).write_text('{"token":"receipt-for-this-run"}',encoding='utf-8')

    def job(task):
        spec = r.tasks(cfg).get(task)
        return WorkerJob(task_id=task,attempt=1,role=spec.role,ws=ws,coord_dir=ws/'coord',
                         system_prompt='',prompt='',scope=spec.scope,max_turns=spec.max_turns,
                         timeout_s=spec.timeout_min*60,mode=spec.mode,pipeline=r.NAME,
                         deny_read=('prior-run',),deny_write=('frozen',))
    return job, cfg


@pytest.mark.parametrize('task', ['FACE-P1','FACE-I1','FACE-R1'])
def test_face_brief_delivery(face_brief_job, task):
    from face_team import runner as r
    from coord.workers import INLINE_PROMPT_LIMIT
    job, cfg = face_brief_job
    initial = job(task)
    delivered = r.ScopedLauncher(SimpleNamespace(start=lambda value:value)).start(initial)
    text = delivered.prompt
    assert len(text) < INLINE_PROMPT_LIMIT
    assert json.dumps([str(initial.ws/p) for p in initial.scope],ensure_ascii=False) in text
    assert 'directory listing' in delivered.system_prompt.lower() or 'listing commands' in delivered.system_prompt
    assert all(word in delivered.system_prompt for word in ('bash','write_file','mcp__m2s-server__submit_task','report_blocked'))
    assert delivered.scope == initial.scope and delivered.mode == initial.mode
    assert 'prior-run' in delivered.deny_read and 'frozen' in delivered.deny_write
    assert cfg['old_entry'] in delivered.deny_read and str(initial.ws/'judge') in delivered.deny_write
    if task == 'FACE-R1':
        assert 'receipt-for-this-run' in text and r.c.digest(initial.ws/r.c.VALID) in text
        assert 'Do not claim a cloud deployment' in text
        assert all(f'{key} line ' not in text for key in d.SOURCES)
    else:
        for key, line in [('client',190),('client',231),('main',141),('main',170),
                          ('pipeline',52),('pipeline',69),('pipeline',81),('recognition',26)]:
            assert f'{line}: {key} line {line}' in text
        assert all(f'{key} line 1\n' not in text for key in d.SOURCES)
        assert 'client line 204' not in text and 'main line 150' not in text
        if task == 'FACE-I1':
            assert 'paired call' in text and 'failing placeholder' in text
        else:
            assert all(sha in text for sha in cfg['discovery']['evidence'].values())


@pytest.mark.parametrize('change', ['digest','truncated'])
def test_face_brief_bad_source_stops_before_launch(face_brief_job, change):
    from face_team import runner as r
    job, cfg = face_brief_job
    name = d.SOURCES['client']
    source = Path(cfg['source']) / name
    if change == 'digest':
        source.write_text('changed\n'*240,encoding='utf-8')
    else:
        source.write_text('short\n',encoding='utf-8')
        cfg['discovery']['evidence'][name] = r.c.digest(source)
    launcher = r.ScopedLauncher(SimpleNamespace(start=lambda _:pytest.fail('unexpected worker launch')))
    with pytest.raises(ValueError):
        launcher.start(job('FACE-P1'))
