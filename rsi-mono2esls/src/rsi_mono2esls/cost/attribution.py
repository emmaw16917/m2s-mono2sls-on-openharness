"""Q3.5 Cross-Component Business-Flow Cost Attribution (Usage-Proportional Shared Resource Split)."""
from __future__ import annotations

from typing import Any


def attribute_business_flow_costs(
    direct_flow_hourly_usd: dict[str, float],
    shared_resources_hourly_usd: dict[str, float],
    shared_resource_usage_by_flow: dict[str, dict[str, float]],
    completed_outcomes_per_hour: dict[str, float],
) -> dict[str, Any]:
    """Attribute total hourly workload cost to business flows and compute cost per completed outcome.

    Enforces §4.5 E4 / Q3.5:
    - Direct metered components (Lambda fan-out invocations, API GW, SQS/SNS/SFN) are summed directly per flow.
    - Shared resources (DB, RDS Proxy by query duration/call share; ALB, NAT by request share) are
      allocated strictly proportionally to measured usage, verifying shares sum to 100% (no double counting).
    """
    flows = sorted(set(direct_flow_hourly_usd) | set(completed_outcomes_per_hour))
    if not flows:
        raise ValueError("At least one business flow is required for Q3.5 cost attribution")

    flow_total_hourly = {f: float(direct_flow_hourly_usd.get(f, 0.0)) for f in flows}
    share_audit: dict[str, dict[str, float]] = {}

    for res_name, res_hourly_cost in shared_resources_hourly_usd.items():
        if res_hourly_cost <= 0:
            continue
        raw_usage = shared_resource_usage_by_flow.get(res_name) or {}
        known_flows_usage = {f: float(raw_usage.get(f, 0.0)) for f in flows}
        if any(v < 0 for v in known_flows_usage.values()):
            raise ValueError(f"Negative usage share on shared resource {res_name!r}")
        total_usage = sum(known_flows_usage.values())
        if total_usage <= 0:
            raise ValueError(
                f"Shared resource {res_name!r} (${res_hourly_cost}/h) has zero measured usage across flows; cannot allocate"
            )

        shares = {f: u / total_usage for f, u in known_flows_usage.items()}
        share_sum = sum(shares.values())
        if abs(share_sum - 1.0) > 1e-6:
            raise AssertionError(f"Q3.5 allocation shares for {res_name!r} sum to {share_sum:.8f} != 1.0")

        share_audit[res_name] = {f: round(s, 6) for f, s in shares.items()}
        for f, s in shares.items():
            flow_total_hourly[f] += res_hourly_cost * s

    expected_total = sum(direct_flow_hourly_usd.values()) + sum(v for v in shared_resources_hourly_usd.values() if v > 0)
    attributed_total = sum(flow_total_hourly.values())
    if abs(attributed_total - expected_total) > 1e-5:
        raise AssertionError(f"Attributed total {attributed_total} != workload total {expected_total}")

    per_outcome: dict[str, float | None] = {}
    for f in flows:
        outcomes_hr = float(completed_outcomes_per_hour.get(f, 0.0))
        per_outcome[f] = round(flow_total_hourly[f] / outcomes_hr, 9) if outcomes_hr > 0 else None

    return {
        "total_hourly_usd": round(attributed_total, 6),
        "flow_hourly_usd": {f: round(v, 6) for f, v in flow_total_hourly.items()},
        "cost_per_outcome_usd": per_outcome,
        "shared_resource_shares": share_audit,
    }
