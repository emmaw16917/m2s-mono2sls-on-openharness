"""E4 Measured-Usage x H8 On-Demand Public Price Calculator with Q2 Inclusion/Exclusion Split."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rsi_mono2esls.config_loader import load_prices


@dataclass(frozen=True)
class PointCostBreakdown:
    window_hours: float
    included_total_hourly_usd: float
    managed_db_hourly_usd: float           # Q1.7: included in total, also itemized separately
    compute_and_api_hourly_usd: float
    excluded_observability_hourly_usd: float  # Q2: reported separately, excluded from comparison
    component_hourly_usd: dict[str, float] = field(default_factory=dict)
    excluded_details_hourly_usd: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_hours": round(self.window_hours, 4),
            "included_total_hourly_usd": round(self.included_total_hourly_usd, 6),
            "managed_db_hourly_usd": round(self.managed_db_hourly_usd, 6),
            "compute_and_api_hourly_usd": round(self.compute_and_api_hourly_usd, 6),
            "excluded_observability_hourly_usd": round(self.excluded_observability_hourly_usd, 6),
            "component_hourly_usd": {k: round(v, 6) for k, v in self.component_hourly_usd.items()},
            "excluded_details_hourly_usd": {k: round(v, 6) for k, v in self.excluded_details_hourly_usd.items()},
        }


def compute_hourly_cost_from_usage(
    usage: dict[str, Any],
    window_seconds: float,
    prices: dict[str, Any] | None = None,
) -> PointCostBreakdown:
    """Compute hourly workload cost (included) and observability cost (excluded, Q2) from measured usage.

    ``usage`` records exact measured quantities inside the steady window of ``window_seconds``:
    - ec2_instances: dict[instance_type, instance_seconds]
    - fargate_arm64_vcpu_seconds, fargate_arm64_gb_seconds
    - lambda_event_requests, lambda_event_arm64_gb_seconds (including INIT), lambda_pc_arm64_gb_seconds
    - lambda_web_requests, lambda_web_active_vcpu_seconds, lambda_web_lifecycle_gb_seconds
    - apigw_http_requests, apigw_rest_requests
    - alb_hours, alb_lcu_hours, nlb_hours, nlb_lcu_hours
    - db_instance_class, db_instance_hours, rds_proxy_vcpu_hours, aurora_acu_hours, aurora_io_requests, aurora_io_mode, dsql_dpus
    - dynamodb_wru, dynamodb_rru
    - sqs_requests, sns_publishes, eventbridge_events, sfn_express_requests, sfn_standard_transitions
    - s3_puts, s3_gets, nat_hours, nat_gb, vpc_interface_endpoint_az_hours, vpc_interface_endpoint_gb, data_transfer_out_gb
    - cw_logs_ingest_gb, cw_custom_metrics, xray_traces, loadgen_hours, canary_http_requests (Q2 excluded)
    """
    if window_seconds <= 0:
        raise ValueError("window_seconds must be > 0")
    p = prices or load_prices()
    hours = window_seconds / 3600.0
    scale = 1.0 / hours  # normalize window cost to USD/hour

    comp: dict[str, float] = {}

    # EC2
    ec2_cost = 0.0
    for itype, sec in (usage.get("ec2_instances") or {}).items():
        rate = float(p["ec2_hourly"].get(itype, 0.0))
        ec2_cost += rate * (float(sec) / 3600.0)
    if ec2_cost > 0:
        comp["ec2"] = ec2_cost * scale

    # Fargate
    fg_cost = (
        (float(usage.get("fargate_arm64_vcpu_seconds", 0.0)) / 3600.0) * float(p["fargate"]["arm64_vcpu_per_hour"])
        + (float(usage.get("fargate_arm64_gb_seconds", 0.0)) / 3600.0) * float(p["fargate"]["arm64_gb_per_hour"])
    )
    if fg_cost > 0:
        comp["fargate"] = fg_cost * scale

    # Lambda Event Functions (including INIT & optional Provisioned Concurrency)
    lam_ev_cost = (
        float(usage.get("lambda_event_requests", 0.0)) * float(p["lambda_event"]["request_price"])
        + float(usage.get("lambda_event_arm64_gb_seconds", 0.0)) * float(p["lambda_event"]["arm64_gb_second"])
        + float(usage.get("lambda_pc_arm64_gb_seconds", 0.0)) * float(p["lambda_event"]["provisioned_arm64_gb_second"])
    )
    if lam_ev_cost > 0:
        comp["lambda_event"] = lam_ev_cost * scale

    # Lambda Web Functions
    lam_web_cost = (
        float(usage.get("lambda_web_requests", 0.0)) * float(p["lambda_web"]["request_price"])
        + float(usage.get("lambda_web_active_vcpu_seconds", 0.0)) * float(p["lambda_web"]["active_vcpu_second_arm64"])
        + float(usage.get("lambda_web_lifecycle_gb_seconds", 0.0)) * float(p["lambda_web"]["lifecycle_gb_second_arm64"])
    )
    if lam_web_cost > 0:
        comp["lambda_web"] = lam_web_cost * scale

    # API Gateway & ALB
    apigw_cost = (
        float(usage.get("apigw_http_requests", 0.0)) * float(p["api_gateway"]["http_api_per_request"])
        + float(usage.get("apigw_rest_requests", 0.0)) * float(p["api_gateway"]["rest_api_per_request"])
    )
    if apigw_cost > 0:
        comp["api_gateway"] = apigw_cost * scale

    alb_cost = (
        float(usage.get("alb_hours", 0.0)) * float(p["alb"]["hourly"])
        + float(usage.get("alb_lcu_hours", 0.0)) * float(p["alb"]["lcu_hourly"])
    )
    if alb_cost > 0:
        comp["alb"] = alb_cost * scale

    nlb_p = p.get("nlb") or {"hourly": 0.0225, "lcu_hourly": 0.006}
    nlb_cost = (
        float(usage.get("nlb_hours", 0.0)) * float(nlb_p["hourly"])
        + float(usage.get("nlb_lcu_hours", 0.0)) * float(nlb_p["lcu_hourly"])
    )
    if nlb_cost > 0:
        comp["nlb"] = nlb_cost * scale

    # Database & Data Layer
    db_cost = 0.0
    db_class = usage.get("db_instance_class")
    if db_class:
        db_cost += float(usage.get("db_instance_hours", hours)) * float(p["rds_aurora"].get(f"{db_class}_hourly", 0.26))
    aurora_io_mode = str(usage.get("aurora_io_mode") or "standard").strip().lower()
    if aurora_io_mode == "io_optimized":
        acu_rate = float(p["rds_aurora"].get("aurora_io_opt_acu_hourly", float(p["rds_aurora"]["aurora_acu_hourly"]) * 1.3))
        db_cost += float(usage.get("aurora_acu_hours", 0.0)) * acu_rate
    else:
        db_cost += float(usage.get("aurora_acu_hours", 0.0)) * float(p["rds_aurora"]["aurora_acu_hourly"])
        aurora_io = float(usage.get("aurora_io_requests", 0.0))
        if aurora_io <= 0.0:
            aurora_io = float(usage.get("aurora_read_iops_total", 0.0)) + float(usage.get("aurora_write_iops_total", 0.0))
        if aurora_io > 0.0:
            db_cost += (aurora_io / 1_000_000.0) * float(p["rds_aurora"].get("aurora_io_per_million", 0.20))
    db_cost += (float(usage.get("dsql_dpus", 0.0)) / 1_000_000.0) * float(p["rds_aurora"]["dsql_dpu_per_million"])
    db_cost += (
        (float(usage.get("dynamodb_wru", 0.0)) / 1_000_000.0) * float(p["dynamodb"]["on_demand_wru_per_million"])
        + (float(usage.get("dynamodb_rru", 0.0)) / 1_000_000.0) * float(p["dynamodb"]["on_demand_rru_per_million"])
    )
    if db_cost > 0:
        comp["database"] = db_cost * scale

    proxy_cost = float(usage.get("rds_proxy_vcpu_hours", 0.0)) * float(p["rds_aurora"]["rds_proxy_vcpu_hourly"])
    if proxy_cost > 0:
        comp["rds_proxy"] = proxy_cost * scale

    # Messaging & Storage & Network
    msg_cost = (
        float(usage.get("sqs_requests", 0.0)) * float(p["messaging_orchestration"]["sqs_per_request"])
        + float(usage.get("sns_publishes", 0.0)) * float(p["messaging_orchestration"]["sns_per_publish"])
        + float(usage.get("eventbridge_events", 0.0)) * float(p["messaging_orchestration"]["eventbridge_per_event"])
        + float(usage.get("sfn_express_requests", 0.0)) * float(p["messaging_orchestration"]["step_functions_express_per_request"])
        + float(usage.get("sfn_standard_transitions", 0.0)) * float(p["messaging_orchestration"]["step_functions_standard_per_transition"])
    )
    if msg_cost > 0:
        comp["messaging"] = msg_cost * scale

    vpce_az_hr = float(usage.get("vpc_interface_endpoint_az_hours", usage.get("vpc_endpoint_hours", 0.0)))
    vpce_gb = float(usage.get("vpc_interface_endpoint_gb", 0.0))
    net_store_cost = (
        float(usage.get("s3_puts", 0.0)) * float(p["storage_network"]["s3_put_per_request"])
        + float(usage.get("s3_gets", 0.0)) * float(p["storage_network"]["s3_get_per_request"])
        + float(usage.get("nat_hours", 0.0)) * float(p["storage_network"]["nat_gateway_hourly"])
        + float(usage.get("nat_gb", 0.0)) * float(p["storage_network"]["nat_gateway_per_gb"])
        + vpce_az_hr * float(p["storage_network"].get("vpc_interface_endpoint_az_hourly", 0.01))
        + vpce_gb * float(p["storage_network"].get("vpc_interface_endpoint_per_gb", 0.01))
        + float(usage.get("data_transfer_out_gb", 0.0)) * float(p["storage_network"]["data_transfer_out_per_gb"])
    )
    if net_store_cost > 0:
        comp["storage_and_network"] = net_store_cost * scale

    included_hourly = sum(comp.values())
    managed_db_hourly = comp.get("database", 0.0)

    # Q2: Excluded observability & evaluation tool costs (reported separately)
    obs_p = p["observability_excluded_q2"]
    excl: dict[str, float] = {}
    logs_cost = float(usage.get("cw_logs_ingest_gb", 0.0)) * float(obs_p["cw_logs_ingest_per_gb"]) * scale
    if logs_cost > 0:
        excl["cloudwatch_logs"] = logs_cost
    metrics_cost = (float(usage.get("cw_custom_metrics", 0.0)) * float(obs_p["cw_custom_metric_month"])) / 730.0
    if metrics_cost > 0:
        excl["cloudwatch_metrics"] = metrics_cost
    xray_cost = (float(usage.get("xray_traces", 0.0)) / 1_000_000.0) * float(obs_p["xray_traces_recorded_per_million"]) * scale
    if xray_cost > 0:
        excl["xray"] = xray_cost
    loadgen_cost = float(usage.get("loadgen_hours", hours)) * float(obs_p["loadgen_c7g_xlarge_hourly"]) * scale
    if loadgen_cost > 0:
        excl["loadgen_ec2"] = loadgen_cost
    canary_reqs = float(usage.get("canary_http_requests", 0.0))
    if canary_reqs > 0:
        canary_rate = float(obs_p.get("canary_http_per_request", p["api_gateway"]["http_api_per_request"]))
        excl["async_canary_probe"] = canary_reqs * canary_rate * scale

    return PointCostBreakdown(
        window_hours=hours,
        included_total_hourly_usd=included_hourly,
        managed_db_hourly_usd=managed_db_hourly,
        compute_and_api_hourly_usd=included_hourly - managed_db_hourly,
        excluded_observability_hourly_usd=sum(excl.values()),
        component_hourly_usd=comp,
        excluded_details_hourly_usd=excl,
    )


def compute_monolith_fixed_hourly_usd(
    baseline: Any,
    *,
    storage_gb: float = 20.0,
    prices: dict[str, Any] | None = None,
    include_alb: bool = True,
) -> dict[str, Any]:
    """Deterministically compute M-asg baseline hourly fixed cost (F_m) from canonical config/prices_us_east_1.json.

    Eliminates hand-typed unit-price errors (e.g., confusing ALB LCU $0.008/h with ALB base $0.0225/h).
    """
    p = prices or load_prices()
    instance_type = str(getattr(baseline, "instance_type", "") or baseline.get("instance_type", "m7g.large"))
    asg_min = max(1, int(getattr(baseline, "asg_min_capacity", None) or (baseline.get("asg_min_capacity") if isinstance(baseline, dict) else 1) or 1))
    db_engine = str(getattr(baseline, "db_engine", "") or (baseline.get("db_engine") if isinstance(baseline, dict) else "") or "").lower()
    db_cls = str(getattr(baseline, "db_instance_class", "") or (baseline.get("db_instance_class") if isinstance(baseline, dict) else "") or "")

    if instance_type not in p["ec2_hourly"]:
        raise ValueError(f"Unknown EC2 instance_type in canonical price table: {instance_type!r}")
    ec2_hr = float(p["ec2_hourly"][instance_type]) * asg_min

    items: dict[str, float] = {f"ec2_{instance_type}_x{asg_min}": round(ec2_hr, 6)}

    if include_alb:
        alb_hr = float(p["alb"]["hourly"])
        items["alb_base"] = round(alb_hr, 6)

    if db_engine == "dynamodb" or db_cls.lower() in ("on-demand", "none", ""):
        db_hr = 0.0
        storage_hr = 0.0
    elif db_engine.startswith("aurora") and db_cls.lower().startswith("serverless"):
        db_hr = 0.0
        storage_hr = (float(storage_gb) * float(p["rds_aurora"].get("storage_gb_month", 0.10))) / 730.0
    else:
        db_key = f"{db_cls}_hourly"
        if db_key not in p["rds_aurora"]:
            raise ValueError(f"Unknown DB class in canonical price table: {db_key!r}")
        db_hr = float(p["rds_aurora"][db_key])
        storage_hr = (float(storage_gb) * float(p["rds_aurora"].get("storage_gb_month", 0.10))) / 730.0
        items[f"db_{db_cls}"] = round(db_hr, 6)
        if storage_hr > 0:
            items[f"db_storage_{int(storage_gb)}gb"] = round(storage_hr, 6)

    total = sum(items.values())
    return {
        "pricing_source": "config/prices_us_east_1.json",
        "instance_type": instance_type,
        "asg_min_capacity": asg_min,
        "db_engine": db_engine,
        "db_instance_class": db_cls,
        "storage_gb": float(storage_gb),
        "hourly_items_usd": items,
        "monolith_hourly_fixed_cost_usd": round(total, 6),
    }
