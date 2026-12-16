"""Immich v3.4.2 local ML front end. The workers keep their original entry points."""
import hashlib
import http.client
import json
import os
from pathlib import Path

from clip_runtime import validate_tasks


def choose(face, clip_scope, model, method, path, fields):
    """Apply the existing disjoint policies to a complete request, without splitting it."""
    if face.request_destination(face.SCOPE, method, path, fields) == 'migrate':
        return 'face'
    if face.policy.request_destination(clip_scope, method, path, fields) == 'migrate':
        try:
            validate_tasks(fields['entries'], model)
        except (ValueError, RecursionError):
            return 'retain'
        return 'clip'
    return 'retain'


def retained():
    """Start the official app with both verified model bundles in the same tmpfs."""
    from clip_runtime import copy_models, official_app
    pins = json.loads(Path('/joint/face-pins.json').read_text(encoding='utf-8'))
    cache = Path(os.environ['MACHINE_LEARNING_CACHE_FOLDER'])
    copy_models('/joint/face-model', cache/'facial-recognition'/pins['model'], pins['files'])
    return official_app()


def gateway():
    # The face image packages face_policy as scope_rules and the M2S policy as m2s_scope.
    import scope_rules as face
    from hybrid_app import forward, form_complete
    from starlette.applications import Starlette
    from starlette.concurrency import run_in_threadpool
    from starlette.exceptions import HTTPException
    from starlette.formparsers import MultiPartException
    from starlette.responses import Response
    from starlette.routing import Route
    from python_multipart.exceptions import MultipartParseError

    scope = face.read_scope_document(Path('/joint/clip-scope.json'))
    model = face.read_scope_document(Path('/joint/clip-pins.json'))['model']
    face.validate_migration_scope(scope)
    backends = {name: f'http://{name}:3003' for name in ('clip', 'face', 'retain')}

    async def dispatch(request):
        raw = await request.body()
        fields = None
        try:
            if form_complete(request.headers.get('content-type', ''), raw):
                async with request.form() as form:
                    if len(form.getlist('entries')) == 1:
                        fields = {'entries': form['entries']}
        except (HTTPException, MultiPartException, MultipartParseError, ValueError, UnicodeError):
            pass  # The original service is responsible for malformed forms.
        route = choose(face, scope, model, request.method, request.scope['path'], fields)
        path = request.scope['raw_path'].decode('ascii')
        if query := request.scope['query_string']:
            path += '?' + query.decode('ascii')
        headers = [(k.decode('latin1'), v.decode('latin1')) for k, v in request.scope['headers']]
        try:
            status, hdrs, body = await run_in_threadpool(
                forward, backends[route], request.method, path, headers, raw)
        except (OSError, http.client.HTTPException):
            status, hdrs, body = 502, [('content-type', 'application/json')], b'{"detail":"Selected backend unavailable"}'
        print(json.dumps({'m2s_route': route, 'method': request.method, 'path': path,
                          'request_sha256': hashlib.sha256(raw).hexdigest(), 'status': status,
                          'response_sha256': hashlib.sha256(body).hexdigest()}), flush=True)
        response = Response(content=body, status_code=status)
        response.raw_headers = [(k.lower().encode('latin1'), v.encode('latin1')) for k, v in hdrs]
        return response

    methods = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']
    return Starlette(routes=[Route('/{path:path}', dispatch, methods=methods)])
