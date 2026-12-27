from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from rsi_mono2esls.coord.dispatcher import EXIT_DONE, Dispatcher
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.coord.tools import write_json_atomic
from rsi_mono2esls.coord.workers import CommandLauncher

FAKE_WORKER = Path(__file__).resolve().parent / "fake_hybrid_worker.py"


def test_full_ae_pipeline_with_rollbacks_and_symmetric_d_arch_d_local(tmp_path: Path) -> None:
    ws = tmp_path / "run-bookstore"
    monolith = tmp_path / "monolith-src"
    monolith.mkdir()

    counters: dict[str, int] = {"a4": 0, "c3_v0": 0}

    def hook_a4(w: Path, _spec: TaskSpec) -> None:
        counters["a4"] += 1
        # First A4 run violates Q1.3 memory headroom (14% < 20%) -> must auto-rollback to A3!
        mem_ok = counters["a4"] >= 2
        write_json_atomic(
            w / "storage" / "calibration_report.json",
            {
                "bottleneck_resource": "cpu",
                "memory_headroom_ok": mem_ok,
                "min_observed_memory_headroom": 0.14 if not mem_ok else 0.38,
                "slope_u_per_rps": 0.5,
                "intercept_u_pct": 2.0,
                "r_max_rps": 160.0,
                "load_points_rps": {"L0": 0.0, "L1": 6.0, "L2": 36.0, "L3": 96.0, "L4": 136.0, "L5": 176.0, "L6_15x": 240.0},
                "steady_slos_by_point": {},
                "burst_slos_anchored_l4": [],
                "monolith_hourly_fixed_cost_usd": 0.4457,
            },
        )

    def hook_c3(w: Path, variant: str, _spec: TaskSpec) -> None:
        if variant == "v0":
            counters["c3_v0"] += 1
            # First C3_v0 fails once -> triggers local fix rework on C1_v0, then passes on 2nd try!
            passed = counters["c3_v0"] >= 2
            write_json_atomic(
                w / "storage" / "c3_functional_gate.json",
                {"passed": passed, "architectural_blocker": False, "failures": [] if passed else ["order status 500"]},
            )
        elif variant == "v1":
            write_json_atomic(
                w / "storage" / "c3_functional_gate.json",
                {"passed": True, "architectural_blocker": False, "failures": []},
            )
        elif variant == "v2":
            # Variant v2 hits an architectural blocker -> must be isolated without touching v0 or v1!
            write_json_atomic(
                w / "storage" / "c3_functional_gate.json",
                {"passed": False, "architectural_blocker": True, "failures": ["Web Function 10s init timeout breached"]},
            )

    def hook_e_init(w: Path, variant: str, _spec: TaskSpec) -> None:
        # Notice: v1-init ($0.000112) is WORSE than v0-tuned ($0.000100),
        # because v1 hasn't run D_LOCAL_v1 yet to turn off redundant RDS Proxy & resize memory!
        init_cost = 0.000125 if variant == "v0" else 0.000112
        write_json_atomic(
            w / "eval" / "variants" / f"{variant}-init.json",
            {
                "variant_id": variant,
                "stage_tag": "init",
                "c3_passed": True,
                "all_slo_passed": True,
                "bottleneck_category": "create_order",
                "bottleneck_p99_ms": 92.0,
                "target_unit_outcome_cost_usd": init_cost,
            },
        )

    def hook_d_local_eval(w: Path, variant: str, round_num: int, _spec: TaskSpec) -> None:
        if variant == "v0":
            # Round 1: drops cost 0.000125 -> 0.000100 (-20%, KEPT); Rounds 2 & 3: no gain -> early stop at round 3!
            costs = {1: 0.000100, 2: 0.000103, 3: 0.000099}
            p99s = {1: 80.0, 2: 83.0, 3: 79.0}
        else:
            # Symmetric D_LOCAL_v1: Round 1 turns off RDS Proxy & tunes memory -> drops 0.000112 -> 0.000072 (KEPT, beats v0-tuned!);
            # Rounds 2 & 3: no further gain -> early stop at round 3!
            costs = {1: 0.000072, 2: 0.000073, 3: 0.000072}
            p99s = {1: 64.0, 2: 65.0, 3: 64.0}

        write_json_atomic(
            w / "eval" / "variants" / f"{variant}-round-{round_num}.json",
            {
                "variant_id": variant,
                "stage_tag": f"round-{round_num}",
                "c3_passed": True,
                "all_slo_passed": True,
                "bottleneck_category": "create_order",
                "bottleneck_p99_ms": p99s.get(round_num, 80.0),
                "target_unit_outcome_cost_usd": costs.get(round_num, 0.000100),
            },
        )

    def hook_e_full(w: Path, _spec: TaskSpec) -> None:
        winner = json.loads((w / "eval" / "winner_selection.json").read_text(encoding="utf-8"))
        write_json_atomic(
            w / "eval" / "e_full_metrics_and_cost.json",
            {
                "evaluated_winner": winner["winner_variant_id"],
                "points": {"L0": {}, "L1": {}, "L2": {}, "L3": {}, "L4": {}, "L5": {}, "L6_15x": {}, "BURST": {}},
                "inflection": {"status": "inflection_within_single_node", "u_star_pct": 42.5},
            },
        )

    flow = HybridMigrationFlow(
        mode="benchmark",
        hooks={
            "run_a4_calibration": hook_a4,
            "run_c3_gate": hook_c3,
            "run_e_init": hook_e_init,
            "run_d_local_quick_eval": hook_d_local_eval,
            "run_e_full": hook_e_full,
        },
    )
    class _FastGuard:
        def capture(self) -> dict[str, Any]:
            return {}

        def load(self, baseline: dict[str, Any]) -> None:
            pass

        def violations(self) -> dict[str, list[str]]:
            return {"repo_new": [], "repo_changed": [], "agents": []}

        def revert(self, paths: list[str]) -> None:
            pass

    launcher = CommandLauncher([sys.executable, str(FAKE_WORKER)], cwd=ws)
    logs: list[str] = []
    dispatcher = Dispatcher(
        ws=ws,
        monolith=monolith,
        template="hybrid_ae",
        flow=flow,
        launcher=launcher,
        guard=_FastGuard(),  # type: ignore[arg-type]
        stamp=lambda: {"test": True},
        poll_s=0.05,
        handler=False,
        log=logs.append,
    )

    rc = dispatcher.run(max_cycles=1200)
    assert rc == EXIT_DONE, f"Dispatcher did not finish cleanly (rc={rc}):\n" + "\n".join(logs[-30:])

    # 1. Every static and dynamically mounted task on the br board is closed
    tasks = dispatcher.board.tasks()
    assert all(info["status"] == "closed" for info in tasks.values()), tasks
    for dyn_id in ("C1_v1", "D_LOCAL_v1", "TEARDOWN_v1", "C1_v2", "C3_v2", "TEARDOWN_v2"):
        assert dyn_id in tasks

    # 2. Verify A4 -> A3 memory headroom resize rollback occurred
    baseline = json.loads((ws / "storage" / "baseline_spec.json").read_text(encoding="utf-8"))
    assert baseline["instance_type"] == "m7g.xlarge"

    # 3. Verify D_LOCAL_v0 & D_LOCAL_v1 both ran 3 rounds (1 kept + 2 non-improving early stop) and rolled back unkept edits
    assert dispatcher.events.count("spawn", "D_LOCAL_v0") == 3
    assert dispatcher.events.count("spawn", "D_LOCAL_v1") == 3
    assert (ws / "output" / "repo-v1" / "services" / "tuning_v1.txt").read_text(encoding="utf-8") == "tuned_attempt_1"

    # 4. Verify v2 C3 failure was isolated while v1 won fairly on tuned-vs-tuned!
    assert (ws / "eval" / "variants" / "v2-infeasible.json").is_file()
    assert dispatcher.events.count("spawn", "D_LOCAL_v2") == 0

    winner = json.loads((ws / "eval" / "winner_selection.json").read_text(encoding="utf-8"))
    assert winner["winner_variant_id"] == "v1"
    assert winner["comparison_basis"] == "post_d_local_tuned_vs_tuned"

    # 5. Verify O6 ledger recorded D-local, C3 rollback (v2), and fair D-arch comparison notes
    notes_lines = (ws / "ledger" / "o6_case_notes.jsonl").read_text(encoding="utf-8").splitlines()
    stages_logged = {json.loads(line)["source_stage"] for line in notes_lines}
    assert {"D_local", "C3_rollback", "D_arch_comparison"} <= stages_logged

    # 6. Verify E5 final report & cleanup audit
    assert (ws / "eval" / "evaluation_report.md").is_file()
    assert json.loads((ws / "eval" / "cleanup_audit.json").read_text(encoding="utf-8"))["clean"] is True
