"""Offline Lambda artifact contracts; Docker execution is the mocked boundary."""
import hashlib
import importlib
import re
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import image_artifacts as artifacts
import local_hybrid_judge as local
from test_image_artifacts import fixture, put


def api():
    assert importlib.util.find_spec('lambda_image'), 'Lambda artifact compiler is not implemented'
    return importlib.import_module('lambda_image')


def adapter(tmp_path):
    path = tmp_path / 'lambda-adapter'
    # Shape-only ELF fixture: never executed or claimed to be an official binary.
    header = bytearray(64)
    header[:7] = b'\x7fELF\x02\x01\x01'
    struct.pack_into('<HH', header, 16, 3, 62)
    path.write_bytes(header + b'test fixture, not executable')
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def prepared(tmp_path, monkeypatch):
    ws, recipe, source = fixture(tmp_path)
    binary, pinned = adapter(tmp_path)
    # Unit-only trust injection for synthetic bytes; real execution uses fixed official digests.
    monkeypatch.setattr(api(), "ADAPTER_SHA256", pinned)
    result = api().prepare_recipe(ws, binary, pinned)
    put(ws / artifacts.RECIPE, result)
    return ws, result, source, binary


def test_prepare_pins_executable_adapter_without_rewriting_user_inputs(tmp_path, monkeypatch):
    ws, original, _ = fixture(tmp_path)
    binary, pinned = adapter(tmp_path)
    # Unit-only trust injection for synthetic bytes; real execution uses fixed official digests.
    monkeypatch.setattr(api(), "ADAPTER_SHA256", pinned)
    before = {name: (ws / name).read_bytes() for name in (artifacts.RECIPE, local.SCOPE, local.CASES)}
    recipe = api().prepare_recipe(ws, binary, pinned)
    assert {name: (ws / name).read_bytes() for name in before} == before
    mapping = next(x for x in recipe['files'] if x['destination'] == '/opt/extensions/lambda-adapter')
    assert mapping == {'source': str(binary.absolute()), 'destination': '/opt/extensions/lambda-adapter',
                       'sha256': pinned, 'mode': '0755'}
    assert recipe['runtime']['command'] == original['runtime']['command']
    assert recipe['local_hybrid'] == original['local_hybrid']
    assert recipe['runtime']['env']['AWS_LWA_PORT'] == '3003'
    assert recipe['runtime']['env']['AWS_LWA_READINESS_CHECK_PATH'] == '/ping'
    assert recipe['runtime']['env']['AWS_LWA_READINESS_CHECK_MIN_UNHEALTHY_STATUS'] == '300'
    config = local.read(ws / 'storage/lambda_config.json')
    assert config['adapter']['version'] == '0.9.1'
    assert config['adapter']['sha256'] == pinned


@pytest.mark.parametrize('problem', ['hash', 'not-elf', 'arm64', 'missing', 'relative', 'port', 'existing-adapter', 'scope-collision', 'env'])
def test_prepare_rejects_invalid_adapter_or_ambiguous_runtime_before_write(tmp_path, monkeypatch, problem):
    ws, recipe, _ = fixture(tmp_path)
    binary, pinned = adapter(tmp_path)
    # Unit-only trust injection for synthetic bytes; real execution uses fixed official digests.
    monkeypatch.setattr(api(), "ADAPTER_SHA256", pinned)
    if problem == 'hash': pinned = '0' * 64
    elif problem == 'not-elf': binary.write_bytes(b'not ELF'); pinned = artifacts.digest(binary)
    elif problem == 'arm64':
        data = bytearray(binary.read_bytes()); struct.pack_into('<H', data, 18, 183)
        binary.write_bytes(data); pinned = artifacts.digest(binary)
    elif problem == 'missing': binary.unlink()
    elif problem == 'relative': binary = Path('lambda-adapter')
    elif problem == 'port': recipe['local_hybrid']['ports']['migrate'] = 8080
    elif problem == 'existing-adapter': recipe['files'][0]['destination'] = '/opt/extensions/lambda-adapter'
    elif problem == 'scope-collision':
        recipe['scope_destination'] = '/opt/extensions/lambda-adapter'
        recipe['local_hybrid']['image_scope_path'] = '/opt/extensions/lambda-adapter'
    else: recipe['runtime']['env']['AWS_LWA_PORT'] = '9001'
    put(ws / artifacts.RECIPE, recipe)
    with pytest.raises((ValueError, OSError)):
        api().prepare_recipe(ws, binary, pinned)
    assert not (ws / 'storage/lambda_config.json').exists()


def test_prepare_refuses_to_replace_existing_lambda_configuration(tmp_path, monkeypatch):
    ws, *_ = prepared(tmp_path, monkeypatch)
    before = (ws / 'storage/lambda_config.json').read_bytes()
    binary = tmp_path / 'lambda-adapter'
    with pytest.raises(ValueError):
        api().prepare_recipe(ws, binary, artifacts.digest(binary))
    assert (ws / 'storage/lambda_config.json').read_bytes() == before


def built(tmp_path, monkeypatch, change_recipe=None):
    ws, recipe, source, binary = prepared(tmp_path, monkeypatch)
    if change_recipe:
        change_recipe(recipe)
        put(ws / artifacts.RECIPE, recipe)
    def fake_build(workspace, out, current_recipe):
        put(out / 'image.json', {'Id': 'sha256:' + 'c' * 64, 'Architecture': 'amd64', 'Os': 'linux',
                                'Config': {'Cmd': current_recipe['runtime']['command'],
                                           'Env': [k + '=' + v for k, v in current_recipe['runtime']['env'].items()],
                                           'Entrypoint': None}})
        return 'sha256:' + 'c' * 64
    monkeypatch.setattr(artifacts, 'build_local', fake_build)
    result = artifacts.build(ws)
    assert result['status'] == 'PASS', result
    return ws, binary


def test_template_requires_built_image_and_does_not_claim_cloud_validation(tmp_path, monkeypatch):
    ws, *_ = prepared(tmp_path, monkeypatch)
    result = api().write_template(ws)
    assert result['status'] == 'ERROR'
    assert result['cloud_ready'] is False
    assert not (ws / 'output/lambda/template.yaml').exists()
    assert api().check(ws)['status'] == 'ERROR'


def test_sam_uses_authenticated_image_function_and_preserves_build_context(tmp_path, monkeypatch):
    ws, _ = built(tmp_path, monkeypatch)
    before = {name: (ws / name).read_bytes() for name in (artifacts.RECIPE, local.SCOPE, local.CASES)}
    build = local.read(ws / artifacts.RECEIPT)
    context = ws / build['run_dir'] / 'context'
    inventory = artifacts.inventory(context)
    result = api().write_template(ws)
    assert result['status'] == 'PASS', result
    assert result['aws_validated'] is False and result['cloud_ready'] is False
    assert result['ecr_binding_verified'] is False and result['pipeline_gate_released'] is False
    assert {name: (ws / name).read_bytes() for name in before} == before
    assert artifacts.inventory(context) == inventory
    template = local.read(ws / 'output/lambda/template.yaml')
    assert template['Transform'] == 'AWS::Serverless-2016-10-31'
    assert set(template['Resources']) == {'ClipFunction'}
    props = template['Resources']['ClipFunction']['Properties']
    assert props['PackageType'] == 'Image' and props['Architectures'] == ['x86_64']
    assert props['ImageUri'] == {'Ref': 'ImageUri'}
    assert props['FunctionUrlConfig'] == {'AuthType': 'AWS_IAM', 'InvokeMode': 'BUFFERED'}
    assert props['MemorySize'] == 6144 and props['EphemeralStorage'] == {'Size': 2048}
    assert props['ReservedConcurrentExecutions'] == 1 and props['Timeout'] == 120
    assert 'Events' not in props and 'Handler' not in props and 'Runtime' not in props
    assert template['Metadata']['M2S']['local_image_id'] == 'sha256:' + 'c' * 64
    assert template['Metadata']['M2S']['build_context'] == build['run_dir'] + '/context'
    assert 'Default' not in template['Parameters']['ImageUri']
    assert api().check(ws)['status'] == 'PASS'


@pytest.mark.parametrize('uri,allowed', [
    ('123456789012.dkr.ecr.us-east-1.amazonaws.com/clip@sha256:' + 'a' * 64, True),
    ('123456789012.dkr.ecr.cn-north-1.amazonaws.com.cn/clip@sha256:' + 'a' * 64, True),
    ('123456789012.dkr.ecr.us-east-1.amazonaws.com/clip:latest', False),
    ('public.ecr.aws/example/clip@sha256:' + 'a' * 64, False),
    ('123456789012.dkr.ecr.us-east-1.amazonaws.com/clip@sha256:abc', False),
    ('example.org/clip@sha256:' + 'a' * 64, False),
])
def test_ecr_parameter_accepts_only_immutable_private_registry_images(tmp_path, monkeypatch, uri, allowed):
    ws, _ = built(tmp_path, monkeypatch)
    assert api().write_template(ws)['status'] == 'PASS'
    template = local.read(ws / 'output/lambda/template.yaml')
    assert bool(re.fullmatch(template['Parameters']['ImageUri']['AllowedPattern'], uri)) is allowed


@pytest.mark.parametrize('change', ['anonymous', 'extra-resource', 'context', 'adapter', 'config',
                                   'receipt', 'recipe', 'image-id', 'template-missing'])
def test_check_rejects_changed_template_or_bound_inputs(tmp_path, monkeypatch, change):
    ws, binary = built(tmp_path, monkeypatch)
    assert api().write_template(ws)['status'] == 'PASS'
    template_path = ws / 'output/lambda/template.yaml'
    if change in ('anonymous', 'extra-resource'):
        data = local.read(template_path)
        if change == 'anonymous': data['Resources']['ClipFunction']['Properties']['FunctionUrlConfig']['AuthType'] = 'NONE'
        else: data['Resources']['Other'] = {'Type': 'AWS::Serverless::Api', 'Properties': {}}
        put(template_path, data)
        # Rewriting the file hash alone cannot bypass deterministic recomputation.
        receipt = local.read(ws / 'storage/lambda_build.json')
        receipt['template_sha256'] = artifacts.digest(template_path)
        put(ws / 'storage/lambda_build.json', receipt)
    elif change == 'context':
        build = local.read(ws / artifacts.RECEIPT)
        (ws / build['run_dir'] / 'context/Dockerfile').write_text('FROM other')
    elif change == 'adapter': binary.write_bytes(b'changed')
    elif change == 'config':
        data = local.read(ws / 'storage/lambda_config.json'); data['profile']['reserved_concurrency'] = 100
        put(ws / 'storage/lambda_config.json', data)
    elif change == 'receipt': put(ws / 'storage/lambda_build.json', {'status': 'PASS'})
    elif change == 'recipe': (ws / artifacts.RECIPE).write_text('{}')
    elif change == 'image-id':
        build = local.read(ws / artifacts.RECEIPT); build['image_id'] = 'sha256:' + 'e' * 64
        put(ws / artifacts.RECEIPT, build)
    else: template_path.unlink()
    result = api().check(ws)
    assert result['status'] == 'ERROR'
    assert result['cloud_ready'] is False and result['aws_validated'] is False


def test_failed_regeneration_invalidates_previous_receipt(tmp_path, monkeypatch):
    ws, binary = built(tmp_path, monkeypatch)
    assert api().write_template(ws)['status'] == 'PASS'
    binary.write_bytes(b'changed')
    assert api().write_template(ws)['status'] == 'ERROR'
    assert local.read(ws / 'storage/lambda_build.json')['status'] == 'ERROR'
    assert api().check(ws)['status'] == 'ERROR'


def test_linked_lambda_output_is_rejected_before_any_write(tmp_path, monkeypatch):
    ws, *_ = prepared(tmp_path, monkeypatch)
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda p: p == ws / 'output/lambda' or original(p))
    assert api().write_template(ws)['status'] == 'ERROR'
    assert not (ws / 'storage/lambda_build.json').exists()


def test_template_rejects_migrate_command_that_differs_from_image_default(tmp_path, monkeypatch):
    def change(recipe): recipe['local_hybrid']['commands']['migrate'] = ['python', 'different_target.py']
    ws, _ = built(tmp_path, monkeypatch, change)
    assert api().write_template(ws)['status'] == 'ERROR'
    assert not (ws / 'output/lambda/template.yaml').exists()


def test_declared_executable_mode_is_not_enough_without_compiled_instruction(tmp_path, monkeypatch):
    ws, _ = built(tmp_path, monkeypatch)
    receipt = local.read(ws / artifacts.RECEIPT)
    out = ws / receipt['run_dir']
    path = out / 'context/Dockerfile'
    path.write_text('\n'.join(line for line in path.read_text().splitlines() if not line.startswith('COPY --chmod=')))
    manifest = local.read(out / 'context.json')
    manifest['files'] = artifacts.inventory(out / 'context')
    put(out / 'context.json', manifest)
    receipt['artifacts']['context.json'] = artifacts.digest(out / 'context.json')
    put(ws / artifacts.RECEIPT, receipt)
    assert artifacts.check(ws)['status'] == 'PASS'
    result = api().write_template(ws)
    assert result['status'] == 'ERROR'
    assert 'executable adapter' in result['error']


def test_template_rejects_boolean_resource_values(tmp_path, monkeypatch):
    ws, _ = built(tmp_path, monkeypatch)
    config = local.read(ws / 'storage/lambda_config.json')
    config['profile']['reserved_concurrency'] = True
    put(ws / 'storage/lambda_config.json', config)
    assert api().write_template(ws)['status'] == 'ERROR'


def test_self_hashed_elf_cannot_claim_official_adapter_version(tmp_path):
    ws,*_=fixture(tmp_path);binary,digest=adapter(tmp_path)
    with pytest.raises(ValueError,match='official'):
        api().prepare_recipe(ws,binary,digest)
