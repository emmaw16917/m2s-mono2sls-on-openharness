"""Offline regressions for validator inputs and Node built-in imports."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gates
from coord.prompts import worker_prompt
from coord.template import load_template
from coord.workers import WorkerJob, role_prompt, worker_settings


@pytest.mark.parametrize("folder", ["layers/shared/nodejs", "lambdas/example"])
@pytest.mark.parametrize("module", ["node:querystring", "node:fs/promises", "node:module", "node:test", "node:test/reporters", "querystring"])
def test_c12_builtin_imports_need_no_package(tmp_path, folder, module):
    dest = tmp_path / "output" / folder
    dest.mkdir(parents=True)
    (dest / "handler.js").write_text(f"require('{module}');", encoding="utf-8")
    assert gates.check_c12(tmp_path, {"Globals": {"Function": {"Runtime": "nodejs22.x"}}}) == []


@pytest.mark.parametrize("module", ["node:made_up", "node:fs/made_up", "test", "aws-sdk", "uuid"])
def test_c12_invalid_or_missing_imports_still_fail(tmp_path, module):
    dest = tmp_path / "output/lambdas/example"
    dest.mkdir(parents=True)
    (dest / "handler.js").write_text(f"require('{module}');", encoding="utf-8")
    findings = gates.check_c12(tmp_path, {"Globals": {"Function": {"Runtime": "nodejs22.x"}}})
    assert any(f["severity"] == "ERROR" and module in f["description"] for f in findings)


@pytest.mark.parametrize("pipeline,task", [("v1", "S4"), ("v2-split", "I3")])
def test_validator_gets_current_full_gate_and_report_only_contract(tmp_path, monkeypatch, pipeline, task):
    spec = load_template(pipeline).get(task)
    report = {"phase": "template", "status": "WARN", "mechanical_failures": [{"check_id": "C12", "description": "missing uuid"}], "suspects": {"C5": {"example": "DynamoDB"}}}
    calls = []
    def gate(phase, workspace):
        calls.append((phase, workspace))
        return report
    monkeypatch.setattr(gates, "run_gate", gate)
    prompt = worker_prompt(spec, tmp_path, tmp_path / "mono", 1, [])
    assert calls == [("template", str(tmp_path))]
    assert json.loads(prompt.split("```json\n", 1)[1].split("```", 1)[0]) == report
    assert "report_blocked" in prompt and "只写报告" in prompt
    assert "suspected_module" in prompt and "不要尝试修改代码或模板" in prompt
    assert f"storage/stage_reports/{task}.json" in prompt
    assert spec.scope == ("output/consistency_report.json", f"storage/stage_reports/{task}.json")


def test_other_roles_do_not_compute_validator_gate(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("gate input should only be computed for validator")
    monkeypatch.setattr(gates, "run_gate", unexpected)
    worker_prompt(load_template("v2-split").get("I2c"), tmp_path, tmp_path / "mono", 1, [])


def test_prefix_cannot_turn_an_npm_package_into_a_builtin(tmp_path):
    dest = tmp_path / "output/lambdas/example"
    dest.mkdir(parents=True)
    (dest / "handler.js").write_text("require('node:uuid'); require('@aws-sdk/client-s3');", encoding="utf-8")
    (dest / "package.json").write_text(json.dumps({"dependencies": {"node:uuid": "*", "@aws-sdk/client-s3": "*"}}), encoding="utf-8")
    findings = gates.check_c12(tmp_path, {"Globals": {"Function": {"Runtime": "nodejs22.x"}}})
    assert len(findings) == 1 and "node:uuid" in findings[0]["description"]


def test_validator_actual_system_prompt_limits_direct_fixes(tmp_path):
    spec = load_template("v2-split").get("I3")
    role = role_prompt(spec.role, agents_dir=Path(__file__).resolve().parents[1] / "agents")
    job = WorkerJob(spec.id, 1, spec.role, tmp_path, tmp_path / "coord", role,
                    "validate", spec.scope, 10, 60.0)
    settings = worker_settings(job, [])
    assert "不要修改代码或模板" in settings["system_prompt"]
    assert "report_blocked" in settings["system_prompt"]
    paths = settings["permission"]["writable_paths"]
    assert not any("output/lambdas" in p or p.endswith("output/**") for p in paths)
