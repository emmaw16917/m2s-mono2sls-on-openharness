"""Compile opt-in Lambda image artifacts without AWS, Docker, or model calls.

The caller supplies an independently acquired AWS Lambda Web Adapter v0.9.1
binary and its SHA256. The digest is fixed to the verified official x86_64 release; ELF checks also validate its platform.
PASS means local artifact consistency only; ECR binding and AWS remain untested.

Workflow: prepare_recipe writes storage/lambda_config.json and returns the new
recipe. Explicitly save that returned recipe to image_artifacts.RECIPE, rebuild
with image_artifacts.build, then call write_template. The generated template
references an already-built image; it never instructs SAM to rebuild/pull one.
Its ImageUri parameter requires a private ECR URI with a manifest digest. The
operator must verify that manifest refers to the recorded local image config
ID; local image IDs and registry manifest digests are not interchangeable.

The Function URL uses AWS_IAM, requiring SigV4 signed requests. Callers need
lambda:InvokeFunctionUrl and lambda:InvokeFunction on the deployed function.
For URL-only access, constrain InvokeFunction with lambda:InvokedViaFunctionUrl.
Cross-account callers also need a function resource policy. This compiler does
not grant caller permissions or create anonymous/public invoke permissions.
See https://docs.aws.amazon.com/lambda/latest/dg/urls-auth.html .

The profile is 6144 MB memory, 2048 MB /tmp, concurrency 1 and timeout 120 s.
It has not been tuned or verified on AWS. Model cache startup, payload limits,
account quotas, IAM and end-to-end retained-service routing require separate
verification. The template represents only the selected migrated HTTP target.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import struct

import image_artifacts as artifacts
import local_hybrid_judge as local

CONFIG = 'storage/lambda_config.json'
RECEIPT = 'storage/lambda_build.json'
TEMPLATE = 'output/lambda/template.yaml'
ADAPTER_SHA256 = 'f4c9748d551878ddd4e612457bb23b869e0a47a53d14e66ed6cab1fd1f797699'
ADAPTER_DESTINATION = '/opt/extensions/lambda-adapter'
ADAPTER_DOC = 'https://raw.githubusercontent.com/aws/aws-lambda-web-adapter/v0.9.1/README.md'
PROFILE = {'memory_size': 6144, 'ephemeral_storage': 2048,
           'reserved_concurrency': 1, 'timeout': 120}
ENV = {'AWS_LWA_PORT': '3003', 'AWS_LWA_READINESS_CHECK_PORT': '3003',
       'AWS_LWA_READINESS_CHECK_PATH': '/ping', 'AWS_LWA_READINESS_CHECK_PROTOCOL': 'http',
       'AWS_LWA_READINESS_CHECK_MIN_UNHEALTHY_STATUS': '300',
       'AWS_LWA_ASYNC_INIT': 'true', 'AWS_LWA_INVOKE_MODE': 'buffered'}
ECR_PATTERN = (r'^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/'
               r'[a-z0-9]+(?:[._/-][a-z0-9]+)*@sha256:[a-f0-9]{64}$')
UNVERIFIED = {'scope': 'lambda_image_artifact', 'cloud_ready': False,
              'aws_validated': False, 'ecr_binding_verified': False, 'pipeline_gate_released': False}
ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError,
          AttributeError, OverflowError, RecursionError)


def _safe(ws):
    artifacts.safe_workspace(ws)
    for name in (CONFIG, RECEIPT, TEMPLATE):
        artifacts.owned(ws, Path(ws) / name)


def _adapter(path, pinned):
    local.require(pinned == ADAPTER_SHA256, 'unsupported official Web Adapter v0.9.1 SHA256')
    path = Path(path)
    local.require(path.is_absolute(), 'adapter source must be an absolute path')
    local.require(path.is_file() and not any(artifacts.linked(p) for p in (path, *path.parents)),
                  'adapter source missing or linked')
    local.require(isinstance(pinned, str) and re.fullmatch(r'[a-f0-9]{64}', pinned)
                  and artifacts.digest(path) == pinned, 'adapter SHA256 differs')
    with path.open('rb') as stream:
        header = stream.read(64)
    local.require(len(header) == 64 and header[:7] == b'\x7fELF\x02\x01\x01'
                  and struct.unpack_from('<H', header, 16)[0] in (2, 3)
                  and struct.unpack_from('<H', header, 18)[0] == 62,
                  'adapter must be a Linux x86_64 ELF executable')
    return {'version': '0.9.1', 'source': str(path.absolute()), 'sha256': pinned,
            'destination': ADAPTER_DESTINATION, 'mode': '0755', 'documentation': ADAPTER_DOC}


def prepare_recipe(ws, adapter_path, sha256):
    """Write a NEW Lambda config and return a recipe; caller saves/builds it.

    Never rewrites the existing image recipe, scope, cases or build receipt.
    This opt-in step requires image_artifacts support for file mode='0755'.
    """
    ws = Path(ws).absolute()
    _safe(ws)
    with local.workspace_lock(ws):
        local.require(not (ws / CONFIG).exists(), 'Lambda configuration already exists')
        recipe = copy.deepcopy(artifacts.read_recipe(ws))
        adapter = _adapter(adapter_path, sha256)
        local.require(recipe['local_hybrid']['ports']['migrate'] == 3003,
                      'Lambda profile requires HTTP port 3003')
        local.require(not any(k.startswith('AWS_LWA_') or k in ('AWS_LAMBDA_EXEC_WRAPPER', 'AWS_LAMBDA_RUNTIME_API')
                              for k in recipe['runtime']['env']), 'ambiguous Lambda environment override')
        target = ADAPTER_DESTINATION.casefold()
        destinations = [item['destination'] for item in recipe['files']]
        destinations += [recipe['scope_destination'], recipe['policy_destination']]
        for destination in destinations:
            dest = destination.casefold()
            local.require(not (dest == target or dest.startswith(target + '/') or target.startswith(dest + '/')),
                          'adapter destination overlaps existing file')
        recipe['files'].append({k: adapter[k] for k in ('source', 'destination', 'sha256', 'mode')})
        recipe['runtime']['env'].update(ENV)
        local.write(ws / CONFIG, {'version': 1, 'adapter': adapter, 'profile': dict(PROFILE)})
        return recipe


def _bindings(ws):
    """Validate the fixed profile and bind it to a retained, built context."""
    config = local.read(ws / CONFIG)
    local.require(isinstance(config, dict) and set(config) == {'version', 'adapter', 'profile'}
                  and type(config['version']) is int and config['version'] == 1,
                  'invalid Lambda configuration')
    adapter = _adapter(config['adapter']['source'], config['adapter']['sha256'])
    local.require(config['adapter'] == adapter, 'adapter metadata differs from the supported profile')
    local.require(config['profile'] == PROFILE and all(type(v) is int for v in config['profile'].values()),
                  'Lambda resource profile differs')
    result = artifacts.check(ws)
    local.require(result['status'] == 'PASS', 'local image artifacts are not valid: ' + result.get('error', ''))
    recipe = local.read(ws / artifacts.RECIPE)
    local.require(recipe['platform'] == 'linux/amd64' and recipe['local_hybrid']['ports']['migrate'] == 3003,
                  'Lambda profile requires the linux/amd64 HTTP target on port 3003')
    local.require(recipe['local_hybrid']['commands']['migrate'] in ([], recipe['runtime']['command']),
                  'local migrate command differs from the Lambda image default')
    mapping = {k: adapter[k] for k in ('source', 'destination', 'sha256', 'mode')}
    local.require([item for item in recipe['files'] if item['destination'] == ADAPTER_DESTINATION] == [mapping],
                  'image recipe does not contain the pinned executable adapter')
    env = recipe['runtime']['env']
    actual = {k: v for k, v in env.items() if k.startswith('AWS_LWA_')
              or k in ('AWS_LAMBDA_EXEC_WRAPPER', 'AWS_LAMBDA_RUNTIME_API')}
    local.require(actual == ENV, 'Lambda adapter environment differs')
    out = ws / result['run_dir']
    for name in ('context/Dockerfile', 'context.json', 'image.json'):
        artifacts.owned(ws, out / name)
    dockerfile = (out / 'context/Dockerfile').read_text(encoding='utf-8').splitlines()
    instruction = 'COPY --chmod=0755 ' + json.dumps(['payload' + ADAPTER_DESTINATION, ADAPTER_DESTINATION])
    local.require(dockerfile.count(instruction) == 1, 'built context does not install an executable adapter')
    image = local.read(out / 'image.json')
    local.require(image['Architecture'] == 'amd64' and image['Os'] == 'linux', 'built image platform differs')
    local.require(image['Config']['Cmd'] == recipe['runtime']['command']
                  and all(k + '=' + v in image['Config']['Env'] for k, v in ENV.items()),
                  'built image runtime differs from Lambda recipe')
    return {'local_image_id': result['image_id'], 'build_context': result['run_dir'] + '/context',
            'build_context_manifest_sha256': artifacts.digest(out / 'context.json'),
            'image_recipe_sha256': artifacts.digest(ws / artifacts.RECIPE),
            'image_receipt_sha256': artifacts.digest(ws / artifacts.RECEIPT),
            'lambda_config_sha256': artifacts.digest(ws / CONFIG),
            'adapter_version': adapter['version'], 'adapter_sha256': adapter['sha256'],
            'scope_sha256': artifacts.digest(ws / local.SCOPE), 'cases_sha256': artifacts.digest(ws / local.CASES),
            'compiler_sha256': artifacts.digest(__file__)}


def _template(bindings):
    return {
        'AWSTemplateFormatVersion': '2010-09-09', 'Transform': 'AWS::Serverless-2016-10-31',
        'Description': 'CLIP Lambda image artifact; AWS deployment and ECR image binding are unverified.',
        'Metadata': {'M2S': {**bindings, **UNVERIFIED}},
        'Parameters': {'ImageUri': {
            'Type': 'String', 'AllowedPattern': ECR_PATTERN,
            'ConstraintDescription': 'Use a private ECR image URI pinned by sha256 manifest digest.',
            'Description': 'Already-built image in the deployment region; verify its config ID matches Metadata.M2S.local_image_id.'}},
        'Resources': {'ClipFunction': {'Type': 'AWS::Serverless::Function', 'Properties': {
            'PackageType': 'Image', 'ImageUri': {'Ref': 'ImageUri'}, 'Architectures': ['x86_64'],
            'MemorySize': PROFILE['memory_size'], 'EphemeralStorage': {'Size': PROFILE['ephemeral_storage']},
            'ReservedConcurrentExecutions': PROFILE['reserved_concurrency'], 'Timeout': PROFILE['timeout'],
            'Environment': {'Variables': dict(ENV)}, 'Policies': ['AWSLambdaBasicExecutionRole'],
            'FunctionUrlConfig': {'AuthType': 'AWS_IAM', 'InvokeMode': 'BUFFERED'}}}},
        'Outputs': {
            'FunctionArn': {'Value': {'Fn::GetAtt': ['ClipFunction', 'Arn']}},
            'FunctionUrl': {'Description': 'IAM authenticated; callers need both Lambda invoke permissions and SigV4.',
                            'Value': {'Fn::GetAtt': ['ClipFunctionUrl', 'FunctionUrl']}}}}


def _receipt(ws, bindings):
    return {'status': 'PASS', **UNVERIFIED, 'inputs': bindings, 'template': TEMPLATE,
            'template_sha256': artifacts.digest(ws / TEMPLATE)}


def _check_locked(ws):
    bindings = _bindings(ws)
    local.require(local.read(ws / TEMPLATE) == _template(bindings), 'SAM template differs from fixed authenticated profile')
    expected = _receipt(ws, bindings)
    local.require(local.read(ws / RECEIPT) == expected, 'Lambda receipt is missing, stale or inconsistent')
    return expected


def write_template(ws):
    """Generate a SAM Image template from checked local artifacts; never deploy."""
    ws = Path(ws).absolute()
    error = {'status': 'ERROR', **UNVERIFIED}
    try:
        _safe(ws)
        with local.workspace_lock(ws):
            local.write(ws / RECEIPT, {**error, 'error': 'template generation started; previous receipt invalidated'})
            try:
                bindings = _bindings(ws)
                local.write(ws / TEMPLATE, _template(bindings))
                local.write(ws / RECEIPT, _receipt(ws, bindings))
                return _check_locked(ws)
            except ERRORS as exc:
                error['error'] = str(exc)
                local.write(ws / RECEIPT, error)
                return error
    except ERRORS as exc:
        return {**error, 'error': str(exc)}


def check(ws):
    """Recompute local consistency; PASS does not release deployment gates."""
    ws = Path(ws).absolute()
    try:
        _safe(ws)
        with local.workspace_lock(ws):
            return _check_locked(ws)
    except ERRORS as exc:
        return {'status': 'ERROR', **UNVERIFIED, 'error': str(exc)}
