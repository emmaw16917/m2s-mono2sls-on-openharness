"""k6 open-loop summary parser and per-business-category SLO evaluator (Q3.2)."""
from __future__ import annotations

from typing import Any

from rsi_mono2esls.schemas import CategoryMetricResult, CategorySloEntry


def evaluate_k6_categories(
    raw_categories: dict[str, dict[str, Any]],
    slos: list[CategorySloEntry],
    *,
    min_samples_per_category: int | None = None,
) -> tuple[bool, list[CategoryMetricResult]]:
    """Evaluate per-category k6 scenario metrics against the point's relative SLO table.

    ``raw_categories`` maps ``category_id`` -> ``{p50_ms, p95_ms, p99_ms, error_rate, throughput_rps, async_p99_s?, count?, insufficient_samples?}``.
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
        err = float(obs.get("error_rate", 0.0))
        async_s = obs.get("async_p99_s")
        async_val = float(async_s) if async_s is not None else None
        ratio = round(p99 / slo.max_allowed_p99_ms, 4) if slo.max_allowed_p99_ms > 0 else None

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
                    error_rate=round(err, 6),
                    throughput_rps=round(float(obs.get("throughput_rps", 0.0)), 3),
                    async_completion_p99_s=round(async_val, 3) if async_val is not None else None,
                    slo_passed=err_ok,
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

        passed = lat_ok and err_ok and async_ok
        if not passed:
            all_ok = False

        results.append(
            CategoryMetricResult(
                category_id=cid,
                p50_ms=round(float(obs.get("p50_ms", 0.0)), 3),
                p95_ms=round(float(obs.get("p95_ms", 0.0)), 3),
                p99_ms=round(p99, 3),
                error_rate=round(err, 6),
                throughput_rps=round(float(obs.get("throughput_rps", 0.0)), 3),
                async_completion_p99_s=round(async_val, 3) if async_val is not None else None,
                slo_passed=passed,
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
