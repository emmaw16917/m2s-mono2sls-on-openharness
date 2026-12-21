"""k6 open-loop summary parser and per-business-category SLO evaluator (Q3.2, V2-OPT-1, V2-OPT-2)."""
from __future__ import annotations

from typing import Any, Literal

from rsi_mono2esls.schemas import CategoryMetricResult, CategorySloEntry


def classify_dominant_tail_cause(
    p99_ms: float,
    max_allowed_p99_ms: float,
    p99_warm_ms: float | None,
    p99_cold_ms: float | None,
) -> Literal["cold_start", "warm_execution", "mixed", "within_budget"] | None:
    """V2-OPT-1: Attribute tail latency SLO breach to cold_start, warm_execution, or mixed.

    Primary SLO verdict remains strictly on mixed ``p99_ms <= max_allowed_p99_ms``.
    This diagnostic label guides D-local tuning levers and E5 attribution tables.
    """
    if max_allowed_p99_ms <= 0:
        return None
    if p99_ms <= max_allowed_p99_ms:
        return "within_budget"
    if p99_warm_ms is None:
        return None
    if p99_warm_ms <= max_allowed_p99_ms:
        return "cold_start"
    if p99_cold_ms is not None and p99_cold_ms > p99_warm_ms * 1.5 and p99_ms >= p99_warm_ms * 1.2:
        return "mixed"
    return "warm_execution"


def _opt_float(obs: dict[str, Any], *keys: str, digits: int = 3) -> float | None:
    for k in keys:
        if obs.get(k) is not None:
            return round(float(obs[k]), digits)
    return None


def evaluate_k6_categories(
    raw_categories: dict[str, dict[str, Any]],
    slos: list[CategorySloEntry],
    *,
    min_samples_per_category: int | None = None,
) -> tuple[bool, list[CategoryMetricResult]]:
    """Evaluate per-category k6/probe scenario metrics against the point's relative SLO table.

    Primary SLO hard verdict always uses mixed end-to-end ``p99_ms`` (V2-OPT-1).
    Warm/cold diagnostics (``p99_warm_ms``, ``p99_cold_ms``, ``cold_start_rate``, ``dominant_tail_cause``)
    and async canary metrics (``async_completion_p50_s/p95_s/p99_s``, ``async_completion_rate``) are passed through.
    A-OPT-5: When ``insufficient_samples`` is True (or ``count < min_samples_per_category``),
    the category is flagged ``insufficient_samples=True`` instead of auto-failing with ``+inf`` p99.
    """
    slo_by_id = {s.category_id: s for s in slos}
    results: list[CategoryMetricResult] = []
    all_ok = True

    for cid, slo in slo_by_id.items():
        obs = raw_categories.get(cid)
        if obs is None:
            if min_samples_per_category is not None:
                results.append(
                    CategoryMetricResult(
                        category_id=cid,
                        p50_ms=0.0,
                        p95_ms=0.0,
                        p99_ms=0.0,
                        error_rate=0.0,
                        throughput_rps=0.0,
                        slo_passed=True,
                        slo_status="inconclusive",
                        sample_count=0,
                        insufficient_samples=True,
                        slo_ratio=None,
                    )
                )
                continue
            all_ok = False
            results.append(
                CategoryMetricResult(
                    category_id=cid,
                    p50_ms=0.0,
                    p95_ms=0.0,
                    p99_ms=float("inf"),
                    error_rate=1.0,
                    throughput_rps=0.0,
                    slo_passed=False,
                    slo_status="fail",
                    sample_count=0,
                    insufficient_samples=False,
                )
            )
            continue

        cnt_raw = obs.get("count")
        sample_cnt = int(cnt_raw) if cnt_raw is not None else None
        insuff = bool(obs.get("insufficient_samples", False))
        if min_samples_per_category is not None and sample_cnt is not None and sample_cnt < min_samples_per_category:
            insuff = True

        p99 = float(obs.get("p99_ms", 0.0))
        p99_warm = _opt_float(obs, "p99_warm_ms", digits=3)
        p99_cold = _opt_float(obs, "p99_cold_ms", digits=3)
        cold_rate = _opt_float(obs, "cold_start_rate", digits=6)
        err = float(obs.get("error_rate", 0.0))
        async_p50 = _opt_float(obs, "async_completion_p50_s", "async_p50_s", digits=3)
        async_p95 = _opt_float(obs, "async_completion_p95_s", "async_p95_s", digits=3)
        async_val = _opt_float(obs, "async_completion_p99_s", "async_p99_s", digits=3)
        async_rate = _opt_float(obs, "async_completion_rate", digits=6)
        ratio = round(p99 / slo.max_allowed_p99_ms, 4) if slo.max_allowed_p99_ms > 0 else None
        tail_cause = classify_dominant_tail_cause(p99, slo.max_allowed_p99_ms, p99_warm, p99_cold)

        if insuff:
            err_ok = (sample_cnt == 0) or (err < slo.max_error_rate)
            if not err_ok:
                all_ok = False
            results.append(
                CategoryMetricResult(
                    category_id=cid,
                    p50_ms=round(float(obs.get("p50_ms", 0.0)), 3),
                    p95_ms=round(float(obs.get("p95_ms", 0.0)), 3),
                    p99_ms=round(p99, 3),
                    p99_warm_ms=p99_warm,
                    p99_cold_ms=p99_cold,
                    cold_start_rate=cold_rate,
                    dominant_tail_cause=tail_cause,
                    error_rate=round(err, 6),
                    throughput_rps=round(float(obs.get("throughput_rps", 0.0)), 3),
                    async_completion_p50_s=async_p50,
                    async_completion_p95_s=async_p95,
                    async_completion_p99_s=async_val,
                    async_completion_rate=async_rate,
                    slo_passed=err_ok,
                    slo_status="inconclusive" if err_ok else "fail",
                    sample_count=sample_cnt,
                    insufficient_samples=True,
                    slo_ratio=ratio,
                )
            )
            continue

        lat_ok = p99 <= slo.max_allowed_p99_ms
        err_ok = err < slo.max_error_rate
        async_ok = True
        if slo.is_async and slo.max_allowed_async_s is not None and async_val is not None:
            async_ok = async_val <= slo.max_allowed_async_s
        if slo.is_async and async_rate is not None:
            async_ok = async_ok and (async_rate >= float(getattr(slo, "min_async_completion_rate", 0.95)))

        passed = lat_ok and err_ok and async_ok
        if not passed:
            all_ok = False

        results.append(
            CategoryMetricResult(
                category_id=cid,
                p50_ms=round(float(obs.get("p50_ms", 0.0)), 3),
                p95_ms=round(float(obs.get("p95_ms", 0.0)), 3),
                p99_ms=round(p99, 3),
                p99_warm_ms=p99_warm,
                p99_cold_ms=p99_cold,
                cold_start_rate=cold_rate,
                dominant_tail_cause=tail_cause,
                error_rate=round(err, 6),
                throughput_rps=round(float(obs.get("throughput_rps", 0.0)), 3),
                async_completion_p50_s=async_p50,
                async_completion_p95_s=async_p95,
                async_completion_p99_s=async_val,
                async_completion_rate=async_rate,
                slo_passed=passed,
                slo_status="pass" if passed else "fail",
                sample_count=sample_cnt,
                insufficient_samples=False,
                slo_ratio=ratio,
            )
        )

    return all_ok, results


def parse_k6_json_export(summary: dict[str, Any], category_ids: list[str]) -> dict[str, dict[str, float]]:
    """Extract tagged scenario metrics from a k6 `--summary-export` JSON payload."""
    metrics = summary.get("metrics") or {}
    duration_s = float((summary.get("state") or {}).get("testRunDurationMs", 600000)) / 1000.0
    duration_s = max(duration_s, 1.0)
    out: dict[str, dict[str, float]] = {}

    for cid in category_ids:
        dur_key = f"http_req_duration{{category:{cid}}}"
        fail_key = f"http_req_failed{{category:{cid}}}"
        cnt_key = f"http_reqs{{category:{cid}}}"
        async_key = f"async_completion_s{{category:{cid}}}"

        dur = (metrics.get(dur_key) or {}).get("values") or metrics.get(dur_key) or {}
        fail = (metrics.get(fail_key) or {}).get("values") or metrics.get(fail_key) or {}
        cnt = (metrics.get(cnt_key) or {}).get("values") or metrics.get(cnt_key) or {}
        asy = (metrics.get(async_key) or {}).get("values") or metrics.get(async_key) or {}

        count_val = float(cnt.get("count", 0.0))
        rate_val = float(cnt.get("rate", count_val / duration_s))
        entry: dict[str, float] = {
            "p50_ms": float(dur.get("med", dur.get("p(50)", 0.0))),
            "p95_ms": float(dur.get("p(95)", 0.0)),
            "p99_ms": float(dur.get("p(99)", 0.0)),
            "error_rate": float(fail.get("rate", fail.get("value", 0.0))),
            "throughput_rps": rate_val,
        }
        if asy and ("p(99)" in asy or "max" in asy):
            entry["async_p99_s"] = float(asy.get("p(99)", asy.get("max", 0.0)))
        out[cid] = entry

    return out
