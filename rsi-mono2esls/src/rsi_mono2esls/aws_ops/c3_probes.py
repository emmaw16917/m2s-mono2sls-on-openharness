"""C-OPT-3: Built-in C3 Functional Equivalence Auxiliary Probes.

Replaces ad-hoc per-run agent scripts with deterministic, reusable checks:
  1. API Gateway HTTP API live route parity vs `deployment_manifest.json` (H3)
  2. H7 auth surface isolation (public vs protected endpoints without token)
  3. Zero runtime Lambda errors / throttles / SQS DLQ backlog verification
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable


def _normalize_route_key(method: str, path: str) -> str:
    norm_path = "/" + path.strip().lstrip("/")
    if len(norm_path) > 1 and norm_path.endswith("/"):
        norm_path = norm_path[:-1]
    return f"{method.strip().upper()} {norm_path}"


def verify_apigw_route_parity(
    expected_routes: list[dict[str, str] | str],
    *,
    api_id: str | None = None,
    region: str = "us-east-1",
    live_route_keys: list[str] | None = None,
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Compare live API Gateway v2 route keys against expected manifest routes (H3)."""
    expected_set: set[str] = set()
    for r in expected_routes:
        if isinstance(r, str):
            parts = r.strip().split(None, 1)
            if len(parts) == 2:
                expected_set.add(_normalize_route_key(parts[0], parts[1]))
        elif isinstance(r, dict):
            expected_set.add(_normalize_route_key(str(r.get("method", "GET")), str(r.get("path", "/"))))

    if live_route_keys is not None:
        live_set = {
            _normalize_route_key(*k.split(None, 1)) for k in live_route_keys if len(k.strip().split(None, 1)) == 2
        }
    else:
        if not api_id:
            raise ValueError("Provide api_id or live_route_keys")
        import boto3

        sess = boto_session or boto3.Session(region_name=region)
        apigw = sess.client("apigatewayv2")
        live_set = set()
        next_tok: str | None = None
        while True:
            kwargs: dict[str, Any] = {"ApiId": api_id}
            if next_tok:
                kwargs["NextToken"] = next_tok
            resp = apigw.get_routes(**kwargs)
            for item in resp.get("Items") or []:
                rk = str(item.get("RouteKey") or "").strip()
                parts = rk.split(None, 1)
                if len(parts) == 2:
                    live_set.add(_normalize_route_key(parts[0], parts[1]))
            next_tok = resp.get("NextToken")
            if not next_tok:
                break

    missing = sorted(expected_set - live_set)
    extra = sorted(live_set - expected_set)
    return {
        "passed": (not missing) and (not extra),
        "expected_count": len(expected_set),
        "live_count": len(live_set),
        "missing_routes": missing,
        "extra_routes": extra,
    }


def _default_http_call(method: str, url: str, headers: dict[str, str], timeout_s: float = 10.0) -> tuple[int, str]:
    body = b"{}" if method.upper() in ("POST", "PUT", "PATCH") else None
    hdrs = dict(headers)
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")[:300]
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            txt = ""
        return int(exc.code), txt
    except Exception as exc:
        return 0, str(exc)


def verify_h7_auth_isolation(
    base_url: str,
    public_routes: list[dict[str, str]],
    protected_routes: list[dict[str, str]],
    *,
    http_caller: Callable[[str, str, dict[str, str]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Verify H7 auth parity: unauthenticated requests fail (401/403) on protected routes and do NOT 401/403 on public routes."""
    caller = http_caller or (lambda m, u, h: _default_http_call(m, u, h))
    origin = base_url.rstrip("/")
    failures: list[dict[str, Any]] = []
    checked = 0

    for item in public_routes:
        method = str(item.get("method", "GET")).upper()
        path = "/" + str(item.get("path", "/")).lstrip("/")
        status, body = caller(method, origin + path, {})
        checked += 1
        if status in (0, 401, 403) or status >= 500:
            failures.append(
                {"kind": "public_rejected", "route": f"{method} {path}", "status": status, "body_preview": body}
            )

    for item in protected_routes:
        method = str(item.get("method", "GET")).upper()
        path = "/" + str(item.get("path", "/")).lstrip("/")
        status, body = caller(method, origin + path, {})
        checked += 1
        if status not in (401, 403):
            failures.append(
                {"kind": "protected_exposed", "route": f"{method} {path}", "status": status, "body_preview": body}
            )

    return {
        "passed": len(failures) == 0,
        "checked_routes": checked,
        "public_count": len(public_routes),
        "protected_count": len(protected_routes),
        "failures": failures,
    }


def verify_zero_runtime_errors(
    function_names: list[str],
    dlq_urls: list[str] | None = None,
    *,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    metrics_override: dict[str, Any] | None = None,
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Verify 0 Lambda Errors, 0 Throttles, and 0 visible/in-flight SQS DLQ messages after C3."""
    if metrics_override is not None:
        errors = int(metrics_override.get("lambda_errors", 0))
        throttles = int(metrics_override.get("lambda_throttles", 0))
        dlq_msgs = int(metrics_override.get("dlq_messages", 0))
        return {
            "passed": errors == 0 and throttles == 0 and dlq_msgs == 0,
            "lambda_errors": errors,
            "lambda_throttles": throttles,
            "dlq_messages": dlq_msgs,
        }

    import boto3

    sess = boto_session or boto3.Session(region_name=region)
    cw = sess.client("cloudwatch")
    sqs = sess.client("sqs")
    end_t = datetime.now(timezone.utc)
    start_t = end_t - timedelta(minutes=max(2, lookback_minutes))

    total_errors = 0
    total_throttles = 0
    for fn in function_names:
        for metric_name in ("Errors", "Throttles"):
            resp = cw.get_metric_statistics(
                Namespace="AWS/Lambda",
                MetricName=metric_name,
                Dimensions=[{"Name": "FunctionName", "Value": fn}],
                StartTime=start_t,
                EndTime=end_t,
                Period=60,
                Statistics=["Sum"],
            )
            val = int(sum(float(d.get("Sum", 0.0)) for d in (resp.get("Datapoints") or [])))
            if metric_name == "Errors":
                total_errors += val
            else:
                total_throttles += val

    total_dlq = 0
    for url in (dlq_urls or []):
        attrs = sqs.get_queue_attributes(
            QueueUrl=url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        ).get("Attributes") or {}
        total_dlq += int(attrs.get("ApproximateNumberOfMessages", 0)) + int(
            attrs.get("ApproximateNumberOfMessagesNotVisible", 0)
        )

    return {
        "passed": total_errors == 0 and total_throttles == 0 and total_dlq == 0,
        "lambda_errors": total_errors,
        "lambda_throttles": total_throttles,
        "dlq_messages": total_dlq,
    }
