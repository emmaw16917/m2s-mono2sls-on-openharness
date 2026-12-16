"""Freeze and accept a declared local hybrid contract, independently of V2.

A passing local baseline is required before freeze. The local runner then calls
begin_run(ws, _locked=True) while holding local.workspace_lock, uses the returned
run_dir (already created), and stores binding in its verdict's hybrid_contract.
Only fresh evidence from that run can be accepted. No cloud/business/coverage or
fault-completeness claim is made, and verdict_judge.json is never written.
"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import time
import uuid

import image_artifacts as artifacts
import local_hybrid_judge as local

MANIFEST = 'judge/hybrid_contract_manifest.json'
VERDICT = 'verification/verdict_hybrid_contract.json'
RUN = 'verification/hybrid_contract_run.json'
BINDING = 'hybrid-contract-binding.json'
FACTS = 'storage/analysis_report.json'
SCOPE = 'declared_hybrid_local_contract'
FRAMEWORK_FILES = ('hybrid_contract.py', 'local_hybrid_judge.py', 'image_artifacts.py',
                   'coord/packages.py', 'judge.py', 'gates.py')
_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError,
           AttributeError, OverflowError, RecursionError)


def _result(status, **values):
    return {'status': status, 'scope': SCOPE, 'pipeline_gate_released': False,
            'cloud_ready': False, **values}


def _safe(ws):
    for name in (MANIFEST, VERDICT, RUN, FACTS, local.CONFIG, local.CASES,
                 local.SCOPE, local.VERDICT, artifacts.RECIPE, artifacts.RECEIPT,
                 'verification/local-hybrid', 'verification/local-hybrid.lock'):
        artifacts.owned(ws, ws / name)


def _call(ws, action, locked=False):
    ws = Path(ws).absolute()
    try:
        _safe(ws)
        with nullcontext() if locked else local.workspace_lock(ws):
            return action(ws)
    except _ERRORS as exc:
        return _result('ERROR', error=str(exc))


def _identity(ws):
    """Immutable validation inputs, independent of the implementation under test."""
    from coord.packages import load_migration_scope
    _safe(ws)
    scope = load_migration_scope(ws)
    local.require(scope is not None, 'explicit migration scope is required')
    facts = local.read(ws / FACTS)
    local.require(isinstance(facts, dict) and isinstance(facts.get('entry_points'), list)
                  and all(any(isinstance(ep, dict) and ep.get('method') == route['method'] and ep.get('path') == route['path'] for ep in facts['entry_points']) for route in scope['routes']),
                  'analysis facts must contain all declared migration routes')
    root = Path(__file__).resolve().parent
    return {'files': {name: artifacts.digest(ws / name) for name in (local.CASES, local.SCOPE, FACTS)},
            'framework': {name: artifacts.digest(root / name) for name in FRAMEWORK_FILES}}


def _candidate(ws):
    """A candidate may change between runs; within a bound run it cannot drift."""
    local.read_inputs(ws)
    recipe = artifacts.read_recipe(ws)
    return {'local_inputs': local.fingerprint(ws),
            'artifacts': {name: artifacts.digest(ws / name) for name in (artifacts.RECIPE, artifacts.RECEIPT)},
            'sources': {item['source']: artifacts.digest(item['source']) for item in recipe['files']}}


def _evidence(ws, doc):
    relative = doc['run_dir']
    local.require(isinstance(relative, str), 'invalid evidence path')
    out = ws / relative
    artifacts.owned(ws, out)
    local.require(out.resolve().is_relative_to((ws / 'verification/local-hybrid').resolve())
                  and out.resolve() != (ws / 'verification/local-hybrid').resolve(), 'invalid local evidence directory')
    hashes = doc['evidence']
    local.require(isinstance(hashes, dict) and hashes, 'missing raw evidence hashes')
    for name, value in hashes.items():
        path = out / name
        artifacts.owned(ws, path)
        local.require(path.resolve().is_relative_to(out.resolve()) and artifacts.digest(path) == value, 'raw evidence changed: ' + name)
    return out


def _manifest(ws):
    doc = local.read(ws / MANIFEST)
    local.require(isinstance(doc, dict) and doc.get('schema') == 1 and doc.get('scope') == SCOPE
                  and type(doc.get('version')) is int and doc['version'] > 0
                  and type(doc.get('frozen_at_ns')) is int, 'invalid frozen hybrid manifest')
    return doc


def _frozen(ws):
    manifest = _manifest(ws)
    local.require(_identity(ws) == manifest['identity'], 'frozen hybrid inputs/framework changed; explicit refreeze required')
    _evidence(ws, manifest['baseline'])
    return manifest


def check_frozen(ws, *, _locked=False):
    def action(ws):
        doc = _frozen(ws)
        return _result('PASS', version=doc['version'], freeze_sha256=artifacts.digest(ws / MANIFEST))
    return _call(ws, action, _locked)


def freeze(ws, refreeze=False):
    def action(ws):
        before = _identity(ws)
        previous = _manifest(ws) if (ws / MANIFEST).exists() else None
        if previous and previous['identity'] == before:
            _frozen(ws)
            return _result('PASS', version=previous['version'], unchanged=True, freeze_sha256=artifacts.digest(ws / MANIFEST))
        local.require(previous is None or refreeze is True, 'contract is frozen; explicit refreeze=True required')
        candidate = _candidate(ws)
        if previous is not None:
            local.write(ws / VERDICT, _result('ERROR', error='explicit refreeze baseline in progress'))
            local.write(ws / RUN, {'state': 'INVALIDATED'})
            result = local._run_locked(ws, _baseline_only=True)
            local.require(result['status'] == 'PASS', 'new baseline failed: ' + str(result.get('error', result)))
        result = local._check_evidence_locked(ws)
        local.require(result['status'] == 'PASS', 'baseline verification failed: ' + str(result.get('error', result)))
        baseline = local.read(ws / local.VERDICT)
        _evidence(ws, baseline)
        local.require(_identity(ws) == before and _candidate(ws) == candidate, 'inputs changed during freeze')
        manifest = {'schema': 1, 'scope': SCOPE, 'version': previous['version'] + 1 if previous else 1,
                    'frozen_at_ns': time.time_ns(), 'identity': before, 'cases': len(local.read(ws / local.CASES)),
                    'baseline': baseline, 'baseline_candidate': candidate, 'baseline_verdict_sha256': artifacts.digest(ws / local.VERDICT)}
        local.write(ws / VERDICT, _result('ERROR', error='contract frozen; a new bound run is required'))
        local.write(ws / RUN, {'state': 'INVALIDATED'})
        local.write(ws / MANIFEST, manifest)
        return _result('PASS', version=manifest['version'], freeze_sha256=artifacts.digest(ws / MANIFEST))
    return _call(ws, action)


def begin_run(ws, *, _locked=False):
    """Allocate a fresh evidence directory under the shared local-run lock."""
    def action(ws):
        local.write(ws / VERDICT, _result('ERROR', error='new local run started; previous acceptance invalidated'))
        local.write(ws / RUN, {'state': 'INVALIDATED'})
        frozen = _frozen(ws)
        token = uuid.uuid4().hex
        binding = {'freeze_version': frozen['version'], 'freeze_sha256': artifacts.digest(ws / MANIFEST),
                   'run_token': token, 'started_ns': time.time_ns(),
                   'run_dir': 'verification/local-hybrid/' + token, 'candidate': _candidate(ws)}
        local.require(binding['started_ns'] > frozen['frozen_at_ns'], 'run must begin after freeze')
        out = ws / binding['run_dir']
        artifacts.owned(ws, out / BINDING)
        out.mkdir(parents=True, exist_ok=False)
        local.write(out / BINDING, binding)
        local.write(ws / RUN, {'state': 'RUNNING', 'binding': binding})
        return _result('PASS', binding=binding, run_dir=binding['run_dir'])
    return _call(ws, action, _locked)


def _verify_run(ws):
    frozen = _frozen(ws)
    freeze_sha = artifacts.digest(ws / MANIFEST)
    state = local.read(ws / RUN)
    local.require(state.get('state') in ('RUNNING', 'ACCEPTED'), 'no pending bound run')
    binding = state['binding']
    local.require(binding['freeze_version'] == frozen['version'] and binding['freeze_sha256'] == freeze_sha
                  and type(binding['started_ns']) is int and binding['started_ns'] > frozen['frozen_at_ns'], 'run does not belong to current freeze')
    local.require(isinstance(binding['run_token'], str) and len(binding['run_token']) == 32
                  and all(ch in '0123456789abcdef' for ch in binding['run_token'])
                  and binding['run_dir'] == 'verification/local-hybrid/' + binding['run_token'], 'invalid run identity')
    local.require(_candidate(ws) == binding['candidate'], 'candidate changed after begin_run; start a new bound run')
    doc = local.read(ws / local.VERDICT)
    local.require(doc.get('hybrid_contract') == binding and doc.get('run_dir') == binding['run_dir'], 'unbound or replayed local evidence')
    out = _evidence(ws, doc)
    artifacts.owned(ws, out / BINDING)
    local.require(local.read(out / BINDING) == binding, 'pre-run binding changed')
    for name in doc['evidence']:
        local.require((out / name).stat().st_mtime_ns >= binding['started_ns'], 'evidence predates bound run: ' + name)
    before_doc = artifacts.digest(ws / local.VERDICT)
    result = local._check_evidence_locked(ws)
    local.require(result['status'] == 'PASS', 'local evidence failed: ' + str(result.get('error', result)))
    cases = local.read(ws / local.CASES)
    original = local.read(ws / frozen['baseline']['run_dir'] / 'responses/raw.json')
    fresh = local.read(out / 'responses/raw.json')
    expected_ids = [case['id'] for case in cases]
    local.require([r['id'] for r in original] == [r['id'] for r in fresh] == expected_ids,
                  'frozen original response set differs')
    for case, current, baseline in zip(cases, fresh, original):
        for response in (current, current['original']):
            local.compare_response(case, response, baseline['original'])
    local.require(artifacts.digest(ws / MANIFEST) == freeze_sha and _identity(ws) == frozen['identity']
                  and _candidate(ws) == binding['candidate']
                  and artifacts.digest(ws / local.VERDICT) == before_doc
                  and local.read(ws / RUN) == state and local.read(out / BINDING) == binding,
                  'frozen identity or evidence changed during acceptance')
    _evidence(ws, doc)
    return _result('PASS', version=frozen['version'], freeze_sha256=freeze_sha,
                   binding=binding, candidate=binding['candidate'], local_verdict_sha256=before_doc, cases_run=result['cases_run'],
                   migrated=result['migrated'], retained=result['retained'], max_abs_diff=result['max_abs_diff'])


def accept(ws, *, expected_run_token=None):
    def action(ws):
        if expected_run_token is not None:
            state = local.read(ws / RUN)
            local.require(state.get('binding', {}).get('run_token') == expected_run_token,
                          'a different local run replaced the requested evidence')
        local.write(ws / VERDICT, _result('ERROR', error='acceptance in progress; previous result invalidated'))
        try:
            result = _verify_run(ws)
            local.write(ws / RUN, {'state': 'ACCEPTED', 'binding': result['binding']})
        except _ERRORS as exc:
            result = _result('ERROR', error=str(exc))
        local.write(ws / VERDICT, result)
        return result
    return _call(ws, action)


def check(ws):
    """Recompute current acceptance; a saved green summary is never sufficient."""
    def action(ws):
        saved = local.read(ws / VERDICT)
        local.require(saved.get('status') == 'PASS', 'no accepted frozen hybrid verdict')
        current = _verify_run(ws)
        local.require(current == saved, 'saved hybrid verdict differs from current evidence')
        return current
    return _call(ws, action)
