"""Deterministic fake worker script executed as a subprocess by CommandLauncher during flow tests."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rsi_mono2esls.coord.tools import submit_task, write_json_atomic  # noqa: E402


def main() -> int:
    ws = Path(os.environ["RSI_WORKSPACE"])
    task = os.environ["RSI_TASK_ID"]
    attempt = int(os.environ["RSI_ATTEMPT"])
    variant = os.environ.get("RSI_VARIANT") or ""

    write_json_atomic(ws / "storage" / "stage_reports" / f"{task}.json", {"task": task, "attempt": attempt, "ok": True})

    if task == "A1":
        write_json_atomic(
            ws / "storage" / "monolith_profile.json",
            {
                "app_id": "bookstore-demo",
                "language": "nodejs",
                "runtime_version": "nodejs24.x",
                "framework": "express",
                "arm64_compatible": True,
                "endpoints": [
                    {"method": "POST", "path": "/orders", "max_req_payload_mb": 0.2, "max_resp_payload_mb": 0.2},
                    {"method": "GET", "path": "/books", "max_req_payload_mb": 0.05, "max_resp_payload_mb": 0.4},
                ],
                "database": {"engine_family": "postgresql", "tables": ["orders", "books"]},
            },
        )

    elif task == "A2":
        (ws / "tests" / "functional").mkdir(parents=True, exist_ok=True)
        (ws / "loadtest").mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            ws / "storage" / "workload_profile.json",
            {
                "app_id": "bookstore-demo",
                "frozen": True,
                "reference_traffic_pattern": "bursty",
                "categories": [
                    {"category_id": "create_order", "endpoints": ["POST /orders"], "weight": 0.25, "critical_path": True, "is_write": True},
                    {"category_id": "list_books", "endpoints": ["GET /books"], "weight": 0.75, "critical_path": True},
                ],
                "business_flows": [
                    {"flow_id": "purchase_flow", "outcome_unit": "order_placed", "request_categories": ["create_order"]}
                ],
            },
        )

    elif task == "A3":
        # Attempt 1 picks m7g.large; after A4 memory_headroom rollback, attempt 2 upgrades to m7g.xlarge!
        itype = "m7g.large" if attempt == 1 else "m7g.xlarge"
        mem = 8.0 if attempt == 1 else 16.0
        write_json_atomic(
            ws / "storage" / "baseline_spec.json",
            {
                "instance_type": itype,
                "instance_vcpu": 2 if attempt == 1 else 4,
                "instance_memory_gb": mem,
                "db_instance_class": "db.r6g.large",
                "asg_target_utilization_pct": 70.0,
            },
        )

    elif task == "B1":
        write_json_atomic(
            ws / "storage" / "b1_units.json",
            {
                "units": [
                    {
                        "unit_id": "order_unit",
                        "roles": ["online-api"],
                        "routes": ["POST /orders"],
                        "tables": ["orders"],
                        "seed_ids": ["SEED-DECOMP-02"],
                    },
                    {
                        "unit_id": "catalog_unit",
                        "roles": ["online-api"],
                        "routes": ["GET /books"],
                        "tables": ["books"],
                        "seed_ids": ["SEED-DECOMP-02"],
                    },
                ],
                "edges": [],
                "embedded_shared_libs": ["shared/dto"],
                "cross_cutting_concerns": {"auth": "gateway_authorizer"},
            },
        )

    elif task == "B2":
        write_json_atomic(
            ws / "storage" / "b2_recommendations.json",
            {
                "items": [
                    {
                        "unit_id": "order_unit",
                        "top_k": [
                            {
                                "option_id": "ord_ev",
                                "compute": "lambda_event",
                                "routing": "apigw_integration",
                                "rds_proxy": True,
                                "seed_ids": ["SEED-COMP-02", "SEED-DATA-02"],
                            }
                        ],
                        "d_arch_data_candidates": ["dynamodb"],
                    },
                    {
                        "unit_id": "catalog_unit",
                        "top_k": [
                            {
                                "option_id": "cat_ev",
                                "compute": "lambda_event",
                                "routing": "apigw_integration",
                                "rds_proxy": True,
                                "seed_ids": ["SEED-COMP-02", "SEED-DATA-02"],
                            }
                        ],
                    },
                ]
            },
        )

    elif task == "B3":
        write_json_atomic(
            ws / "storage" / "b3_entry.json",
            {
                "entry_kind": "apigw_http_front",
                "auth_carrier": "gateway_authorizer",
                "seed_ids": ["SEED-ENTRY-05", "SEED-ENTRY-06"],
                "rationale": "Pure serverless HTTP API Regional",
            },
        )

    elif task == "B4":
        entry = json.loads((ws / "storage" / "b3_entry.json").read_text(encoding="utf-8"))
        write_json_atomic(
            ws / "storage" / "migration_plan.json",
            {
                "app_id": "bookstore-demo",
                "selected_scenario": "bursty",
                "entry": entry,
                "selected_units": {
                    "order_unit": {
                        "option_id": "ord_ev",
                        "compute": "lambda_event",
                        "routing": "apigw_integration",
                        "rds_proxy": True,
                        "seed_ids": ["SEED-COMP-02", "SEED-DATA-02"],
                    },
                    "catalog_unit": {
                        "option_id": "cat_ev",
                        "compute": "lambda_event",
                        "routing": "apigw_integration",
                        "rds_proxy": True,
                        "seed_ids": ["SEED-COMP-02", "SEED-DATA-02"],
                    },
                },
                "cost_preview": {
                    "f_m_hourly_usd": 0.4457,
                    "f_n_hourly_usd": 0.3200,
                    "v_n_per_req_est_usd": 0.0000015,
                    "predicted_advantage_regime": "low_and_bursty",
                },
                "d_arch_candidates": [
                    {
                        "variant_id": "v1",
                        "axis": "h5_data_layer",
                        "description": "Replace orders/books tables with DynamoDB On-Demand",
                        "target_units": ["order_unit", "catalog_unit"],
                        "source_reason": "h5_data_candidate",
                        "seed_ids": ["SEED-TUNE-13", "SEED-TUNE-16"],
                    },
                    {
                        "variant_id": "v2",
                        "axis": "compute_interaction_entry",
                        "description": "Exploratory variant that will hit an architectural C3 blocker",
                        "target_units": ["order_unit"],
                        "source_reason": "b2_tied_candidate",
                        "seed_ids": ["SEED-COMP-05"],
                    },
                ],
            },
        )
        write_json_atomic(
            ws / "storage" / "design_space.json",
            {
                "app_id": "bookstore-demo",
                "base_variant_id": "v0",
                "options": [
                    {"option_id": "ent_http", "axis": "entry", "summary": "HTTP API Regional", "is_baseline_v0": True, "seed_ids": ["SEED-ENTRY-05"]},
                    {"option_id": "cmp_lambda", "axis": "compute", "summary": "Lambda event handlers", "is_baseline_v0": True, "seed_ids": ["SEED-COMP-02"]},
                    {"option_id": "net_vpcless", "axis": "network", "summary": "0-NAT VPC endpoint topology", "is_baseline_v0": True, "seed_ids": ["SEED-ENTRY-06"]},
                    {"option_id": "dat_pg_proxy", "axis": "data_layer", "summary": "RDS PostgreSQL + Proxy", "is_baseline_v0": True, "seed_ids": ["SEED-DATA-02"]},
                    {"option_id": "asy_sync_v0", "axis": "async", "summary": "Direct sync baseline", "is_baseline_v0": True, "seed_ids": ["SEED-COMP-05"]},
                ],
            },
        )

    elif task.startswith("C1_"):
        scope_raw = os.environ.get("RSI_TASK_SCOPE_JSON") or ""
        repo_dir = ws / "output" / (f"repo-{variant}" if variant and f"output/repo-{variant}/**" in scope_raw else "repo")
        for sub in ("services", "shared", "infra", "tests"):
            (repo_dir / sub).mkdir(parents=True, exist_ok=True)
        (repo_dir / "services" / f"marker_{variant}_a{attempt}.txt").write_text("ok", encoding="utf-8")

    elif task.startswith("C2_"):
        write_json_atomic(ws / "storage" / "cdk_compliance.json", {"passed": True, "violations": []})

    elif task.startswith("D_LOCAL_"):
        scope_raw = os.environ.get("RSI_TASK_SCOPE_JSON") or ""
        repo_dir = ws / "output" / (f"repo-{variant}" if variant and f"output/repo-{variant}/**" in scope_raw else "repo")
        (repo_dir / "services").mkdir(parents=True, exist_ok=True)
        marker = repo_dir / "services" / f"tuning_{variant}.txt"
        marker.write_text(f"tuned_attempt_{attempt}", encoding="utf-8")

    elif task == "E5":
        winner = json.loads((ws / "eval" / "winner_selection.json").read_text(encoding="utf-8"))
        (ws / "eval" / "evaluation_report.md").write_text(
            f"# Evaluation Report\n\nWinner: {winner['winner_variant_id']} (basis: {winner['comparison_basis']})\n",
            encoding="utf-8",
        )

    submit_task(summary=f"{task} attempt {attempt} completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
