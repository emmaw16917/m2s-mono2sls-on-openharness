"""Unit tests for V10.3 deterministic Round 2 orthogonal D_ARCH_COMPOSE."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.schemas import DArchCandidateSpec


def _diag(vid: str, *, cost: float, fn: float, p99: float = 200.0, slo: bool = False, c3: bool = True) -> dict:
    return {
        "variant_id": vid,
        "stage_tag": "tuned",
        "c3_passed": c3,
        "all_slo_passed": slo,
        "diagnostic_point": "L4",
        "target_unit_outcome_cost_usd": cost,
        "worst_category_p99_ms": p99,
        "bottleneck_category": "api_search",
        "bottleneck_p99_ms": p99,
        "fixed_hourly_cost_usd": fn,
        "points": {"L4": []},
    }


class _FakeBoard:
    def __init__(self, statuses: dict[str, str]):
        self._items = {k: {"spec": {"id": k}, "deps": []} for k in statuses}
        self._statuses = dict(statuses)
        self.added_deps: list[tuple[str, str]] = []

    def tasks(self):
        return self._items

    def status(self, tid: str) -> str:
        return self._statuses[tid]

    def add_task(self, spec_json: dict, deps) -> None:
        self._items[spec_json["id"]] = {"spec": spec_json, "deps": list(deps)}
        self._statuses[spec_json["id"]] = "open"

    def add_dep(self, tid: str, dep: str) -> None:
        self.added_deps.append((tid, dep))


class _FakeEvents:
    def __init__(self):
        self.log = []

    def append(self, typ: str, **kw) -> None:
        self.log.append((typ, kw))


class _FakeDispatcher:
    def __init__(self, ws: Path, statuses: dict[str, str]):
        self.ws = ws
        self.coord = ws / "coord"
        self.coord.mkdir(parents=True, exist_ok=True)
        self.board = _FakeBoard(statuses)
        self.events = _FakeEvents()


def _seed_round1(
    ws: Path,
    c1: DArchCandidateSpec,
    c2: DArchCandidateSpec,
    d0: dict,
    d1: dict,
    d2: dict,
) -> None:
    (ws / "eval" / "variants").mkdir(parents=True, exist_ok=True)
    (ws / "storage" / "variants").mkdir(parents=True, exist_ok=True)
    (ws / "eval" / "d_arch_decision.json").write_text(
        json.dumps({"triggered": True, "variants_mounted": [c1.variant_id, c2.variant_id]}),
        encoding="utf-8",
    )
    (ws / "storage" / "variants" / f"{c1.variant_id}_spec.json").write_text(c1.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "variants" / f"{c2.variant_id}_spec.json").write_text(c2.model_dump_json(), encoding="utf-8")
    (ws / "eval" / "variants" / "v0-tuned.json").write_text(json.dumps(d0), encoding="utf-8")
    (ws / "eval" / "variants" / f"{c1.variant_id}-tuned.json").write_text(json.dumps(d1), encoding="utf-8")
    (ws / "eval" / "variants" / f"{c2.variant_id}-tuned.json").write_text(json.dumps(d2), encoding="utf-8")


def test_compose_mounts_once_when_both_round1_orthogonal_winners_close(tmp_path: Path) -> None:
    c1 = DArchCandidateSpec(
        variant_id="DA-H5-ASV2",
        axis="h5_data_layer",
        description="asv2",
        target_units=["U-bookmark-core"],
        replacement_summary={"proposed_db_replacement": "aurora_serverless_v2"},
        source_reason="h5_data_candidate",
        seed_ids=["SEED-DATA-15"],
        priority=1,
        expected_f_n_delta_hourly_usd=-0.111,
    )
    c2 = DArchCandidateSpec(
        variant_id="DA-COALESCE-FARGATE",
        axis="compute_interaction_entry",
        description="coalesce",
        target_units=["U-html-snapshot-pipeline"],
        replacement_summary={"service_group": "core-api"},
        source_reason="b4_soft_conflict",
        seed_ids=["SEED-COMP-21"],
        priority=2,
        expected_f_n_delta_hourly_usd=-0.0395,
    )
    _seed_round1(
        tmp_path,
        c1,
        c2,
        _diag("v0", cost=0.0010, fn=0.3355, p99=200.0, slo=False),
        _diag("DA-H5-ASV2", cost=0.0007, fn=0.2245, p99=190.0, slo=False),
        _diag("DA-COALESCE-FARGATE", cost=0.0009, fn=0.2960, p99=195.0, slo=False),
    )

    flow = HybridMigrationFlow(mode="benchmark")
    # While second teardown is still open, do NOT compose yet
    disp_wait = _FakeDispatcher(
        tmp_path,
        {"TEARDOWN_DA-H5-ASV2": "closed", "TEARDOWN_DA-COALESCE-FARGATE": "open", "SELECT_WINNER": "open"},
    )
    flow.on_task_closed(TaskSpec(id="TEARDOWN_DA-H5-ASV2", stage="TEARDOWN", variant="DA-H5-ASV2"), disp_wait)
    assert not (tmp_path / "eval" / "d_arch_compose_decision.json").exists()

    # Once all Round 1 teardowns close, compose A+B and wire SELECT_WINNER dep
    disp_go = _FakeDispatcher(
        tmp_path,
        {"TEARDOWN_DA-H5-ASV2": "closed", "TEARDOWN_DA-COALESCE-FARGATE": "closed", "SELECT_WINNER": "open"},
    )
    flow.on_task_closed(
        TaskSpec(id="TEARDOWN_DA-COALESCE-FARGATE", stage="TEARDOWN", variant="DA-COALESCE-FARGATE"), disp_go
    )
    dec = json.loads((tmp_path / "eval" / "d_arch_compose_decision.json").read_text(encoding="utf-8"))
    assert dec["triggered"] is True
    cvid = dec["composed_variant_id"]
    assert cvid.startswith("DA-COMPOSE-")
    assert f"C1_{cvid}" in disp_go.board.tasks()
    assert ("SELECT_WINNER", f"TEARDOWN_{cvid}") in disp_go.board.added_deps
    assert f"output/repo-{cvid}/**" in disp_go.board.tasks()[f"C1_{cvid}"]["spec"]["scope"]


def test_compose_blocks_conflicts_and_non_winners(tmp_path: Path) -> None:
    c1 = DArchCandidateSpec(
        variant_id="DA-H5-ASV2",
        axis="h5_data_layer",
        description="asv2",
        target_units=["U-bookmark-core"],
        source_reason="h5_data_candidate",
        seed_ids=["SEED-DATA-15"],
        conflicts_with=["DA-H5-DSQL"],
    )
    c2 = DArchCandidateSpec(
        variant_id="DA-H5-DSQL",
        axis="h5_data_layer",
        description="dsql",
        target_units=["U-identity-account"],
        source_reason="h5_data_candidate",
        seed_ids=["SEED-TUNE-20"],
    )
    _seed_round1(
        tmp_path,
        c1,
        c2,
        _diag("v0", cost=0.0010, fn=0.3355),
        _diag("DA-H5-ASV2", cost=0.0007, fn=0.2245),
        _diag("DA-H5-DSQL", cost=0.0006, fn=0.1800),
    )
    disp = _FakeDispatcher(
        tmp_path,
        {"TEARDOWN_DA-H5-ASV2": "closed", "TEARDOWN_DA-H5-DSQL": "closed", "SELECT_WINNER": "open"},
    )
    HybridMigrationFlow(mode="benchmark").on_task_closed(
        TaskSpec(id="TEARDOWN_DA-H5-DSQL", stage="TEARDOWN", variant="DA-H5-DSQL"), disp
    )
    dec = json.loads((tmp_path / "eval" / "d_arch_compose_decision.json").read_text(encoding="utf-8"))
    assert dec["triggered"] is False
    assert not any(tid.startswith("C1_DA-COMPOSE-") for tid in disp.board.tasks())
