"""Unit tests for the per-package judge case check (v3 M4/W4.2: J1 split)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import judge  # noqa: E402
import pytest
from coord.checks import judge_cases_pkg


def _case(ws: Path, package: str, name: str, case_id: str, endpoint: str) -> Path:
    path = ws / "judge" / "cases" / package / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": case_id, "endpoint": endpoint, "fact_refs": [f"{endpoint}#responses[0]"]}),
                    encoding="utf-8")
    return path


@pytest.mark.parametrize("endpoints", [
    ["GET /api/books", "GET /api/books/:id"],
    ["GET /todos", "POST /todos"],
    ["GET /flights", "POST /bookings"],
])
def test_cases_package_needs_one_case_per_endpoint(tmp_path: Path, endpoints):
    ws = tmp_path / "ws"
    _case(ws, "alpha", "a", "case-a", endpoints[0])
    result = judge.check_cases_package(ws, "alpha", endpoints)
    assert result["status"] == "FAIL" and any(endpoints[1] in e for e in result["errors"])
    _case(ws, "alpha", "b", "case-b", endpoints[1])
    result = judge.check_cases_package(ws, "alpha", endpoints)
    assert result["status"] == "PASS" and result["cases"] == 2


def test_cases_package_rejects_a_foreign_endpoint_in_its_dir(tmp_path: Path):
    ws = tmp_path / "ws"
    _case(ws, "alpha", "a", "case-a", "GET /x")
    _case(ws, "alpha", "nested/c", "case-c", "GET /y")
    result = judge.check_cases_package(ws, "alpha", ["GET /x"])
    assert result["status"] == "FAIL" and any("not in this package" in e for e in result["errors"])


def test_cases_package_rejects_duplicate_ids(tmp_path: Path):
    ws = tmp_path / "ws"
    _case(ws, "alpha", "a", "same-id", "GET /x")
    _case(ws, "beta", "b", "same-id", "GET /y")
    result = judge.check_cases_package(ws, "alpha", ["GET /x"])
    assert result["status"] == "FAIL" and any("same-id" in e for e in result["errors"])


def test_package_check_before_blueprint_rejects_zero_cases(tmp_path: Path):
    result = judge_cases_pkg(tmp_path, {"package": "alpha", "endpoints": ["GET /x"], "functions": []})
    assert not result.ok
    assert result.detail["cases"] == 0
    assert "GET /x" in result.relay


def test_package_check_uses_endpoints_before_blueprint(tmp_path: Path):
    _case(tmp_path, "get-x", "a", "case-a", "GET /x")
    result = judge_cases_pkg(tmp_path, {"package": "alpha", "endpoints": ["GET /x"], "functions": []})
    assert result.ok and result.detail["cases"] == 1


def test_empty_package_scope_cannot_pass(tmp_path: Path):
    assert judge.check_cases_package(tmp_path, "alpha", [])["status"] == "FAIL"


@pytest.mark.parametrize("refs", [None, [], "GET /x#responses[0]", [123], [""]])
def test_package_check_requires_current_fact_refs(tmp_path: Path, refs):
    path = _case(tmp_path, "alpha", "a", "case-a", "GET /x")
    case = json.loads(path.read_text(encoding="utf-8"))
    case["fact_refs"] = refs
    case["spec_refs"] = ["GET /x#responses[0]"]
    path.write_text(json.dumps(case), encoding="utf-8")
    result = judge.check_cases_package(tmp_path, "alpha", ["GET /x"])
    assert result["status"] == "FAIL" and any("fact_refs" in e for e in result["errors"])


def test_package_check_rejects_non_string_endpoint(tmp_path: Path):
    path = _case(tmp_path, "alpha", "a", "case-a", "GET /x")
    case = json.loads(path.read_text(encoding="utf-8"))
    case["endpoint"] = ["GET /x"]
    path.write_text(json.dumps(case), encoding="utf-8")
    assert judge.check_cases_package(tmp_path, "alpha", ["GET /x"])["status"] == "FAIL"
