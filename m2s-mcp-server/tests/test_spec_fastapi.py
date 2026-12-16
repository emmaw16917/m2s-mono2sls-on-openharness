"""FastAPI facts use the existing report contract; never import the input app."""
from pathlib import Path
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wrap_m2s
import provenance


def analyze(tmp_path, source, extra=None):
    mono = tmp_path / "service"
    mono.mkdir()
    (mono / "app.py").write_text(source, encoding="utf-8")
    for name, content in (extra or {}).items():
        (mono / name).write_text(content, encoding="utf-8")
    ws = tmp_path / "ws"
    wrap_m2s.analyze(str(mono), str(ws))
    report = json.loads((ws / "storage/analysis_report.json").read_text(encoding="utf-8"))
    return ws, report


SOURCE = '''
from fastapi import FastAPI, Depends, File, Form, HTTPException
from fastapi.responses import ORJSONResponse, PlainTextResponse
app = FastAPI()

def decode_task(task: str = Form()):
    if task == "bad":
        raise HTTPException(422, "bad task")
    return task

@app.get("/")
def root():
    return ORJSONResponse({"message": "ready"})

@app.get("/ping")
def ping():
    return PlainTextResponse("pong")

@app.post("/encode")
async def encode(parsed = Depends(decode_task), picture: bytes | None = File(default=None), caption: str | None = Form(default=None)):
    if picture is None and caption is None:
        raise HTTPException(status_code=400, detail="missing input")
    result = {"vector": []}
    return ORJSONResponse(result)
'''


def test_forms_files_and_dependency_inputs_keep_wire_names_and_citations(tmp_path):
    ws, report = analyze(tmp_path, SOURCE)
    ep = next(e for e in report["entry_points"] if e["path"] == "/encode")
    fields = {f["name"]: f for f in ep["request"]["body"]}
    assert set(fields) == {"task", "picture", "caption"}
    assert (fields["task"]["type"], fields["task"]["required"]) == ("string", True)
    assert (fields["picture"]["type"], fields["picture"]["required"]) == ("binary", False)
    assert (fields["caption"]["type"], fields["caption"]["required"]) == ("string", False)
    assert "multipart/form-data" in fields["picture"]["note"]
    assert "Form" in fields["task"]["note"]
    assert not provenance.check_provenance(str(ws))["errors"]
    assert ep["business_rules"] == []


def test_fastapi_responses_and_dependency_errors_are_not_lost(tmp_path):
    _, report = analyze(tmp_path, SOURCE)
    by_path = {e["path"]: e for e in report["entry_points"]}
    assert by_path["/"]["responses"][0]["body"]["fields"] == ["message"]
    assert by_path["/ping"]["responses"][0]["body"]["expression"] == "'pong'"
    assert {r["status"] for r in by_path["/encode"]["responses"]} == {200, 400, 422}
    # Dependency return values are not HTTP success responses.
    assert sum(r["kind"] == "success" for r in by_path["/encode"]["responses"]) == 1


def test_root_route_has_real_source_reference(tmp_path):
    ws, _ = analyze(tmp_path, SOURCE)
    assert provenance.check_provenance(str(ws))["errors"] == []


def test_annotated_aliases_and_local_dependency_imports(tmp_path):
    source = '''
from typing import Annotated, Optional
import fastapi as api
from fastapi import Form as F, File as Upload, Depends as D
from helper import read_token
app = api.FastAPI()
@app.post("/upload", dependencies=[D(read_token)])
def upload(blob: Annotated[bytes, Upload()], name: Annotated[Optional[str], F(alias="display-name")] = None, required: Annotated[str | None, F()] = ...):
    return {"ok": True}
'''
    ws, report = analyze(tmp_path, source, {"helper.py": '''
from fastapi import Header
def read_token(token: str = Header(alias="X-Token")):
    return token
'''})
    ep = report["entry_points"][0]
    fields = {f["name"]: f for f in ep["request"]["body"]}
    assert fields["blob"]["required"] is True
    assert fields["display-name"]["required"] is False
    assert fields["required"]["required"] is True
    assert ep["request"]["headers"][0]["name"] == "X-Token"
    assert ep["auth"]["classification"] != "none"
    assert provenance.check_provenance(str(ws))["errors"] == []


def test_paths_queries_and_explicit_response_status(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, Query, Header
from fastapi.responses import JSONResponse
app = FastAPI()
@app.get("/items/{item_id}", status_code=201)
def read(item_id: int, count: int = Query(5), x_trace: str = Header("none")):
    if count < 0:
        return JSONResponse({"error": "count"}, status_code=409)
    return {"id": item_id}
''')
    ep = report["entry_points"][0]
    assert [(f["name"], f["type"], f["required"]) for f in ep["request"]["path_params"]] == [("item_id", "integer", True)]
    assert [(f["name"], f["type"], f["required"]) for f in ep["request"]["query"]] == [("count", "integer", False)]
    assert ep["request"]["headers"][0]["name"] == "x-trace"
    assert {r["status"] for r in ep["responses"]} == {201, 409}


def test_similarly_named_non_fastapi_helpers_do_not_create_upload_facts(tmp_path):
    _, report = analyze(tmp_path, '''
from flask import Flask
app = Flask(__name__)
def File(): return 0
@app.get("/plain")
def plain(value = File()):
    return {"ok": True}
''')
    assert report["entry_points"][0]["request"]["body"] == []


def test_cyclic_dependencies_are_bounded_and_do_not_import_code(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, Depends, Form
app = FastAPI()
def a(x: str = Form(), y = Depends(b)): return x
def b(y = Depends(a)): return y
@app.post("/cycle")
def route(value = Depends(a)): return {"ok": True}
raise RuntimeError("analyzer must not import this application")
''')
    assert [f["name"] for f in report["entry_points"][0]["request"]["body"]] == ["x"]


def test_unknown_response_status_remains_unknown(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI
from fastapi.responses import JSONResponse
app = FastAPI()
@app.get("/status")
def read():
    return JSONResponse({"result": True}, status_code=choose_status())
''')
    response = report["entry_points"][0]["responses"][0]
    assert (response["status"], response["kind"]) == ("unknown", "unknown")


def test_later_module_import_shadows_fastapi_marker(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, Form
from utils import Form
app = FastAPI()
@app.post("/plain")
def read(p: str = Form()): return {"ok": True}
''', {"utils.py": 'def Form(): return "default"'})
    request = report["entry_points"][0]["request"]
    assert request["body"] == []
    assert [(f["name"], f["required"]) for f in request["query"]] == [("p", False)]


def test_unrelated_local_import_cannot_replace_signature_dependency(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, Depends
from helpers import read
app = FastAPI()
def unrelated():
    from other import read
    return read()
@app.post("/work")
def work(value=Depends(read)): return {"ok": True}
''', {"helpers.py": 'from fastapi import Header\ndef read(token: str=Header()): return token',
      "other.py": 'from fastapi import Form\ndef read(secret: str=Form()): return secret'})
    request = report["entry_points"][0]["request"]
    assert [f["name"] for f in request["headers"]] == ["token"]
    assert request["body"] == []


def test_valid_circular_module_imports_do_not_recurse_while_resolving_dependency(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, Depends
from helpers import A, read
app = FastAPI()
@app.get("/work")
def work(value=Depends(read)): return 1
''', {"helpers.py": 'A=1\nfrom other import B\nfrom fastapi import Header\ndef read(token: str=Header()): return A+B',
      "other.py": 'B=2\nfrom helpers import A'})
    assert [f["name"] for f in report["entry_points"][0]["request"]["headers"]] == ["token"]


@pytest.mark.parametrize("constructor, status", [("RedirectResponse('/login')", 307), ("FileResponse('/tmp/photo.jpg')", 200)])
def test_response_paths_and_urls_are_not_body_content(tmp_path, constructor, status):
    _, report = analyze(tmp_path, f'''
from fastapi import FastAPI
from fastapi.responses import RedirectResponse, FileResponse
app = FastAPI()
@app.get("/result")
def result(): return {constructor}
''')
    response = report["entry_points"][0]["responses"][0]
    assert response["status"] == status
    assert response["body"]["expression"] is None


def test_caught_http_exception_is_not_an_endpoint_error_response(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, HTTPException
app = FastAPI()
@app.get("/result")
def result():
    try:
        raise HTTPException(404)
    except HTTPException:
        return {"ok": True}
''')
    assert {r["status"] for r in report["entry_points"][0]["responses"]} == {200}


def test_reraised_http_exception_remains_an_endpoint_error_response(tmp_path):
    _, report = analyze(tmp_path, '''
from fastapi import FastAPI, HTTPException
app = FastAPI()
@app.get("/result")
def result():
    try:
        raise HTTPException(404)
    except HTTPException:
        raise
''')
    assert {r["status"] for r in report["entry_points"][0]["responses"]} == {404}
