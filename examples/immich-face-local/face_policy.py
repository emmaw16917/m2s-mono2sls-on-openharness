"""Immich v3.4.2 paired face request policy and offline app factories.

In the container hybrid_app imports this file as scope_rules. The unchanged
M2S selector is packaged separately as m2s_scope.
"""
import json
import os
from pathlib import Path

if __name__ == 'scope_rules':
    import m2s_scope as policy
else:
    from coord import packages as policy

read_scope_document = policy.read_scope_document
validate_migration_scope = policy.validate_migration_scope
ROOT = Path(__file__).resolve().parent
PINS = read_scope_document(ROOT / 'pins.json')
SCOPE = read_scope_document(ROOT / 'migration_scope.json')


def request_destination(scope, method, path, body):
    """The standard allowlist bounds tasks. Only a complete pinned pair can move."""
    if policy.request_destination(scope, method, path, body) != 'migrate':
        return 'retain'
    entries = json.loads(body['entries'])  # strict JSON and duplicate checks above
    slots = entries.get('facial-recognition')
    if (set(entries) != {'facial-recognition'} or not isinstance(slots, dict)
            or set(slots) != {'detection', 'recognition'}):
        return 'retain'
    models = (PINS['model'], PINS['repository'])
    if any(not isinstance(slot, dict) or slot.get('modelName') not in models for slot in slots.values()):
        return 'retain'
    return 'migrate'


def original():
    from clip_runtime import copy_models
    cache = Path(os.environ['MACHINE_LEARNING_CACHE_FOLDER'])
    copy_models('/opt/face-model', cache / 'facial-recognition' / PINS['model'], PINS['files'])
    from immich_ml.main import app
    return app


def target():
    from fastapi import Form, HTTPException
    app = original()
    from immich_ml.main import get_entries

    def paired_entries(entries: str = Form()):
        parsed = get_entries(entries)
        if request_destination(SCOPE, 'POST', '/predict', {'entries': entries}) != 'migrate':
            raise HTTPException(422, 'Only the packaged face detection and recognition pair is supported')
        return parsed

    app.dependency_overrides[get_entries] = paired_entries
    return app


def gateway():
    from hybrid_app import create_app
    return create_app(SCOPE, os.environ['M2S_FACE_URL'], os.environ['M2S_RETAINED_URL'])
