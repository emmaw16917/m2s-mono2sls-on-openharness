"""An explicit request-task boundary must never become a whole-route claim."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gates
import judge
import wrap_m2s
from coord import packages
from coord.prompts import worker_prompt
from coord.template import TaskSpec


SCOPE = {
    "version": 1, "default_action": "retain", "retained_service": "original-ml",
    "routes": [{"id": "clip", "method": "POST", "path": "/predict", "selector": {
        "body_field": "entries", "encoding": "json",
        "allowed_tasks": [["clip", "visual"], ["clip", "textual"]],
    }}],
}
SLOT = {"modelName": "ViT-B-32__openai"}


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def report():
    return {"migration_scope": deepcopy(SCOPE), "entry_points": [
        {"method": method, "path": path,
         "handler_location": {"file": "ml/main.py", "start_line": 1, "end_line": 10},
         "request": {"body": [{"name": "entries"}] if method == "POST" else []}}
        for method, path in [("POST", "/predict"), ("GET", "/"), ("GET", "/ping")]
    ]}


def blueprint():
    return {
        "metadata": {"migration_scope": deepcopy(SCOPE)},
        "lambda_functions": [{"name": "clip-worker", "runtime": "python3.12", "auth": "none",
                              "trigger_type": "api", "entry_points": ["POST /predict"],
                              "migration_scope_ids": ["clip"]}],
        "dynamodb_tables": [], "s3_buckets": [], "sqs_queues": [], "eventbridge_rules": [],
        "lambda_invoke_permissions": [], "cognito": {"enabled": False}, "dropped_functions": [],
        "api_gateway": {"api_type": "http", "clients": "same_region", "api_type_reason": "none"},
    }


def workspace(tmp_path):
    dump(tmp_path / "storage/migration_scope.json", SCOPE)
    dump(tmp_path / "storage/analysis_report.json", report())
    dump(tmp_path / "storage/blueprint.json", blueprint())
    dump(tmp_path / "storage/work_packages.json", {
        "migration_scope": deepcopy(SCOPE),
        "packages": [{"id": "app", "endpoints": [
            {"method": "POST", "path": "/predict"}, {"method": "GET", "path": "/"},
            {"method": "GET", "path": "/ping"}], "migration_routes": deepcopy(SCOPE["routes"])}],
        "impl_packages": {"app": {"functions": ["clip-worker"], "dir": "app"}},
    })
    (tmp_path / "storage/DECISIONS.md").write_text("clip-worker: only selected tasks move; preserve the original service.", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("entries,want", [
    ({"clip": {"visual": SLOT}}, "migrate"),
    ({"clip": {"textual": SLOT}}, "migrate"),
    ({"clip": {"visual": SLOT, "textual": SLOT}}, "migrate"),
    ({"clip": {"visual": SLOT, "textual": None}}, "migrate"),
    ({"facial-recognition": {"detection": SLOT}}, "retain"),
    ({"ocr": {"detection": SLOT}}, "retain"),
    ({"clip": {"visual": SLOT}, "ocr": {"detection": SLOT}}, "retain"),
    ({"clip": {"textual": SLOT}, "facial-recognition": {}}, "retain"),
    ({"clip": {"unknown": SLOT}}, "retain"),
    ({"clip": {"visual": SLOT}, "unknown": None}, "retain"),
    ({"clip": {"visual": None}}, "retain"),
    ({"clip": {"visual": {}}}, "retain"),
    ({"clip": {"visual": "bad"}}, "retain"),
    ({"clip": {}}, "retain"), ({"clip": None}, "retain"),
    ({}, "retain"), ([], "retain"), (None, "retain"),
])
def test_request_task_selection_preserves_unselected_requests(entries, want):
    body = {"entries": json.dumps(entries), "text": "a cat", "image": b"image"}
    original = deepcopy(body)
    assert packages.request_destination(SCOPE, "POST", "/predict", body) == want
    assert body == original


@pytest.mark.parametrize("body", [{}, {"entries": "bad"}, {"entries": {}},
    {"entries": '{"clip":{"visual":{"modelName":"x"}},"clip":{}}'},
    {"entries": '{"clip":{"visual":{"modelName":"x","modelName":"y"}}}'},
])
def test_ambiguous_payload_stays_at_original_service(body):
    assert packages.request_destination(SCOPE, "POST", "/predict", body) == "retain"


def test_scope_is_not_application_specific_and_checks_method_path():
    scope = deepcopy(SCOPE)
    scope["routes"] = [{"id": "resize", "method": "PUT", "path": "/jobs", "selector": {
        "body_field": "tasks", "encoding": "json", "allowed_tasks": [["resize"]]}}]
    body = {"tasks": '{"resize":{"width":128}}'}
    assert packages.request_destination(scope, "PUT", "/jobs", body) == "migrate"
    assert packages.request_destination(scope, "POST", "/jobs", body) == "retain"
    assert packages.request_destination(scope, "PUT", "/other", body) == "retain"


@pytest.mark.parametrize("change", ["action", "service", "empty", "duplicate", "field", "unknown_route", "prefix", "typo"])
def test_invalid_scope_cannot_silently_turn_into_full_migration(change):
    raw = report()
    scope = raw["migration_scope"]
    if change == "action": scope["default_action"] = "drop"
    if change == "service": scope["retained_service"] = ""
    if change == "empty": scope["routes"] = []
    if change == "duplicate": scope["routes"].append(deepcopy(scope["routes"][0]))
    if change == "field": scope["routes"][0]["selector"]["body_field"] = "missing"
    if change == "unknown_route": scope["routes"][0]["path"] = "/missing"
    if change == "prefix": scope["routes"][0]["selector"]["allowed_tasks"].append(["clip"])
    if change == "typo": scope["routes"][0]["selector"]["allow_unknown"] = True
    with pytest.raises(ValueError):
        packages.plan(raw)


def test_packages_keep_full_facts_but_carry_partial_migration_contract():
    raw = report()
    result = packages.plan(raw)
    assert result["migration_scope"] == SCOPE
    identities = {(ep["method"], ep["path"]) for pkg in result["packages"] for ep in pkg["endpoints"]}
    assert identities == {("POST", "/predict"), ("GET", "/"), ("GET", "/ping")}
    assert sum(len(pkg["migration_routes"]) for pkg in result["packages"]) == 1
    assert next(r for p in result["packages"] for r in p["migration_routes"]) == SCOPE["routes"][0]
    assert raw == report()


def test_analysis_reads_scope_without_removing_source_endpoints(tmp_path):
    mono = tmp_path / "mono"
    mono.mkdir()
    (mono / "main.py").write_text('''from fastapi import FastAPI, Form
app = FastAPI()
@app.post("/predict")
def predict(entries: str = Form()):
    return {"result": entries}
@app.get("/ping")
def ping():
    return "pong"
''', encoding="utf-8")
    ws = tmp_path / "ws"
    dump(ws / "storage/migration_scope.json", SCOPE)
    wrap_m2s.analyze(str(mono), str(ws))
    raw = json.loads((ws / "storage/analysis_report.json").read_text(encoding="utf-8"))
    assert raw["migration_scope"] == SCOPE
    assert len(raw["entry_points"]) == 2
    assert packages.write(ws)["migration_scope"] == SCOPE
    # Reanalysis must reapply the user boundary, not silently lose it.
    wrap_m2s.analyze(str(mono), str(ws))
    assert json.loads((ws / "storage/analysis_report.json").read_text(encoding="utf-8"))["migration_scope"] == SCOPE
    dump(ws / "storage/migration_scope.json", {"version": 999})
    before = (ws / "storage/analysis_report.json").read_bytes()
    with pytest.raises(ValueError):
        wrap_m2s.analyze(str(mono), str(ws))
    assert (ws / "storage/analysis_report.json").read_bytes() == before


def test_stale_report_cannot_produce_a_scope_free_package_plan(tmp_path):
    ws = workspace(tmp_path)
    raw = report()
    raw.pop("migration_scope")
    dump(ws / "storage/analysis_report.json", raw)
    before = (ws / "storage/work_packages.json").read_bytes()
    with pytest.raises(ValueError):
        packages.write(ws)
    assert (ws / "storage/work_packages.json").read_bytes() == before


def test_scoped_blueprint_retains_other_routes_without_dropping_them(tmp_path):
    assert gates.check_b0(workspace(tmp_path)) == []


@pytest.mark.parametrize("damage", ["metadata", "selector", "ids", "unknown_id", "duplicate_id", "extra_function", "extra_route", "dropped", "report_scope", "missing_manifest", "bad_manifest"])
def test_blueprint_cannot_expand_or_erase_the_boundary(tmp_path, damage):
    ws = workspace(tmp_path)
    bp = blueprint()
    fn = bp["lambda_functions"][0]
    if damage == "metadata": bp["metadata"].pop("migration_scope")
    if damage == "selector": bp["metadata"]["migration_scope"]["routes"][0]["selector"]["allowed_tasks"].append(["ocr", "detection"])
    if damage == "ids": fn.pop("migration_scope_ids")
    if damage == "unknown_id": fn["migration_scope_ids"] = ["ocr"]
    if damage == "duplicate_id": fn["migration_scope_ids"] = ["clip", "clip"]
    if damage == "extra_function": bp["lambda_functions"].append({"name": "ocr", "trigger_type": "sqs", "runtime": "python3.12"})
    if damage == "extra_route": fn["entry_points"].append("GET /ping")
    if damage == "dropped": bp["dropped_functions"] = [{"type": "endpoint", "item": "GET /ping", "reason": "out of scope"}]
    if damage == "report_scope":
        raw = report(); raw.pop("migration_scope")
        dump(ws / "storage/analysis_report.json", raw)
    if damage == "missing_manifest": (ws / "storage/migration_scope.json").unlink()
    if damage == "bad_manifest": (ws / "storage/migration_scope.json").write_text("broken")
    dump(ws / "storage/blueprint.json", bp)
    assert any(f["check_id"] == "MS1" and f["severity"] == "ERROR" for f in gates.check_b0(ws))


@pytest.mark.parametrize("phase", ["blueprint", "code", "template", "final"])
def test_all_gates_block_scope_drift(tmp_path, phase):
    ws = workspace(tmp_path)
    bp = blueprint(); bp["metadata"].pop("migration_scope")
    dump(ws / "storage/blueprint.json", bp)
    result = gates.run_gate(phase, str(ws))
    assert result["status"] == "FAIL"
    assert any(f["check_id"] == "MS1" for f in result["checks"])


def test_unconfigured_workspace_still_requires_all_endpoints(tmp_path):
    ws = workspace(tmp_path)
    (ws / "storage/migration_scope.json").unlink()
    (ws / "storage/work_packages.json").unlink()
    raw = report(); raw.pop("migration_scope")
    bp = blueprint(); bp["metadata"].clear(); bp["lambda_functions"][0].pop("migration_scope_ids")
    dump(ws / "storage/analysis_report.json", raw)
    dump(ws / "storage/blueprint.json", bp)
    problems = gates.check_b0(ws)
    assert sum("not covered" in f["description"] for f in problems) == 2
    assert "migration_scope" not in packages.plan(raw)
    assert all("migration_routes" not in p for p in packages.plan(raw)["packages"])


def test_worker_receives_scope_without_changing_task_write_permissions(tmp_path):
    ws = workspace(tmp_path)
    task = TaskSpec(id="I1-clip", role="m2s-code-developer", scope=("output/lambdas/clip/**",))
    prompt = worker_prompt(task, ws, tmp_path / "mono", 1, [])
    values = [json.loads(block) for block in re.findall(r"```json\s*(.*?)\s*```", prompt, re.S)]
    assert SCOPE in values
    assert task.scope == ("output/lambdas/clip/**",)


@pytest.mark.parametrize("endpoint", ["POST /predict", "GET /ping"])
def test_adapter_cannot_mark_selected_or_retained_endpoints_as_dropped(tmp_path, endpoint):
    ws = workspace(tmp_path)
    dump(ws / "storage/adapter_map.json", {"tables": [], "dropped_endpoints": [{"endpoint": endpoint, "reason": "retained"}]})
    assert any(f["check_id"] == "MS1" for f in gates.check_migration_scope(ws))


def test_deleting_manifest_cannot_erase_scope_on_reanalysis(tmp_path):
    mono = tmp_path / "mono"
    mono.mkdir()
    (mono / "main.py").write_text('from fastapi import FastAPI, Form\napp = FastAPI()\n@app.post("/predict")\ndef predict(entries: str = Form()):\n    return entries\n', encoding="utf-8")
    ws = tmp_path / "ws"
    dump(ws / "storage/migration_scope.json", SCOPE)
    wrap_m2s.analyze(str(mono), str(ws))
    before = (ws / "storage/analysis_report.json").read_bytes()
    (ws / "storage/migration_scope.json").unlink()
    with pytest.raises(ValueError):
        wrap_m2s.analyze(str(mono), str(ws))
    assert (ws / "storage/analysis_report.json").read_bytes() == before


@pytest.mark.parametrize("remaining", ["analysis_report.json", "work_packages.json", "blueprint.json"])
def test_missing_manifest_is_detected_from_each_persisted_marker(tmp_path, remaining):
    ws = workspace(tmp_path)
    (ws / "storage/migration_scope.json").unlink()
    for name in ("analysis_report.json", "work_packages.json", "blueprint.json"):
        if name != remaining:
            (ws / "storage" / name).unlink()
    with pytest.raises(ValueError):
        packages.load_migration_scope(ws)


@pytest.mark.parametrize("damage", ["missing", "scope", "routes", "extra_task", "duplicate_package", "missing_endpoint", "impl_missing", "impl_empty", "impl_retained", "impl_unknown", "impl_duplicate"])
def test_work_packages_cannot_lose_boundary_or_create_empty_implementation_tasks(tmp_path, damage):
    ws = workspace(tmp_path)
    path = ws / "storage/work_packages.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    if damage == "missing": path.unlink()
    if damage == "scope": plan.pop("migration_scope")
    if damage == "routes": plan["packages"][0]["migration_routes"] = []
    if damage == "extra_task": plan["packages"][0]["migration_routes"][0]["selector"]["allowed_tasks"].append(["ocr", "detection"])
    if damage == "duplicate_package": plan["packages"].append(deepcopy(plan["packages"][0]))
    if damage == "missing_endpoint": plan["packages"][0]["endpoints"].pop()
    if damage == "impl_missing": plan.pop("impl_packages")
    if damage == "impl_empty": plan["impl_packages"] = {}
    if damage == "impl_retained": plan["impl_packages"]["ops"] = {"functions": []}
    if damage == "impl_unknown": plan["impl_packages"]["app"]["functions"] = ["ocr-worker"]
    if damage == "impl_duplicate": plan["impl_packages"]["other"] = ["clip-worker"]
    if damage != "missing": dump(path, plan)
    assert any(f["check_id"] == "MS1" for f in gates.check_migration_scope(ws))


@pytest.mark.parametrize("filename", ["analysis_report.json", "work_packages.json", "blueprint.json"])
@pytest.mark.parametrize("version", [True, 1.0])
def test_scope_copies_preserve_json_types(tmp_path, filename, version):
    ws = workspace(tmp_path)
    path = ws / "storage" / filename
    data = json.loads(path.read_text(encoding="utf-8"))
    scope = data["metadata"]["migration_scope"] if filename == "blueprint.json" else data["migration_scope"]
    scope["version"] = version
    dump(path, data)
    assert any(f["check_id"] == "MS1" for f in gates.check_migration_scope(ws))


@pytest.mark.parametrize("filename", ["analysis_report.json", "work_packages.json", "blueprint.json"])
def test_duplicate_json_keys_in_scope_copies_are_rejected(tmp_path, filename):
    ws = workspace(tmp_path)
    path = ws / "storage" / filename
    path.write_text(path.read_text(encoding="utf-8").replace('"version": 1', '"version": 9, "version": 1', 1), encoding="utf-8")
    assert any(f["check_id"] == "MS1" for f in gates.check_migration_scope(ws))


@pytest.mark.parametrize("filename,data", [
    ("analysis_report.json", {"migration_scope": SCOPE, "entry_points": [None]}),
    ("analysis_report.json", {"migration_scope": SCOPE, "entry_points": 3}),
    ("analysis_report.json", {"migration_scope": SCOPE, "entry_points": [{"method": "POST", "path": "/predict", "request": []}]}),
    ("blueprint.json", {"metadata": {"migration_scope": SCOPE}, "lambda_functions": 3}),
    ("work_packages.json", {"migration_scope": SCOPE, "packages": [None]}),
])
def test_bad_scoped_artifact_shapes_fail_the_gate_without_crashing(tmp_path, filename, data):
    ws = workspace(tmp_path)
    dump(ws / "storage" / filename, data)
    for phase in ("blueprint", "code", "template", "final"):
        result = gates.run_gate(phase, str(ws))
        assert result["status"] == "FAIL"
        assert any(f["check_id"] == "MS1" for f in result["checks"])


@pytest.mark.parametrize("path", ["/items/:id", "/items/{id}", "/items/<int:id>", "/items/<path:id>", "/items/*", "/items?x=1"])
def test_opt_in_scope_rejects_unsupported_dynamic_paths(path):
    scope = deepcopy(SCOPE); scope["routes"][0]["path"] = path
    with pytest.raises(ValueError):
        packages.validate_migration_scope(scope)


@pytest.mark.parametrize("slot", [{"unexpected": 1}, {"modelName": None}, {"modelName": "x", "options": []}])
def test_recognized_task_keeps_business_validation_at_its_handler(slot):
    # Destination only: later handler verification must preserve the original 422.
    assert packages.request_destination(SCOPE, "POST", "/predict", {"entries": json.dumps({"clip": {"visual": slot}})}) == "migrate"


@pytest.mark.parametrize("self_test,functions", [(False, None), (False, ["clip-worker"]), (True, ["clip-worker"])])
def test_url_only_judge_is_blocked_before_executing_scoped_targets(tmp_path, monkeypatch, self_test, functions):
    ws = workspace(tmp_path)
    def no_execution(*args, **kwargs):
        pytest.fail("partial migration must be blocked before a target job or ref export")
    monkeypatch.setattr(judge, "_judge_job", no_execution)
    monkeypatch.setattr(judge.verify, "export_ref", no_execution)
    result = judge.run_judge_self_test(ws, functions) if self_test else judge.run_judge(ws, ref="HEAD", mode="aws", functions=functions)
    assert result["status"] == "ERROR"
    assert result.get("code") == "PARTIAL_MIGRATION_UNSUPPORTED"
    assert not (ws / "verification/verdict_judge.json").exists()


def test_structural_scope_pass_does_not_allow_final_acceptance(tmp_path):
    ws = workspace(tmp_path)
    assert gates.check_migration_scope(ws) == []
    result = gates.run_gate("final", str(ws))
    assert result["status"] == "FAIL"
    assert any(f["check_id"] == "MS2" for f in result["checks"])


def test_lower_level_judge_job_cannot_bypass_partial_migration_block(tmp_path):
    # No judge assets/backend are present: refusal must precede those checks.
    with pytest.raises(judge.JudgeError, match="PARTIAL_MIGRATION_UNSUPPORTED"):
        judge._judge_job(workspace(tmp_path), None, "aws")
