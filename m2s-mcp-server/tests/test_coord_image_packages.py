"""Offline task/permission contracts; fake workers are not migration evidence."""
import copy
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coord import checks, packages
from coord.dispatcher import Dispatcher
from coord.template import TaskSpec, load_template
from coord.workers import WorkerJob, worker_settings
from coord.prompts import worker_prompt
from coord_fakes import make_dispatcher
from test_migration_scope import workspace, dump


def image_ws(tmp_path):
    ws = workspace(tmp_path)
    plan = json.loads((ws/'storage/work_packages.json').read_text())
    plan['impl_packages']['app']['artifact_type'] = 'local-image'
    dump(ws/'storage/work_packages.json', plan)
    source=ws.parent/(ws.name+'-original.py');source.write_text('original',encoding='utf-8')
    dump(ws/'storage/image_recipe.json', {'files':[{'source':str(source),'destination':'/app/main.py',
         'sha256':hashlib.sha256(source.read_bytes()).hexdigest()}]})  # metadata only, NOT buildable
    return ws, plan


def local_package(ws):
    assert hasattr(packages, 'local_image_package'), 'missing image package contract'
    return packages.local_image_package(ws)


def test_image_package_is_explicit_and_legacy_unchanged(tmp_path):
    ws = workspace(tmp_path)
    assert local_package(ws) is None
    ws, _ = image_ws(tmp_path)
    assert local_package(ws) == 'app'


@pytest.mark.parametrize('problem', ['unknown', 'mixed', 'two', 'unsafe-id', 'no-scope', 'no-recipe', 'empty-functions'])
def test_invalid_image_package_does_not_fall_back(tmp_path, problem):
    ws, plan = image_ws(tmp_path)
    item = plan['impl_packages']['app']
    if problem == 'unknown': item['artifact_type'] = 'container-maybe'
    if problem == 'mixed': plan['impl_packages']['other'] = {'functions': ['other']}
    if problem == 'two': plan['impl_packages']['other'] = copy.deepcopy(item)
    if problem == 'unsafe-id': plan['impl_packages']['../escape'] = plan['impl_packages'].pop('app')
    if problem == 'no-scope': (ws/'storage/migration_scope.json').unlink()
    if problem == 'no-recipe': (ws/'storage/image_recipe.json').unlink()
    if problem == 'empty-functions': item['functions'] = []
    dump(ws/'storage/work_packages.json', plan)
    with pytest.raises(ValueError): local_package(ws)


class Board:
    def __init__(self): self.data = {}
    def tasks(self): return {key:{'spec':value} for key,value in self.data.items()}
    def add_task(self, spec, deps=()): self.data[spec['id']] = {**spec, 'deps': list(deps)}
    def spec(self, task_id): return self.data[task_id]


def expansion(ws):
    d = Dispatcher(ws, ws/'source', template='v2-split', log=lambda _:None)
    d.board = Board()
    d._resolve_deps = lambda spec, *a, **kw: list(spec.deps)
    d._wire_deps = Mock()
    d._human_gate = Mock()
    return d


def test_image_expansion_keeps_dependencies_and_limits_writes(tmp_path):
    ws, _ = image_ws(tmp_path); d = expansion(ws)
    d._expand_domain(d.template.get('I1'))
    child = d.board.data['I1-app']; shared = d.board.data['I1-shared']
    assert child.get('artifact_type') == 'local-image'
    assert child['mode'] == 'local-image'
    assert child['deps'] == ['A1', 'D1:*', 'J6']
    assert child['check'] == ['gate_code_pkg', 'judge_unchanged']
    assert child['deny_read'] == ['verification/**']
    assert 'output/image_sources/app/**' in child['scope']
    assert 'storage/image_recipe.json' in child['scope']
    assert not any(p.startswith(('output/lambdas/', 'judge/')) or p == 'verification/**' for p in child['scope'])
    assert shared['mode'] == 'local-image-shared'
    assert 'I1-app' in shared['deps']
    assert not any(p.startswith('output/layers') for p in shared['scope'])


def test_legacy_expansion_does_not_enable_image_tools(tmp_path):
    ws = workspace(tmp_path); d = expansion(ws)
    d._expand_domain(d.template.get('I1'))
    item = d.board.data['I1-app']
    assert item.get('artifact_type') is None
    assert 'output/lambdas/source/clip-worker/**' in item['scope']
    assert not any('image' in s for s in item['scope'])
    assert 'I1-app' not in d.board.data['I1-shared']['deps']


def test_verifier_still_uses_original_delta_task(tmp_path):
    ws, _ = image_ws(tmp_path); d = expansion(ws)
    d._expand_domain(d.template.get('D1'))
    item = d.board.data['D1-app']
    assert item['mode'] == 'D1'
    assert item['check'] == ['delta_assets_domain', 'judge_unchanged']
    assert 'storage/image_recipe.json' not in item['scope']


def test_bad_plan_opens_existing_human_gate_before_children(tmp_path):
    ws, plan = image_ws(tmp_path)
    plan['impl_packages']['app']['artifact_type'] = 'typo'
    dump(ws/'storage/work_packages.json', plan); d = expansion(ws)
    d._expand_domain(d.template.get('I1'))
    assert not d.board.data
    assert d._human_gate.called


def test_image_gate_checks_artifact_without_claiming_zip_or_cloud(tmp_path, monkeypatch):
    import gates, image_artifacts
    ws, _ = image_ws(tmp_path)
    check = Mock(return_value={'status':'PASS', 'cloud_ready':False})
    monkeypatch.setattr(image_artifacts, 'check', check)
    monkeypatch.setattr(gates, 'run_gate', Mock(side_effect=AssertionError('must not run zip gate')))
    result = checks.gate_code_pkg(ws, {'package':'app','artifact_type':'local-image','functions':['clip-worker'],
                                     'image_identity':packages.local_image_identity(ws)})
    assert result.ok and result.detail['cloud_ready'] is False
    check.assert_called_once_with(ws)


@pytest.mark.parametrize('problem', ['missing-artifact','wrong-package','wrong-functions','scope-drift','type-deleted'])
def test_image_gate_rejects_incomplete_or_drifted_inputs(tmp_path, monkeypatch, problem):
    import image_artifacts
    ws, plan = image_ws(tmp_path)
    monkeypatch.setattr(image_artifacts, 'check', lambda _: {'status':'ERROR' if problem=='missing-artifact' else 'PASS'})
    spec = {'package':'app','artifact_type':'local-image','functions':['clip-worker'],
            'image_identity':packages.local_image_identity(ws)}
    if problem == 'wrong-package': spec['package']='other'
    if problem == 'wrong-functions': spec['functions']=['other']
    if problem == 'scope-drift':
        bp = json.loads((ws/'storage/blueprint.json').read_text()); bp['metadata']={};dump(ws/'storage/blueprint.json',bp)
    if problem == 'type-deleted':
        del plan['impl_packages']['app']['artifact_type'];dump(ws/'storage/work_packages.json',plan)
    assert not checks.gate_code_pkg(ws,spec).ok


def test_old_code_gate_call_is_preserved(tmp_path, monkeypatch):
    import gates
    workspace(tmp_path)
    run = Mock(return_value={'status':'WARN','checks':[]}); monkeypatch.setattr(gates,'run_gate',run)
    assert checks.gate_code_pkg(tmp_path,{'package':'app','functions':['clip-worker']}).ok
    run.assert_called_once_with('code',str(tmp_path),functions=['clip-worker'],package='app')


def job(ws):
    return WorkerJob('I1-app',1,'m2s-code-developer',ws,ws/'coord','system','prompt',
        ('storage/image_recipe.json','output/image_sources/app/**','output/images/**',
         'storage/image_build.json','storage/local_hybrid.json'),20,60,mode='local-image',
        extra_env={'M2S_IMAGE_PACKAGE':'app'})


def test_worker_cannot_directly_edit_generated_receipts_or_inputs(tmp_path):
    settings = worker_settings(job(tmp_path),[]); rules=settings['permission']['path_rules']
    for rel in ['output/images','storage/image_build.json','storage/local_hybrid.json']:
        assert {'pattern':str(tmp_path)+'/'+rel,'allow':False,'access':'write'} in rules
    writable=settings['permission']['writable_paths']
    assert str(tmp_path)+'/storage/image_recipe.json' in writable
    assert not any('/judge/' in p or '/cache/' in p for p in writable)
    assert job(tmp_path).env()['M2S_IMAGE_PACKAGE']=='app'


def test_prompt_explains_local_image_boundary(tmp_path):
    ws, _ = image_ws(tmp_path); d=expansion(ws);d._expand_domain(d.template.get('I1'))
    spec=TaskSpec.from_json(d.board.data['I1-app'])
    prompt=worker_prompt(spec,ws,ws/'source',1,[])
    assert 'build_image_artifacts' in prompt
    assert 'Lambda' in prompt and 'storage/image_recipe.json' in prompt
    assert 'I1-app' in prompt


@pytest.mark.parametrize('kind', ['ordinary','wrong-role','wrong-package','wrong-workspace','shared'])
def test_managed_mcp_build_denies_wrong_worker(tmp_path,monkeypatch,kind):
    import server,image_artifacts
    ws,_=image_ws(tmp_path)
    for key,value in job(ws).env().items():monkeypatch.setenv(key,value)
    if kind=='ordinary':monkeypatch.setenv('M2S_MODE','')
    if kind=='wrong-role':monkeypatch.setenv('M2S_ROLE','m2s-verifier')
    if kind=='wrong-package':monkeypatch.setenv('M2S_IMAGE_PACKAGE','other')
    if kind=='wrong-workspace':monkeypatch.setenv('M2S_COORD_DIR',str(ws/'other'))
    if kind=='shared':monkeypatch.setenv('M2S_MODE','local-image-shared')
    build=Mock(return_value={'status':'PASS'});monkeypatch.setattr(image_artifacts,'build',build)
    with pytest.raises((PermissionError,ValueError)):server.build_image_artifacts()
    build.assert_not_called()


def test_managed_image_worker_can_build(tmp_path,monkeypatch):
    import server,image_artifacts
    ws,_=image_ws(tmp_path)
    for key,value in job(ws).env().items():monkeypatch.setenv(key,value)
    sha=packages.capture_image_inputs(ws,'I1-app',packages.local_image_identity(ws),[])
    monkeypatch.setenv('M2S_IMAGE_INPUTS_SHA256',sha)
    build=Mock(return_value={'status':'PASS'});monkeypatch.setattr(image_artifacts,'build',build)
    assert json.loads(server.build_image_artifacts())['status']=='PASS'
    build.assert_called_once_with(ws)


def test_sam_handoff_stops_before_paid_worker(tmp_path):
    ws,_=image_ws(tmp_path);d=expansion(ws)
    d._spec=lambda _: d.template.get('I2a');d._escalate=Mock();d._spawn=Mock()
    d._start('I2a')
    assert d._escalate.called
    d._spawn.assert_not_called()


def test_real_board_keeps_j6_and_image_child_dependencies(tmp_path):
    d=make_dispatcher(tmp_path,{},template=load_template('v2-split'))
    image_ws(d.ws);d.setup()
    d._expand_domain(d.template.get('D1'));d._expand_domain(d.template.get('I1'))
    child=d._spec('I1-app');shared=d._spec('I1-shared')
    assert 'J6' in child.deps and 'D1-app' in child.deps
    assert 'I1-app' in shared.deps
    assert {'I1-app','I1-shared'} <= set(d.board.dependencies('I2a'))
    assert 'I1-app' not in d.board.ready()


def test_resume_cannot_start_old_zip_task_after_package_type_change(tmp_path):
    ws,_=image_ws(tmp_path);d=expansion(ws)
    d._spec=lambda _: TaskSpec(id='I1-app',role='m2s-code-developer',extra={'package':'app','functions':['clip-worker']})
    d._escalate=Mock();d._spawn=Mock()
    d._start('I1-app')
    assert d._escalate.called
    d._spawn.assert_not_called()


def test_sam_cannot_downgrade_completed_image_tasks_to_zip(tmp_path):
    ws,plan=image_ws(tmp_path);d=expansion(ws)
    d._expand_domain(d.template.get('I1'))
    del plan['impl_packages']['app']['artifact_type'];dump(ws/'storage/work_packages.json',plan)
    d._spec=lambda tid: d.template.get(tid) if tid=='I2a' else TaskSpec.from_json(d.board.data[tid])
    d._escalate=Mock();d._spawn=Mock()
    d._start('I2a')
    assert d._escalate.called
    d._spawn.assert_not_called()


@pytest.mark.parametrize('mode',['local-image','local-image-shared'])
def test_actual_permission_checker_blocks_execution_and_proof_writes(tmp_path, mode):
    settings_module=pytest.importorskip('openharness.config.settings')
    checker_module=pytest.importorskip('openharness.permissions.checker')
    worker=job(tmp_path);worker.mode=mode
    policy=worker_settings(worker,[])['permission']
    checker=checker_module.PermissionChecker(settings_module.PermissionSettings.model_validate(policy))
    for tool in ['bash','agent','exit_plan_mode','mcp__m2s-server__run_judge','mcp__m2s-server__run_validate','unknown_executor']:
        assert not checker.evaluate(tool,is_read_only=False).allowed,tool
    assert not checker.evaluate('bash',is_read_only=True,command='echo test').allowed
    for rel in ['output/images/context/Dockerfile','storage/image_build.json','storage/local_hybrid.json']:
        assert not checker.evaluate('file_write',is_read_only=False,file_path=str(tmp_path)+'/'+rel).allowed
    assert checker.evaluate('file_write',is_read_only=False,file_path=str(tmp_path)+'/storage/image_recipe.json').allowed
    allowed=checker.evaluate('mcp__m2s-server__build_image_artifacts',is_read_only=False).allowed
    assert allowed == (mode=='local-image')


@pytest.mark.parametrize('change',['dir','functions','rename','deleted','invalid-json'])
def test_resume_detects_entire_image_identity_before_expansion(tmp_path,change):
    ws,plan=image_ws(tmp_path);d=expansion(ws);d._expand_domain(d.template.get('I1'))
    before=copy.deepcopy(d.board.data)
    if change=='dir':plan['impl_packages']['app']['dir']='new-dir'
    if change=='functions':plan['impl_packages']['app']['functions']=['changed']
    if change=='rename':plan['impl_packages']['new']=plan['impl_packages'].pop('app')
    dump(ws/'storage/work_packages.json',plan)
    if change=='deleted':(ws/'storage/work_packages.json').unlink()
    if change=='invalid-json':(ws/'storage/work_packages.json').write_text('{')
    d._expand_domain(d.template.get('I1'))
    assert d._human_gate.called
    assert d.board.data==before


@pytest.mark.parametrize('role',['m2s-code-developer','m2s-sam-engineer'])
def test_discussion_room_does_not_become_a_blocked_implementation_task(tmp_path,role):
    ws,_=image_ws(tmp_path);d=expansion(ws)
    d._spec=lambda _:TaskSpec(id='ROOM-review-1',role=role,mode='room')
    d._spawn=Mock();d._escalate=Mock();d._start('ROOM-review-1')
    d._spawn.assert_called_once();d._escalate.assert_not_called()


def test_legacy_duplicate_json_reading_is_unchanged(tmp_path):
    path=tmp_path/'storage/work_packages.json';path.parent.mkdir()
    path.write_text('{"impl_packages":null,"impl_packages":{"app":{"functions":["fn"]}}}')
    assert local_package(tmp_path) is None


@pytest.mark.parametrize('source_kind',['closed-verification','outside-allowlist','changed-external','linked-source'])
def test_managed_recipe_reads_only_pinned_inputs_or_own_source(tmp_path,source_kind):
    ws,plan=image_ws(tmp_path)
    assert hasattr(packages,'capture_image_inputs')
    identity=packages.local_image_identity(ws)
    sha=packages.capture_image_inputs(ws,'I1-app',identity,[])
    recipe=json.loads((ws/'storage/image_recipe.json').read_text())
    if source_kind=='changed-external':
        src=Path(recipe['files'][0]['source']);src.write_text('changed')
    elif source_kind=='linked-source':
        src=ws/'output/image_sources/app/alias.py';src.parent.mkdir(parents=True)
        try:src.symlink_to(Path(recipe['files'][0]['source']))
        except OSError:pytest.skip('symlink privilege unavailable')
    else:
        src=ws/'verification/closed.txt' if source_kind=='closed-verification' else ws.parent/'unlisted.py'
        src.parent.mkdir(parents=True,exist_ok=True);src.write_text('fixture only')
    recipe['files']=[{'source':str(src),'destination':'/app/added.py','sha256':hashlib.sha256(src.read_bytes()).hexdigest()}]
    dump(ws/'storage/image_recipe.json',recipe)
    with pytest.raises((ValueError,PermissionError)):packages.validate_managed_image_recipe(ws,'I1-app',sha)


def test_owned_source_hash_is_computed_by_managed_builder(tmp_path):
    ws,_=image_ws(tmp_path)
    assert hasattr(packages,'capture_image_inputs')
    sha=packages.capture_image_inputs(ws,'I1-app',packages.local_image_identity(ws),[])
    src=ws/'output/image_sources/app/changed.py';src.parent.mkdir(parents=True);src.write_text('updated')
    recipe=json.loads((ws/'storage/image_recipe.json').read_text())
    recipe['files'].append({'source':str(src),'destination':'/app/changed.py','sha256':'0'*64})
    dump(ws/'storage/image_recipe.json',recipe)
    packages.validate_managed_image_recipe(ws,'I1-app',sha)
    after=json.loads((ws/'storage/image_recipe.json').read_text())
    assert after['files'][-1]['sha256']==hashlib.sha256(src.read_bytes()).hexdigest()


def test_managed_input_manifest_tampering_is_rejected(tmp_path):
    ws,_=image_ws(tmp_path)
    assert hasattr(packages,'capture_image_inputs')
    sha=packages.capture_image_inputs(ws,'I1-app',packages.local_image_identity(ws),[])
    doc=ws/'coord/image_inputs/I1-app.json';doc.write_text('{}')
    with pytest.raises((ValueError,PermissionError)):packages.validate_managed_image_recipe(ws,'I1-app',sha)


def test_image_worker_keeps_existing_coordination_tools(tmp_path):
    settings_module=pytest.importorskip('openharness.config.settings')
    checker_module=pytest.importorskip('openharness.permissions.checker')
    checker=checker_module.PermissionChecker(settings_module.PermissionSettings.model_validate(worker_settings(job(tmp_path),[])['permission']))
    for tool in ['raise_spec_issue','notice_post','notice_read','room_post','room_read']:
        assert checker.evaluate('mcp__m2s-server__'+tool,is_read_only=False).allowed,tool


def test_launcher_preserves_restricted_mode_and_bound_inputs(tmp_path,monkeypatch):
    from coord import workers
    config=tmp_path/'base.json';config.write_text(json.dumps({'mcp_servers':{'m2s-server':{'command':'python','args':['server.py']}}}))
    worker=job(tmp_path);worker.extra_env['M2S_IMAGE_INPUTS_SHA256']='a'*64
    popen=Mock();monkeypatch.setattr(workers,'_popen',popen)
    workers.OhLauncher(settings_file=config).start(worker)
    argv=popen.call_args.args[0]
    assert argv[argv.index('--permission-mode')+1]=='default'
    mcp=json.loads((worker.run_dir/'mcp.json').read_text())
    assert mcp['mcpServers']['m2s-server']['env']['M2S_IMAGE_INPUTS_SHA256']=='a'*64


def test_spawn_supplies_captured_manifest_to_worker(tmp_path):
    from types import SimpleNamespace
    ws,_=image_ws(tmp_path);d=expansion(ws);d._expand_domain(d.template.get('I1'))
    spec=TaskSpec.from_json(d.board.data['I1-app'])
    d.role_prompts=lambda _: 'role';d.board.claim=Mock();d.shadow.snapshot=Mock(return_value='snapshot')
    d._judge_frozen=lambda:False;d._facts_state=lambda:None;d._judge_version=lambda:None
    handle=SimpleNamespace(pid=123,started=1,timeout_s=1,run_dir=ws/'coord/run/I1-app-a1')
    d.launcher.start=Mock(return_value=handle)
    d._spawn(spec)
    worker=d.launcher.start.call_args.args[0]
    assert 'local-image' in worker.system_prompt and 'run_gate' in worker.system_prompt
    assert worker.env()['M2S_IMAGE_INPUTS_SHA256']==spec.extra['image_inputs_sha256']
    assert worker.env()['M2S_IMAGE_PACKAGE']=='app'


@pytest.mark.parametrize('change',['dir','functions'])
def test_shared_gate_rejects_identity_drift(tmp_path,monkeypatch,change):
    import image_artifacts
    ws,plan=image_ws(tmp_path);d=expansion(ws);d._expand_domain(d.template.get('I1'))
    spec=d.board.data['I1-shared']
    plan['impl_packages']['app'][change]='v2' if change=='dir' else ['different']
    dump(ws/'storage/work_packages.json',plan)
    monkeypatch.setattr(image_artifacts,'check',lambda _: {'status':'PASS'})
    assert not checks.gate_code_pkg(ws,spec).ok


def test_runtime_prompt_does_not_tell_image_worker_to_stop_editing(tmp_path):
    from types import SimpleNamespace
    settings_module=pytest.importorskip('openharness.config.settings')
    context=pytest.importorskip('openharness.prompts.context')
    permission=settings_module.PermissionSettings.model_validate(worker_settings(job(tmp_path),[])['permission'])
    prompt=context._build_permission_mode_section(SimpleNamespace(permission=permission))
    assert 'read-only planning and analysis' not in prompt
