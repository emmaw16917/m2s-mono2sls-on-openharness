"""Local hybrid endpoint: reuse M2S scope rules and preserve the HTTP payload."""
import hashlib
import http.client
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from python_multipart.multipart import MultipartParser, parse_options_header
from python_multipart.exceptions import MultipartParseError

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from scope_rules import read_scope_document, request_destination, validate_migration_scope

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailer", "transfer-encoding", "upgrade"}


def end_to_end(headers):
    blocked = HOP.copy()
    for name, value in headers:
        if name.lower() == "connection":
            blocked.update(x.strip().lower() for x in value.split(","))
    return [(name, value) for name, value in headers if name.lower() not in blocked]


def origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Backend must be an explicit HTTP(S) origin without credentials or a path")
    _ = parsed.port
    return parsed


def forward(backend, method, target, headers, body):
    parsed = origin(backend)
    connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=180)
    try:
        connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", parsed.netloc)
        for name, value in end_to_end(headers):
            if name.lower() not in ("host", "content-length"):
                connection.putheader(name, value)
        connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body)
        response = connection.getresponse()
        data = response.read()
        result_headers = end_to_end(response.getheaders())
        if method != "HEAD" and response.status not in (204, 304) and not any(k.lower() == "content-length" for k, _ in result_headers):
            result_headers.append(("Content-Length", str(len(data))))
        return response.status, result_headers, data
    finally:
        connection.close()


def form_complete(content_type, body):
    """Partial parser output is not enough to authorize migration."""
    try:
        media_type, options = parse_options_header(content_type)
        if media_type != b"multipart/form-data":
            return True
        boundary = options.get(b"boundary")
        if not boundary:
            return False
        finished = []
        parser = MultipartParser(boundary, {"on_end": lambda: finished.append(True)})
        parser.write(body)
        parser.finalize()
        return bool(finished)
    except (MultipartParseError, ValueError):
        return False


def create_app(scope, migrated_url, retained_url):
    validate_migration_scope(scope)
    origin(migrated_url)
    origin(retained_url)

    async def dispatch(request: Request):
        raw = await request.body()
        fields = None
        try:
            async with request.form() as form:
                values = {}
                duplicate = set()
                for key, value in form.multi_items():
                    if key in values:
                        duplicate.add(key)
                    values[key] = value
                # A duplicate selector has no unambiguous task destination.
                for key in duplicate:
                    values.pop(key, None)
                if form_complete(request.headers.get("content-type", ""), raw):
                    fields = values
        except (HTTPException, MultiPartException, ValueError, UnicodeError):
            pass  # Original service owns validation of undecodable input.
        destination = request_destination(scope, request.method, request.scope["path"], fields)
        target = request.scope["raw_path"].decode("ascii")
        if query := request.scope["query_string"]:
            target += "?" + query.decode("ascii")
        headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in request.scope["headers"]]
        backend = migrated_url if destination == "migrate" else retained_url
        try:
            status, response_headers, body = await run_in_threadpool(forward, backend, request.method, target, headers, raw)
        except (OSError, http.client.HTTPException):
            # No retry or fallback: a failed selected backend must stay visible.
            status, response_headers, body = 502, [("Content-Type", "application/json")], b'{"detail":"Selected backend unavailable"}'
        print(json.dumps({"m2s_route": destination, "method": request.method, "path": target,
                          "request_sha256": hashlib.sha256(raw).hexdigest(), "status": status,
                          "response_sha256": hashlib.sha256(body).hexdigest()}), flush=True)
        response = Response(content=body, status_code=status)
        response.raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in response_headers]
        return response

    return Starlette(routes=[Route("/{path:path}", dispatch, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])])


def configured_app():
    return create_app(read_scope_document(Path("/opt/clip/migration_scope.json")),
                      os.environ["M2S_CLIP_URL"], os.environ["M2S_RETAINED_URL"])

