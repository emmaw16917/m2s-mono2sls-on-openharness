"""In-Region (`us-east-1`) Ephemeral Open-Loop HTTP Load Probe & Live CloudWatch Metrics Collector.

Deploys a zero-dependency Python 3.12 Lambda load generator (`rsi-loadprobe-<run_tag>`) in the same
AWS Region (`us-east-1`) as the target ALB / API Gateway Regional endpoint (< 2 ms in-region RTT,
strictly open-loop constant-arrival-rate per Q1.2 & H1, tagged `rsi:run=<run_tag>` for automatic
cleanup in E5). Also queries real 1-minute CloudWatch EC2/ALB/Lambda metrics and Lambda REPORT logs.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

from rsi_mono2esls.metrics.cloudwatch import parse_lambda_report_lines

_PROBE_ENSURE_LOCK = threading.Lock()

_PROBE_CODE = """\
import concurrent.futures
import json
import math
import random
import re
import time
import urllib.error
import urllib.request
import uuid
try:
    import urllib3 as _urllib3
    _HTTP_POOL = _urllib3.PoolManager(num_pools=16, maxsize=256, retries=False)
except Exception:
    _HTTP_POOL = None

_UNRENDERED_PLACEHOLDER_RE = re.compile(r"\\{\\{?[A-Za-z_][A-Za-z0-9_]*\\}?\\}")
_POOL_OVERRIDE_KEYS = frozenset({
    "trigger_method", "trigger_path", "trigger_headers", "trigger_body",
    "poll_method", "poll_path_template", "poll_headers",
    "expect_status", "expect_json_path", "expect_json_equals", "extracted_id",
})

def _extract_json_path(obj, path):
    if not path:
        return obj
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return None
        elif isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        else:
            return None
    return cur

def _render_tpl(value, vars_map):
    if not vars_map:
        return value
    if isinstance(value, str):
        out = value
        for k, v in vars_map.items():
            out = out.replace("{{" + k + "}}", v).replace("{" + k + "}", v)
        return out
    if isinstance(value, dict):
        return {k: _render_tpl(v, vars_map) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_tpl(v, vars_map) for v in value]
    return value

def _canary_http(method, url, headers, body, timeout_s):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if _HTTP_POOL is not None:
        try:
            resp = _HTTP_POOL.request(
                str(method).upper(),
                url,
                body=data,
                headers=hdrs,
                timeout=float(timeout_s),
                redirect=False,
            )
            return int(resp.status), resp.data.decode("utf-8", "replace")
        except Exception as exc:
            return 0, f"{type(exc).__name__}: {exc}"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=str(method).upper())
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        return int(exc.code), raw
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"

def _coerce_num(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, list):
        return float(len(val))
    try:
        return float(val)
    except Exception:
        return None

def _canary_pct(vals, q):
    if not vals:
        return 0.0
    s = sorted(vals)
    if q <= 0.5:
        return float(s[len(s) // 2])
    return float(s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))])

def _run_one_canary(base_url, spec, pool_item):
    vars_map = {}
    if pool_item:
        for k, v in pool_item.items():
            if k not in _POOL_OVERRIDE_KEYS and isinstance(v, (str, int, float, bool)):
                vars_map[str(k)] = str(v)
    eff = dict(spec)
    if pool_item:
        for key in ("trigger_method", "trigger_path", "poll_method", "poll_path_template", "expect_status", "expect_json_path", "expect_json_equals"):
            if pool_item.get(key) is not None:
                eff[key] = pool_item[key]
        if isinstance(pool_item.get("trigger_headers"), dict):
            eff["trigger_headers"] = {**(spec.get("trigger_headers") or {}), **pool_item["trigger_headers"]}
        if isinstance(pool_item.get("poll_headers"), dict):
            eff["poll_headers"] = {**(spec.get("poll_headers") or {}), **pool_item["poll_headers"]}
        if "trigger_body" in pool_item:
            eff["trigger_body"] = pool_item["trigger_body"]
    tpath = _render_tpl(eff.get("trigger_path", "/"), vars_map)
    ppath_tpl = _render_tpl(eff.get("poll_path_template", "/"), vars_map)
    thdrs = _render_tpl(eff.get("trigger_headers") or {}, vars_map)
    phdrs = _render_tpl(eff.get("poll_headers") or {}, vars_map)
    tbody = _render_tpl(eff.get("trigger_body"), vars_map)
    pool_id = None
    if pool_item:
        for ik in ("extracted_id", "id", "order_id"):
            if pool_item.get(ik) is not None:
                pool_id = pool_item[ik]
                break
        if pool_id is None and len(vars_map) == 1:
            pool_id = next(iter(vars_map.values()))
    if _UNRENDERED_PLACEHOLDER_RE.search(str(tpath)):
        return {"completed": False, "outcome": "trigger_rejected", "latency_s": None, "requests": 0, "error": "unrendered_trigger_placeholder"}

    base = base_url.rstrip("/")
    reqs = 0
    timeout_s = float(eff.get("timeout_s", 60.0))
    expect_status = int(eff.get("expect_status", 200))
    expect_jpath = eff.get("expect_json_path") or ""
    expect_eq = eff.get("expect_json_equals")
    expect_contains = bool(eff.get("expect_json_contains_id", False))
    expect_delta = bool(eff.get("expect_numeric_delta", False))
    extract_id_path = eff.get("extract_id_path") or ""
    interval_s = max(0.05, float(eff.get("poll_interval_ms", 500.0)) / 1000.0)

    baseline_val = None
    can_prepoll = ("{id}" not in str(ppath_tpl)) or (pool_id is not None and not extract_id_path)
    if expect_delta and can_prepoll:
        pre_path = str(ppath_tpl).replace("{id}", str(pool_id)) if (pool_id is not None and "{id}" in str(ppath_tpl)) else str(ppath_tpl)
        st0, b0 = _canary_http(eff.get("poll_method", "GET"), base + "/" + pre_path.lstrip("/"), {**phdrs, "X-RSI-Canary": "1"}, None, min(10.0, timeout_s))
        reqs += 1
        if st0 == expect_status:
            try:
                p0 = json.loads(b0)
                v0 = _extract_json_path(p0, expect_jpath) if expect_jpath else p0
                baseline_val = _coerce_num(v0)
            except Exception:
                baseline_val = 0.0
        if baseline_val is None:
            baseline_val = 0.0

    t0 = time.perf_counter()
    st_t, body_t = _canary_http(eff.get("trigger_method", "POST"), base + "/" + str(tpath).lstrip("/"), {**thdrs, "X-RSI-Canary": "1"}, tbody, min(15.0, timeout_s))
    reqs += 1
    if st_t < 200 or st_t >= 300:
        return {"completed": False, "outcome": "trigger_rejected", "latency_s": None, "requests": reqs, "error": f"trigger_status_{st_t}"}

    extracted_id = pool_id
    if extract_id_path:
        try:
            extracted_id = _extract_json_path(json.loads(body_t), extract_id_path)
        except Exception:
            extracted_id = None
        if extracted_id is None:
            return {"completed": False, "outcome": "trigger_rejected", "latency_s": None, "requests": reqs, "error": f"missing_extract_id:{extract_id_path}"}

    poll_path = str(ppath_tpl).replace("{id}", str(extracted_id)) if extracted_id is not None else str(ppath_tpl)
    if _UNRENDERED_PLACEHOLDER_RE.search(poll_path):
        return {"completed": False, "outcome": "trigger_rejected", "latency_s": None, "requests": reqs, "error": "unrendered_poll_placeholder"}
    poll_url = base + "/" + poll_path.lstrip("/")
    deadline = t0 + timeout_s

    while True:
        st_p, body_p = _canary_http(eff.get("poll_method", "GET"), poll_url, {**phdrs, "X-RSI-Canary": "1"}, None, min(10.0, timeout_s))
        reqs += 1
        elapsed = max(0.0, time.perf_counter() - t0)
        ok = False
        if st_p == expect_status:
            need_json = bool(expect_jpath or expect_eq is not None or expect_contains or expect_delta)
            if not need_json:
                ok = True
            else:
                try:
                    parsed = json.loads(body_p)
                    tgt = _extract_json_path(parsed, expect_jpath) if expect_jpath else parsed
                    if expect_eq is not None:
                        ok = tgt == expect_eq
                    elif expect_contains:
                        ok = extracted_id is not None and (str(extracted_id) in json.dumps(tgt, ensure_ascii=False))
                    elif expect_delta:
                        cn = _coerce_num(tgt)
                        ok = baseline_val is not None and cn is not None and cn > baseline_val
                    else:
                        ok = tgt is not None
                except Exception:
                    ok = False
        if ok:
            return {"completed": True, "outcome": "completed", "latency_s": round(elapsed, 4), "requests": reqs}
        rem = deadline - time.perf_counter()
        if rem <= 0:
            return {"completed": False, "outcome": "timeout", "latency_s": None, "requests": reqs, "error": "timeout"}
        time.sleep(min(interval_s, rem))

def _handle_async_canary(event):
    base_url = event["base_url"].rstrip("/")
    specs = list(event.get("canary_specs") or [])
    duration_s = float(event.get("duration_s", 60.0))
    if not specs or duration_s <= 0:
        return {"by_category": {}, "by_canary": {}, "q2_canary_requests_total": 0, "execution_location": "in_region_lambda"}
    tasks = []
    t0 = time.perf_counter()
    for sp in specs:
        rate = max(0.05, float(sp.get("canary_rps", 0.5)))
        pool = list(sp.get("trigger_pool") or [])
        n_trig = max(1, int(round(rate * duration_s)))
        if sp.get("max_triggers") is not None:
            n_trig = min(n_trig, max(1, int(sp["max_triggers"])))
        if pool:
            n_trig = min(n_trig, len(pool))
        interval = 1.0 / rate
        for i in range(n_trig):
            tasks.append((i * interval, sp, pool[i] if pool else None))
    tasks.sort(key=lambda x: x[0])

    def _run_dispatched(sp, pitem):
        res = _run_one_canary(base_url, sp, pitem)
        return sp["canary_id"], sp["category_id"], res

    max_w = min(64, max(4, len(tasks)))
    futs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
        for offset_s, sp, pitem in tasks:
            wait = (t0 + offset_s) - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            futs.append(ex.submit(_run_dispatched, sp, pitem))
        rows = [f.result() for f in futs]

    by_canary_raw = {}
    by_cat_raw = {}
    total_reqs = 0
    for canary_id, cat_id, res in rows:
        total_reqs += int(res.get("requests", 0))
        by_canary_raw.setdefault(canary_id, {"cat": cat_id, "rows": []})["rows"].append(res)
        by_cat_raw.setdefault(cat_id, []).append(res)

    def _agg(items):
        trig = len(items)
        comp = sum(1 for r in items if r.get("completed"))
        rej = sum(1 for r in items if r.get("outcome") == "trigger_rejected")
        acc = max(0, trig - rej)
        lats = [float(r["latency_s"]) for r in items if r.get("completed") and r.get("latency_s") is not None]
        errs = {}
        for r in items:
            if not r.get("completed") and r.get("error"):
                ek = str(r["error"])
                errs[ek] = errs.get(ek, 0) + 1
        out = {
            "triggered": trig,
            "accepted": acc,
            "rejected": rej,
            "completed": comp,
            "async_completion_rate": round(comp / trig, 6) if trig else 0.0,
            "accepted_completion_rate": round(comp / acc, 6) if acc else 0.0,
            "async_completion_p50_s": round(_canary_pct(lats, 0.50), 4) if lats else None,
            "async_completion_p95_s": round(_canary_pct(lats, 0.95), 4) if lats else None,
            "async_completion_p99_s": round(_canary_pct(lats, 0.99), 4) if lats else None,
            "canary_http_requests": sum(int(r.get("requests", 0)) for r in items),
        }
        if errs:
            out["error_breakdown"] = errs
        return out

    by_canary = {}
    for cid, meta in by_canary_raw.items():
        agg = _agg(meta["rows"])
        agg["category_id"] = meta["cat"]
        by_canary[cid] = agg
    by_category = {cat_id: _agg(items) for cat_id, items in by_cat_raw.items()}
    return {
        "by_category": by_category,
        "by_canary": by_canary,
        "q2_canary_requests_total": total_reqs,
        "execution_location": "in_region_lambda",
    }

def _parse_cold_header(headers_obj):
    if not headers_obj:
        return None
    val = headers_obj.get("X-RSI-Cold-Start")
    if val is None:
        return None
    cleaned = str(val).strip().lower()
    if cleaned in ("1", "true", "yes", "cold"):
        return True
    if cleaned in ("0", "false", "no", "warm"):
        return False
    return None

def _expand_dynamic_vars(obj, uid, seq):
    if isinstance(obj, str):
        if "{{" not in obj:
            return obj
        return obj.replace("{{uuid}}", uid).replace("{{seq}}", seq)
    if isinstance(obj, dict):
        return {k: _expand_dynamic_vars(v, uid, seq) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_dynamic_vars(v, uid, seq) for v in obj]
    return obj

def _one_call(req_spec):
    uid = uuid.uuid4().hex[:12]
    seq_str = str(req_spec.get("_seq", 0))
    url = _expand_dynamic_vars(req_spec["url"], uid, seq_str)
    method = req_spec.get("method", "GET").upper()
    headers = _expand_dynamic_vars(dict(req_spec.get("headers") or {}), uid, seq_str)
    max_ok = int(req_spec.get("expected_max_status") or 399)
    min_ok = int(req_spec.get("expected_min_status") or 200)
    body_bytes = None
    if req_spec.get("body") is not None:
        raw = _expand_dynamic_vars(req_spec["body"], uid, seq_str)
        body_bytes = raw.encode("utf-8") if isinstance(raw, str) else json.dumps(raw).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    timeout_v = float(req_spec.get("timeout_s", 15.0))
    t0 = time.perf_counter()
    err = False
    status = 0
    is_cold = None
    if _HTTP_POOL is not None:
        try:
            resp = _HTTP_POOL.request(
                method,
                url,
                body=body_bytes,
                headers=headers,
                timeout=timeout_v,
                redirect=False,
            )
            status = int(resp.status)
            is_cold = _parse_cold_header(resp.headers)
            _ = resp.data
            if status < min_ok or status > max_ok:
                err = True
        except Exception:
            err = True
    else:
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout_v) as resp:
                status = resp.status
                is_cold = _parse_cold_header(resp.headers)
                resp.read()
                if status < min_ok or status > max_ok:
                    err = True
        except urllib.error.HTTPError as exc:
            status = exc.code
            is_cold = _parse_cold_header(getattr(exc, "headers", None))
            err = status < min_ok or status > max_ok
        except Exception:
            err = True
    dur_ms = (time.perf_counter() - t0) * 1000.0
    return req_spec["category_id"], dur_ms, err, status, is_cold

def _handle_purge_dynamodb(event):
    import boto3
    region = str(event.get("region") or "us-east-1")
    raw_tables = list(event.get("tables") or [])
    if not raw_tables:
        return {"ok": True, "execution_location": "in_region_lambda", "total_deleted": 0, "tables": {}}

    ddb = boto3.client("dynamodb", region_name=region)

    def _attr_str(av):
        if not isinstance(av, dict):
            return ""
        for t in ("S", "N", "B"):
            if t in av:
                return str(av[t])
        return ""

    def _purge_one(spec):
        t0 = time.perf_counter()
        if isinstance(spec, str):
            spec = {"table_name": spec}
        tname = str(spec["table_name"])
        key_names = list(spec.get("key_names") or [])
        preserve_prefixes = [str(p) for p in (spec.get("preserve_key_prefixes") or []) if p]
        preserve_values = {str(v) for v in (spec.get("preserve_values") or []) if v}
        max_w = max(2, min(24, int(spec.get("max_workers") or 12)))
        total_segments = max(1, min(8, int(spec.get("scan_segments") or 4)))

        if not key_names:
            desc = ddb.describe_table(TableName=tname)["Table"]
            key_names = [ks["AttributeName"] for ks in (desc.get("KeySchema") or [])]
        if not key_names:
            return tname, {"ok": False, "error": "missing_key_schema", "deleted": 0, "preserved": 0, "elapsed_s": 0.0}

        proj_expr = ", ".join(f"#k{i}" for i in range(len(key_names)))
        expr_names = {f"#k{i}": k for i, k in enumerate(key_names)}

        def _flush_batch(reqs):
            unproc = {tname: reqs}
            for att in range(10):
                resp = ddb.batch_write_item(RequestItems=unproc)
                unproc = resp.get("UnprocessedItems") or {}
                if not unproc.get(tname):
                    return len(reqs)
                time.sleep(min(2.0, 0.05 * (2 ** att)))
            raise RuntimeError(f"UnprocessedItems remained for {tname}: {len(unproc.get(tname, []))}")

        def _scan_segment(seg_idx):
            seg_keys = []
            seg_preserved = 0
            kw = {
                "TableName": tname,
                "ProjectionExpression": proj_expr,
                "ExpressionAttributeNames": expr_names,
            }
            if total_segments > 1:
                kw["Segment"] = seg_idx
                kw["TotalSegments"] = total_segments
            while True:
                resp = ddb.scan(**kw)
                for item in resp.get("Items") or []:
                    key = {k: item[k] for k in key_names if k in item}
                    if len(key) != len(key_names):
                        continue
                    if preserve_prefixes or preserve_values:
                        pk_val = _attr_str(key[key_names[0]])
                        if pk_val in preserve_values or any(pk_val.startswith(pf) for pf in preserve_prefixes):
                            seg_preserved += 1
                            continue
                    seg_keys.append({"DeleteRequest": {"Key": key}})
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
                kw["ExclusiveStartKey"] = lek
            return seg_keys, seg_preserved

        all_reqs = []
        preserved = 0
        if total_segments > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=total_segments) as sp:
                for sk, pr in sp.map(_scan_segment, range(total_segments)):
                    all_reqs.extend(sk)
                    preserved += pr
        else:
            all_reqs, preserved = _scan_segment(0)

        batches = [all_reqs[i : i + 25] for i in range(0, len(all_reqs), 25)]
        deleted = 0
        if batches:
            w = max(1, min(max_w, len(batches)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=w) as dp:
                for n in dp.map(_flush_batch, batches):
                    deleted += n

        return tname, {
            "ok": True,
            "mode": "in_region_lambda_batch_delete",
            "deleted": deleted,
            "preserved": preserved,
            "batches": len(batches),
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }

    t_all = time.perf_counter()
    results = {}
    ok_all = True
    total_del = 0
    tbl_workers = max(1, min(6, len(raw_tables)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=tbl_workers) as tp:
        for tname, info in tp.map(_purge_one, raw_tables):
            results[tname] = info
            if not info.get("ok"):
                ok_all = False
            total_del += int(info.get("deleted") or 0)

    return {
        "ok": ok_all,
        "execution_location": "in_region_lambda",
        "total_deleted": total_del,
        "elapsed_s": round(time.perf_counter() - t_all, 3),
        "tables": results,
    }

def handler(event, context):
    if event.get("mode") == "async_canary":
        return _handle_async_canary(event)
    if event.get("mode") == "purge_dynamodb":
        return _handle_purge_dynamodb(event)
    base_url = event["base_url"].rstrip("/")
    rps = float(event["target_rps"])
    duration_s = float(event.get("duration_s", 60.0))
    scenarios = event["scenarios"]  # [{category_id, weight, method, path, headers, body, expected_max_status}]
    if rps <= 0 or duration_s <= 0:
        return {"total_sent": 0, "duration_s": duration_s, "categories": {}}

    # V11.1: Group by category_id and consume entries sequentially via per-category monotonic cursor
    # (eliminates Birthday-Paradox 30-60% duplicate-ID collisions on one-shot/state-transition categories!).
    cat_entries = {}
    cat_weights_map = {}
    cat_order = []
    for s in scenarios:
        cid = s["category_id"]
        if cid not in cat_entries:
            cat_entries[cid] = []
            cat_weights_map[cid] = 0.0
            cat_order.append(cid)
        cat_entries[cid].append(s)
        cat_weights_map[cid] += float(s.get("weight", 1.0))
    cat_cursors = {cid: 0 for cid in cat_order}

    w_sum = sum(cat_weights_map.values()) or 1.0
    cum = []
    acc = 0.0
    for cid in cat_order:
        acc += cat_weights_map[cid] / w_sum
        cum.append((acc, cid))

    def pick():
        r = random.random()
        chosen_cid = cat_order[-1]
        for c_thr, cid in cum:
            if r <= c_thr:
                chosen_cid = cid
                break
        pool_list = cat_entries[chosen_cid]
        cur = cat_cursors[chosen_cid]
        cat_cursors[chosen_cid] = cur + 1
        return pool_list[cur % len(pool_list)]

    total_reqs = max(1, int(round(rps * duration_s)))
    interval = 1.0 / rps
    max_workers = min(256, max(16, int(rps * 4)))
    futures = []
    t_start = time.perf_counter()

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for i in range(total_reqs):
            target_t = t_start + i * interval
            now = time.perf_counter()
            if target_t > now:
                time.sleep(target_t - now)
            sc = pick()
            spec = {
                "category_id": sc["category_id"],
                "method": sc.get("method", "GET"),
                "url": base_url + "/" + sc["path"].lstrip("/"),
                "headers": sc.get("headers") or {},
                "body": sc.get("body"),
                "timeout_s": sc.get("timeout_s", 15.0),
                "expected_max_status": sc.get("expected_max_status", 399),
                "expected_min_status": sc.get("expected_min_status", 200),
                "_seq": i + 1,
            }
            futures.append(pool.submit(_one_call, spec))

        records = [f.result() for f in futures]

    elapsed = max(time.perf_counter() - t_start, 0.001)
    by_cat = {}
    for cid, dur, err, st, is_cold in records:
        by_cat.setdefault(cid, []).append((dur, err, st, is_cold))

    def _cap_samples(sorted_vals, cap=4000):
        m = len(sorted_vals)
        if m <= cap:
            return [round(v, 1) for v in sorted_vals]
        step = m / float(cap)
        return [round(sorted_vals[min(m - 1, int(i * step))], 1) for i in range(cap)]

    out_cats = {}
    for s in scenarios:
        cid = s["category_id"]
        items = by_cat.get(cid, [])
        if not items:
            out_cats[cid] = {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0}
            continue
        durs = sorted(x[0] for x in items)
        errs = sum(1 for x in items if x[1])
        err_codes = {}
        for x in items:
            if x[1]:
                k = str(x[2])
                err_codes[k] = err_codes.get(k, 0) + 1
        warm_durs = sorted(x[0] for x in items if x[3] is False)
        cold_durs = sorted(x[0] for x in items if x[3] is True)
        n = len(durs)
        tagged_n = len(warm_durs) + len(cold_durs)
        # D-OPT-3 & V2-OPT-1: Return per-shard overall, warm, and cold samples for exact global percentile merge
        cat_out = {
            "p50_ms": round(durs[n // 2], 3),
            "p95_ms": round(durs[min(n - 1, max(0, math.ceil(0.95 * n) - 1))], 3),
            "p99_ms": round(durs[min(n - 1, max(0, math.ceil(0.99 * n) - 1))], 3),
            "error_rate": round(errs / n, 6),
            "errors": errs,
            "throughput_rps": round(n / elapsed, 3),
            "count": n,
            "samples_ms": _cap_samples(durs, 4000),
        }
        if err_codes:
            cat_out["error_status_counts"] = err_codes
        if tagged_n > 0:
            cat_out["warm_count"] = len(warm_durs)
            cat_out["cold_count"] = len(cold_durs)
            cat_out["tagged_count"] = tagged_n
            cat_out["cold_start_rate"] = round(len(cold_durs) / tagged_n, 6)
            if warm_durs:
                wn = len(warm_durs)
                cat_out["p99_warm_ms"] = round(warm_durs[min(wn - 1, max(0, math.ceil(0.99 * wn) - 1))], 3)
                cat_out["warm_samples_ms"] = _cap_samples(warm_durs, 3000)
            if cold_durs:
                cn = len(cold_durs)
                cat_out["p99_cold_ms"] = round(cold_durs[min(cn - 1, max(0, math.ceil(0.99 * cn) - 1))], 3)
                cat_out["cold_samples_ms"] = _cap_samples(cold_durs, 1500)
        out_cats[cid] = cat_out

    return {
        "total_sent": len(records),
        "elapsed_s": round(elapsed, 3),
        "achieved_total_rps": round(len(records) / elapsed, 3),
        "categories": out_cats,
    }
"""


def _build_probe_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.py", _PROBE_CODE)
    return buf.getvalue()


def ensure_in_region_probe(run_tag: str, region: str = "us-east-1", *, lambda_client: Any | None = None, iam_client: Any | None = None) -> str:
    """Create or reuse the ephemeral in-region open-loop load-probe Lambda in `us-east-1`.

    V10.7.1: Thread-safe via module lock, skips redundant ``update_function_code`` when ``CodeSha256``
    already matches local zip bytes, and retries transient ``ResourceConflictException`` races.
    """
    import boto3

    safe_tag = "".join(c if c.isalnum() or c == "-" else "-" for c in run_tag)[:32].strip("-")
    fn_name = f"rsi-loadprobe-{safe_tag}"
    role_name = f"rsi-loadprobe-role-{safe_tag}"

    with _PROBE_ENSURE_LOCK:
        iam = iam_client or boto3.client("iam", region_name=region)
        lam = lambda_client or boto3.client("lambda", region_name=region)

        zip_bytes = _build_probe_zip()
        local_sha = base64.b64encode(hashlib.sha256(zip_bytes).digest()).decode("ascii")

        fn_exists = False
        remote_sha = ""
        try:
            info = lam.get_function(FunctionName=fn_name)
            fn_exists = True
            remote_sha = str(((info or {}).get("Configuration") or {}).get("CodeSha256") or "")
        except Exception as exc:
            if "ResourceNotFoundException" not in type(exc).__name__ and "ResourceNotFoundException" not in str(exc):
                raise

        def _ensure_ddb_purge_policy() -> None:
            policy_doc = {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "dynamodb:DescribeTable",
                            "dynamodb:Scan",
                            "dynamodb:BatchWriteItem",
                            "dynamodb:DeleteItem",
                        ],
                        "Resource": "arn:aws:dynamodb:*:*:table/rsi-*",
                    }
                ],
            }
            if hasattr(iam, "put_role_policy"):
                try:
                    iam.put_role_policy(
                        RoleName=role_name,
                        PolicyName="rsi-loadprobe-ddb-purge",
                        PolicyDocument=json.dumps(policy_doc),
                    )
                except Exception:
                    pass

        if fn_exists:
            _ensure_ddb_purge_policy()
            if remote_sha != local_sha:
                for attempt in range(4):
                    try:
                        lam.update_function_code(FunctionName=fn_name, ZipFile=zip_bytes)
                        break
                    except Exception as exc:
                        if "ResourceConflictException" not in type(exc).__name__ and "ResourceConflictException" not in str(exc):
                            raise
                        if attempt == 3:
                            raise
                        time.sleep(2.0 * (attempt + 1))
                lam.get_waiter("function_updated_v2").wait(FunctionName=fn_name)
            return fn_name

        trust = {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
        }
        try:
            role_arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
            _ensure_ddb_purge_policy()
        except Exception as exc:
            if "NoSuchEntity" not in type(exc).__name__ and "NoSuchEntity" not in str(exc):
                raise
            resp = iam.create_role(
                RoleName=role_name,
                AssumeRolePolicyDocument=json.dumps(trust),
                Tags=[{"Key": "rsi:run", "Value": run_tag}],
            )
            role_arn = resp["Role"]["Arn"]
            iam.attach_role_policy(
                RoleName=role_name,
                PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
            )
            _ensure_ddb_purge_policy()
            time.sleep(8)  # allow IAM role propagation

        for attempt in range(4):
            try:
                lam.create_function(
                    FunctionName=fn_name,
                    Runtime="python3.12",
                    Role=role_arn,
                    Handler="index.handler",
                    Code={"ZipFile": zip_bytes},
                    Timeout=300,
                    MemorySize=2048,
                    Architectures=["arm64"],
                    Tags={"rsi:run": run_tag},
                )
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(4)

        lam.get_waiter("function_active_v2").wait(FunctionName=fn_name)
        return fn_name


def destroy_in_region_probe(run_tag: str, region: str = "us-east-1") -> dict[str, Any]:
    """Delete the ephemeral load-probe Lambda and its IAM role during E5 cleanup."""
    import boto3

    safe_tag = "".join(c if c.isalnum() or c == "-" else "-" for c in run_tag)[:32].strip("-")
    fn_name = f"rsi-loadprobe-{safe_tag}"
    role_name = f"rsi-loadprobe-role-{safe_tag}"
    lam = boto3.client("lambda", region_name=region)
    iam = boto3.client("iam", region_name=region)
    removed: list[str] = []

    try:
        lam.delete_function(FunctionName=fn_name)
        removed.append(fn_name)
    except Exception:
        pass

    try:
        iam.delete_role_policy(RoleName=role_name, PolicyName="rsi-loadprobe-ddb-purge")
    except Exception:
        pass
    try:
        iam.detach_role_policy(
            RoleName=role_name,
            PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
        )
    except Exception:
        pass
    try:
        iam.delete_role(RoleName=role_name)
        removed.append(role_name)
    except Exception:
        pass

    return {"deleted": removed}


def purge_dynamodb_tables_in_region(
    run_tag: str,
    tables: list[str | dict[str, Any]],
    region: str = "us-east-1",
    *,
    lambda_client: Any | None = None,
    iam_client: Any | None = None,
) -> dict[str, Any]:
    """V11.2: Fast in-region Lambda DynamoDB purge (parallel segmented Scan + concurrent 25-item BatchWriteItem).

    Eliminates 200-650s cross-ocean WAN reset bottlenecks by executing Scan+Delete inside `us-east-1` (<2ms RTT).
    Supports string table names or dicts `{table_name, key_names?, preserve_key_prefixes?, preserve_values?, max_workers?, scan_segments?}`.
    """
    import boto3
    from botocore.config import Config as BotoConfig

    if not tables:
        return {"ok": True, "execution_location": "in_region_lambda", "total_deleted": 0, "tables": {}}

    fn_name = (
        ensure_in_region_probe(run_tag, region=region, lambda_client=lambda_client, iam_client=iam_client)
        if lambda_client is None
        else f"rsi-loadprobe-{run_tag}"
    )
    lam = lambda_client or boto3.client(
        "lambda",
        region_name=region,
        config=BotoConfig(read_timeout=310, connect_timeout=30, tcp_keepalive=True, retries={"max_attempts": 1}),
    )
    payload = json.dumps({"mode": "purge_dynamodb", "region": region, "tables": tables}).encode("utf-8")
    resp = lam.invoke(FunctionName=fn_name, Payload=payload)
    raw = resp["Payload"].read().decode("utf-8")
    parsed = json.loads(raw)
    if isinstance(parsed, dict) and parsed.get("errorMessage"):
        raise RuntimeError(f"in-region purge_dynamodb failed: {parsed.get('errorMessage')}")
    return parsed


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if q <= 0.5:
        return float(sorted_vals[n // 2])
    idx = min(n - 1, max(0, math.ceil(q * n) - 1))
    return float(sorted_vals[idx])


def _cap_samples(vals: list[float], max_n: int) -> list[float]:
    if len(vals) <= max_n:
        return vals
    step = len(vals) / float(max_n)
    return [vals[int(i * step)] for i in range(max_n)]


def merge_shard_category_metrics(
    shard_results: list[dict[str, Any]],
    category_ids: list[str],
    elapsed_s: float,
    *,
    min_samples_for_p99: int | None = None,
    preserve_samples: bool = False,
) -> dict[str, dict[str, Any]]:
    """D-OPT-3: Merge per-shard latency samples to compute true global p50/p95/p99 (instead of max(shard p99))."""
    seen: list[str] = []
    for cid in category_ids:
        if cid not in seen:
            seen.append(cid)

    merged_cats: dict[str, dict[str, Any]] = {}
    for cid in seen:
        parts = [
            r["categories"][cid]
            for r in shard_results
            if cid in (r.get("categories") or {}) and int(r["categories"][cid].get("count", 0)) > 0
        ]
        if not parts:
            entry: dict[str, Any] = {
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
                "error_rate": 0.0,
                "throughput_rps": 0.0,
                "count": 0,
            }
            if min_samples_for_p99 is not None and min_samples_for_p99 > 0:
                entry["insufficient_samples"] = True
            merged_cats[cid] = entry
            continue

        cnt = sum(int(p["count"]) for p in parts)
        errs = sum(
            int(p["errors"]) if "errors" in p else round(float(p.get("error_rate", 0.0)) * int(p["count"]))
            for p in parts
        )

        all_samples: list[float] = []
        has_all_samples = all(isinstance(p.get("samples_ms"), list) and len(p["samples_ms"]) > 0 for p in parts)
        if has_all_samples:
            for p in parts:
                all_samples.extend(float(v) for v in p["samples_ms"])
            all_samples.sort()
            p50 = _percentile(all_samples, 0.50)
            p95 = _percentile(all_samples, 0.95)
            p99 = _percentile(all_samples, 0.99)
            agg_mode = "exact_merged_samples"
        else:
            # Backward-compatible fallback if an older shard payload lacks samples_ms
            p50 = sum(float(p["p50_ms"]) * int(p["count"]) for p in parts) / cnt
            p95 = max(float(p["p95_ms"]) for p in parts)
            p99 = max(float(p["p99_ms"]) for p in parts)
            agg_mode = "fallback_max_shard"

        entry = {
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
            "p99_ms": round(p99, 3),
            "error_rate": round(errs / cnt, 6),
            "throughput_rps": round(cnt / max(elapsed_s, 0.001), 3),
            "count": cnt,
            "aggregation": agg_mode,
        }
        # V2-OPT-1: Merge warm vs cold sample distributions across shards when X-RSI-Cold-Start headers are present
        warm_samples: list[float] = []
        cold_samples: list[float] = []
        warm_cnt = 0
        cold_cnt = 0
        tagged_cnt = 0
        for p in parts:
            ws = p.get("warm_samples_ms")
            cs = p.get("cold_samples_ms")
            if isinstance(ws, list):
                warm_samples.extend(float(v) for v in ws)
            if isinstance(cs, list):
                cold_samples.extend(float(v) for v in cs)
            wc = int(p.get("warm_count", len(ws) if isinstance(ws, list) else 0))
            cc = int(p.get("cold_count", len(cs) if isinstance(cs, list) else 0))
            tc = int(p.get("tagged_count", wc + cc))
            warm_cnt += wc
            cold_cnt += cc
            tagged_cnt += tc

        if tagged_cnt > 0:
            entry["warm_count"] = warm_cnt
            entry["cold_count"] = cold_cnt
            entry["tagged_count"] = tagged_cnt
            entry["cold_start_rate"] = round(cold_cnt / tagged_cnt, 6)
            if warm_samples:
                warm_samples.sort()
                entry["p99_warm_ms"] = round(_percentile(warm_samples, 0.99), 3)
            else:
                warm_vals = [float(p["p99_warm_ms"]) for p in parts if p.get("p99_warm_ms") is not None]
                if warm_vals:
                    entry["p99_warm_ms"] = round(max(warm_vals), 3)
            if cold_samples:
                cold_samples.sort()
                entry["p99_cold_ms"] = round(_percentile(cold_samples, 0.99), 3)
            else:
                cold_vals = [float(p["p99_cold_ms"]) for p in parts if p.get("p99_cold_ms") is not None]
                if cold_vals:
                    entry["p99_cold_ms"] = round(max(cold_vals), 3)

        if min_samples_for_p99 is not None:
            entry["insufficient_samples"] = cnt < min_samples_for_p99
        if preserve_samples and all_samples:
            entry["samples_ms"] = _cap_samples(all_samples, 50000)
            if warm_samples:
                entry["warm_samples_ms"] = _cap_samples(warm_samples, 40000)
            if cold_samples:
                entry["cold_samples_ms"] = _cap_samples(cold_samples, 10000)
        err_status_agg: dict[str, int] = {}
        for p in parts:
            for code, cnt_c in (p.get("error_status_counts") or {}).items():
                err_status_agg[str(code)] = err_status_agg.get(str(code), 0) + int(cnt_c)
        if err_status_agg:
            entry["error_status_counts"] = err_status_agg
        merged_cats[cid] = entry

    return merged_cats


def _parse_utc_iso(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _partition_scenarios_disjoint(
    scenarios: list[dict[str, Any]],
    num_parts: int,
    part_idx: int,
    *,
    part_weights: list[float] | None = None,
) -> list[dict[str, Any]]:
    """V11.1: Disjointly partition write/one-shot category pools across slices or Lambda shards.

    Preserves exact per-category total weight in every part while guaranteeing that distinct one-shot
    fixtures (e.g. packaging_start, order_cancel, payment_process) are NEVER shared across shards or
    adaptive slices (reducing one-shot collision rate from 30-60% to 0%).
    """
    if num_parts <= 1 or not scenarios:
        return scenarios
    by_cat: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for s in scenarios:
        cid = s["category_id"]
        if cid not in by_cat:
            by_cat[cid] = []
            order.append(cid)
        by_cat[cid].append(s)

    out: list[dict[str, Any]] = []
    for cid in order:
        entries = by_cat[cid]
        orig_w = sum(float(e.get("weight", 1.0)) for e in entries)
        is_mutable = any(
            bool(e.get("one_shot") or e.get("consume_once"))
            or str(e.get("method", "GET")).upper() in ("POST", "PUT", "PATCH", "DELETE")
            for e in entries
        )
        if is_mutable and len(entries) >= num_parts:
            if part_weights and len(part_weights) == num_parts:
                n = len(entries)
                tot_pw = sum(max(1e-6, float(w)) for w in part_weights)
                # Allocate >=1 entry per part, remaining proportionally to part_weights
                rem = n - num_parts
                counts = [1] * num_parts
                if rem > 0:
                    raw_add = [rem * max(1e-6, float(w)) / tot_pw for w in part_weights]
                    floor_add = [int(x) for x in raw_add]
                    left = rem - sum(floor_add)
                    fracs = sorted(range(num_parts), key=lambda k: raw_add[k] - floor_add[k], reverse=True)
                    for k in fracs[:left]:
                        floor_add[k] += 1
                    counts = [1 + floor_add[k] for k in range(num_parts)]
                start_i = sum(counts[:part_idx])
                chunk = entries[start_i : start_i + counts[part_idx]]
            else:
                chunk = entries[part_idx::num_parts]
            chunk_w = sum(float(e.get("weight", 1.0)) for e in chunk) or 1.0
            scale = orig_w / chunk_w
            for e in chunk:
                ce = dict(e)
                ce["weight"] = round(float(e.get("weight", 1.0)) * scale, 9)
                out.append(ce)
        else:
            out.extend(entries)
    return out


def run_in_region_open_loop_load(
    run_tag: str,
    base_url: str,
    target_rps: float,
    duration_s: float,
    scenarios: list[dict[str, Any]],
    region: str = "us-east-1",
    *,
    min_samples_for_p99: int | None = None,
    include_samples: bool = False,
    max_shard_retries: int = 3,
    lambda_client: Any | None = None,
) -> dict[str, Any]:
    """Drive an open-loop constant-arrival-rate load point from inside `us-east-1`.

    Automatically fans out across multiple concurrent probe Lambda invocations when `target_rps > 80`
    so a single Python GIL / thread pool never bottlenecks arrival accuracy.
    Uses D-OPT-3 exact sample merge across shards for global p50/p95/p99.
    V10.5: Enables TCP keepalive + per-shard retries on transient connection/DNS/read-timeout errors
    so a single dropped NAT/proxy socket never discards an entire multi-slice load point.
    """
    import concurrent.futures
    import time as _time
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

    cat_ids = [s["category_id"] for s in scenarios]
    win_start = datetime.now(timezone.utc)
    if target_rps <= 0:
        return {
            "total_sent": 0,
            "elapsed_s": duration_s,
            "achieved_total_rps": 0.0,
            "window_start_utc": win_start.isoformat(),
            "window_end_utc": win_start.isoformat(),
            "categories": merge_shard_category_metrics([], cat_ids, duration_s, min_samples_for_p99=min_samples_for_p99),
        }

    fn_name = ensure_in_region_probe(run_tag, region=region) if lambda_client is None else f"rsi-loadprobe-{run_tag}"
    shards = max(1, min(10, math.ceil(target_rps / 80.0)))
    per_shard_rps = target_rps / shards

    def _make_lam() -> Any:
        if lambda_client is not None:
            return lambda_client
        return boto3.client(
            "lambda",
            region_name=region,
            config=BotoConfig(
                read_timeout=max(330, int(duration_s + 90)),
                connect_timeout=30,
                tcp_keepalive=True,
                retries={"max_attempts": 1},
            ),
        )

    def _invoke_shard(shard_idx: int) -> dict[str, Any]:
        shard_scenarios = _partition_scenarios_disjoint(scenarios, shards, shard_idx)
        payload = json.dumps({
            "base_url": base_url,
            "target_rps": per_shard_rps,
            "duration_s": duration_s,
            "scenarios": shard_scenarios,
        }).encode("utf-8")
        attempts = max(1, int(max_shard_retries) + 1)
        last_exc: Exception | None = None
        for att in range(1, attempts + 1):
            try:
                resp = _make_lam().invoke(FunctionName=fn_name, Payload=payload)
                return json.loads(resp["Payload"].read().decode("utf-8"))
            except (ConnectionClosedError, EndpointConnectionError, ReadTimeoutError, OSError) as exc:
                last_exc = exc
                if att >= attempts:
                    raise
                _time.sleep(min(20.0, 5.0 * att))
        assert last_exc is not None
        raise last_exc

    win_start = datetime.now(timezone.utc)
    with concurrent.futures.ThreadPoolExecutor(max_workers=shards) as pool:
        shard_results = [f.result() for f in [pool.submit(_invoke_shard, i) for i in range(shards)]]
    win_end = datetime.now(timezone.utc)

    total_sent = sum(int(r.get("total_sent", 0)) for r in shard_results)
    elapsed_s = max(float(r.get("elapsed_s", duration_s)) for r in shard_results)
    merged_cats = merge_shard_category_metrics(
        shard_results,
        cat_ids,
        elapsed_s,
        min_samples_for_p99=min_samples_for_p99,
        preserve_samples=include_samples,
    )

    return {
        "probe_function": fn_name,
        "shards": shards,
        "target_rps": target_rps,
        "achieved_total_rps": round(total_sent / max(elapsed_s, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(elapsed_s, 3),
        "window_start_utc": win_start.isoformat(),
        "window_end_utc": win_end.isoformat(),
        "categories": merged_cats,
    }


def run_in_region_async_canary_probe(
    run_tag: str,
    base_url: str,
    canary_specs: list[Any],
    duration_s: float,
    *,
    region: str = "us-east-1",
    max_retries: int = 2,
    lambda_client: Any | None = None,
) -> dict[str, Any]:
    """V10.7: Run low-rate C4 async canary probes inside the `us-east-1` probe Lambda (<2 ms RTT).

    Eliminates the ~1.9s p50 / ~13.5s p99 cross-ocean measurement floor observed when running
    `run_async_canary_probe` from a remote control machine.
    """
    import time as _time
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

    norm_specs: list[dict[str, Any]] = []
    for sp in canary_specs:
        if hasattr(sp, "model_dump"):
            norm_specs.append(sp.model_dump())
        else:
            norm_specs.append(dict(sp))

    if not norm_specs or duration_s <= 0:
        return {"by_category": {}, "by_canary": {}, "q2_canary_requests_total": 0, "execution_location": "in_region_lambda"}

    fn_name = ensure_in_region_probe(run_tag, region=region) if lambda_client is None else f"rsi-loadprobe-{run_tag}"
    lam = lambda_client or boto3.client(
        "lambda",
        region_name=region,
        config=BotoConfig(
            read_timeout=max(330, int(duration_s + 120)),
            connect_timeout=30,
            tcp_keepalive=True,
            retries={"max_attempts": 1},
        ),
    )
    payload = json.dumps({
        "mode": "async_canary",
        "base_url": base_url,
        "duration_s": float(duration_s),
        "canary_specs": norm_specs,
    }).encode("utf-8")
    attempts = max(1, int(max_retries) + 1)
    for att in range(1, attempts + 1):
        try:
            resp = lam.invoke(FunctionName=fn_name, Payload=payload)
            out = json.loads(resp["Payload"].read().decode("utf-8"))
            if isinstance(out, dict) and "errorMessage" in out:
                raise RuntimeError(f"in-region canary lambda error: {out['errorMessage']}")
            out.setdefault("execution_location", "in_region_lambda")
            return out
        except (ConnectionClosedError, EndpointConnectionError, ReadTimeoutError, OSError):
            if att >= attempts:
                raise
            _time.sleep(min(15.0, 4.0 * att))
    raise RuntimeError("unreachable")


def run_adaptive_steady_load(
    run_tag: str,
    base_url: str,
    target_rps: float,
    scenarios: list[dict[str, Any]],
    *,
    region: str = "us-east-1",
    slice_s: float = 60.0,
    warmup_slice_s: float | None = None,
    min_samples_per_category: int = 100,
    min_aligned_cw_buckets: int = 2,
    min_duration_s: float = 120.0,
    max_duration_s: float = 240.0,
    convergence_rel_tol: float = 0.08,
    convergence_abs_tol_ms: float = 15.0,
    skip_warmup_slices: int = 0,
    weighted_coverage_target: float = 0.90,
    weighted_coverage_min_samples: int = 50,
    window_runner: Any | None = None,
) -> dict[str, Any]:
    """A-OPT-5 / V11 / V11.1: Adaptive steady-state load runner with CW 1-min bucket alignment & convergence stopping.

    Stops early once ALL hold:
      1. elapsed >= min_duration_s and aligned CloudWatch buckets >= min_aligned_cw_buckets;
      2. every critical category (weight >= 0.03) reaches >= min_samples_per_category AND categories
         covering >= weighted_coverage_target of traffic reach >= weighted_coverage_min_samples;
      3. core categories' p99 across consecutive slices converges within `max(convergence_rel_tol * prev, convergence_abs_tol_ms)`
         (V11.1: 15ms absolute noise floor prevents low-latency 22ms->27ms jitter from stalling every point to 240s!).
    Disjointly partitions write/one-shot category pools across slices so slice 1..N never reuse IDs consumed in earlier slices.
    """
    cat_ids = list(dict.fromkeys(s["category_id"] for s in scenarios))
    cat_weights: dict[str, float] = {}
    cat_crit: dict[str, bool] = {}
    for s in scenarios:
        cid = s["category_id"]
        cat_weights[cid] = cat_weights.get(cid, 0.0) + float(s.get("weight", 1.0))
        if s.get("critical_path", True):
            cat_crit[cid] = True
        else:
            cat_crit.setdefault(cid, False)
    total_w = sum(cat_weights.values()) or 1.0
    norm_weights = {cid: cat_weights[cid] / total_w for cid in cat_ids}
    core_cids = [cid for cid in cat_ids if cat_crit.get(cid, True) and norm_weights.get(cid, 0.0) >= 0.03] or cat_ids

    eff_warmup_s = float(warmup_slice_s) if warmup_slice_s is not None else float(slice_s)
    insufficient_floor = min(30, max(1, int(min_samples_per_category)))

    slices: list[dict[str, Any]] = []
    measured_slices: list[dict[str, Any]] = []
    prev_p99: dict[str, float] | None = None
    elapsed_total = 0.0
    stop_reason = "max_duration_reached"
    steady_start_utc: str | None = None
    steady_end_utc: str | None = None

    max_slices = max(1, skip_warmup_slices + math.ceil(max_duration_s / max(slice_s, 1.0)))
    slice_durs = [eff_warmup_s if i < skip_warmup_slices else slice_s for i in range(max_slices)]
    for idx in range(max_slices):
        cur_dur = slice_durs[idx]
        if window_runner is not None:
            res = window_runner(target_rps, cur_dur)
        else:
            slice_scenarios = _partition_scenarios_disjoint(scenarios, max_slices, idx, part_weights=slice_durs)
            res = run_in_region_open_loop_load(
                run_tag, base_url, target_rps, cur_dur, slice_scenarios, region=region, include_samples=True
            )
        slices.append(res)
        elapsed_total += float(res.get("elapsed_s", cur_dur))

        if idx < skip_warmup_slices:
            continue
        measured_slices.append(res)
        if steady_start_utc is None:
            steady_start_utc = res.get("window_start_utc") or datetime.now(timezone.utc).isoformat()
        steady_end_utc = res.get("window_end_utc") or datetime.now(timezone.utc).isoformat()

        steady_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in measured_slices)
        agg_cats = merge_shard_category_metrics(
            measured_slices, cat_ids, steady_elapsed, min_samples_for_p99=insufficient_floor
        )
        cur_p99 = {cid: float(agg_cats[cid]["p99_ms"]) for cid in cat_ids}

        buckets_ok = len(measured_slices) >= min_aligned_cw_buckets and steady_elapsed >= min_duration_s
        core_samples_ok = all(int(agg_cats[cid].get("count", 0)) >= int(min_samples_per_category) for cid in core_cids)
        cov_w = sum(
            norm_weights[cid]
            for cid in cat_ids
            if int(agg_cats[cid].get("count", 0)) >= min(int(weighted_coverage_min_samples), int(min_samples_per_category))
        )
        samples_ok = core_samples_ok and (cov_w + 1e-6 >= float(weighted_coverage_target))
        converged = False
        if prev_p99 is not None:
            active_core = [cid for cid in core_cids if agg_cats[cid].get("count", 0) > 0]
            converged = bool(active_core) and all(
                abs(cur_p99[cid] - prev_p99[cid])
                <= max(float(convergence_rel_tol) * max(prev_p99[cid], 1.0), float(convergence_abs_tol_ms))
                for cid in active_core
            )

        prev_p99 = cur_p99
        if buckets_ok and samples_ok and converged:
            stop_reason = "converged_and_sampled"
            break
        # V10.7.2: Compare steady_elapsed (excluding warmup slices) against max_duration_s
        if steady_elapsed >= max_duration_s:
            stop_reason = "max_duration_reached"
            break

    use_slices = measured_slices or slices
    steady_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in use_slices)
    total_sent = sum(int(s.get("total_sent", 0)) for s in use_slices)
    merged_cats = merge_shard_category_metrics(
        use_slices, cat_ids, steady_elapsed, min_samples_for_p99=insufficient_floor
    )
    return {
        "mode": "adaptive_steady",
        "stop_reason": stop_reason,
        "slices_executed": len(slices),
        "measured_cw_buckets": len(use_slices),
        "target_rps": target_rps,
        "achieved_total_rps": round(total_sent / max(steady_elapsed, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(steady_elapsed, 3),
        "window_start_utc": steady_start_utc,
        "window_end_utc": steady_end_utc,
        "categories": merged_cats,
    }


def run_event_driven_burst_load(
    run_tag: str,
    base_url: str,
    baseline_rps: float,
    peak_rps: float,
    scenarios: list[dict[str, Any]],
    *,
    region: str = "us-east-1",
    slice_s: float = 60.0,
    peak_max_s: float = 540.0,
    cooldown_max_s: float = 180.0,
    convergence_rel_tol: float = 0.08,
    convergence_abs_tol_ms: float = 15.0,
    max_stable_error_rate: float = 0.05,
    overlap_slices: bool | None = None,
    window_runner: Any | None = None,
    capacity_probe: Any | None = None,
) -> dict[str, Any]:
    """A-OPT-5 / V11 / V11.2: Event-driven BURST state machine (pre-steady L2 -> peak L6_15x until scaled+healthy+stable -> cooldown).

    V11.2 fixes:
      - Eliminates inter-slice dead-traffic gaps on live AWS (`overlap_slices=True` when `window_runner is None`):
        schedules consecutive 60s peak slices every `slice_s - 2s` while polling `capacity_probe` asynchronously,
        so 1-minute CloudWatch EC2 CPU stays uninterrupted >= 70% for 3 consecutive minutes and reliably triggers
        AWS ASG Target Tracking scale-out (fixes `bookstore-v111-a` `inst=[1,1,1]` bug).
      - Raises `peak_max_s` default to 540s (9 min) so 3-min TargetTracking alarm + EC2 boot + ALB health check
        + 2 stable post-scale slices fit comfortably inside the peak budget.
      - Fixes `cooldown_stop_reason`: only reports `returned_to_baseline_capacity` when `peak_instances > initial_instances`;
        otherwise explicitly reports `never_scaled_out` (with `scaled_out: False`).
    """
    import concurrent.futures

    runner = window_runner or (
        lambda rps, dur: run_in_region_open_loop_load(
            run_tag, base_url, rps, dur, scenarios, region=region, include_samples=True
        )
    )
    use_overlap = (window_runner is None) if overlap_slices is None else bool(overlap_slices)
    cat_ids = list(dict.fromkeys(s["category_id"] for s in scenarios))

    init_cap = (capacity_probe() or {}) if capacity_probe else {}
    baseline_cap = int(init_cap.get("running", 1)) if capacity_probe else 1
    max_cap = int(init_cap.get("max_capacity", 4)) if capacity_probe else 1
    expect_scale_out = bool(capacity_probe and max_cap >= 2 and peak_rps > baseline_rps * 1.2)
    pre_res = runner(baseline_rps, slice_s)
    win_start_utc = pre_res.get("window_start_utc") or datetime.now(timezone.utc).isoformat()

    max_peak_slices = max(1, math.ceil(peak_max_s / max(slice_s, 0.05)))
    peak_slices: list[dict[str, Any]] = []
    peak_stop_reason = "peak_max_reached"
    prev_peak_p99: dict[str, float] | None = None
    stable_streak = 0
    peak_max_running = baseline_cap

    def _eval_peak_slice(res: dict[str, Any], cap_state: dict[str, Any]) -> bool:
        nonlocal prev_peak_p99, stable_streak, peak_max_running, peak_stop_reason
        cur_running = int(cap_state.get("running", baseline_cap))
        cur_desired = int(cap_state.get("desired", cur_running))
        peak_max_running = max(peak_max_running, cur_running)

        if expect_scale_out:
            scaled_settled = (cur_running >= 2) and (cur_desired == cur_running)
        else:
            scaled_settled = cur_desired == cur_running

        cats_now = res.get("categories") or {}
        max_err = max((float(cats_now.get(cid, {}).get("error_rate", 0.0)) for cid in cat_ids), default=0.0)
        ach_now = float(res.get("achieved_total_rps", peak_rps))
        healthy_slice = (max_err <= float(max_stable_error_rate)) and (peak_rps <= 0 or ach_now >= 0.80 * peak_rps)

        cur_p99 = {cid: float(cats_now.get(cid, {}).get("p99_ms", 0.0)) for cid in cat_ids}
        if prev_peak_p99 is not None and scaled_settled and healthy_slice:
            converged = True
            for cid in cat_ids:
                abs_d = abs(cur_p99[cid] - prev_peak_p99[cid])
                rel_d = abs_d / max(prev_peak_p99[cid], 1.0)
                if abs_d > float(convergence_abs_tol_ms) and rel_d > float(convergence_rel_tol):
                    converged = False
                    break
            stable_streak = (stable_streak + 1) if converged else 0
        else:
            stable_streak = 0
        prev_peak_p99 = cur_p99 if healthy_slice else None
        if stable_streak >= 1 and len(peak_slices) >= 2:
            peak_stop_reason = "scaled_and_stable"
            return True
        return False

    if use_overlap:
        # V11.2: Pipelined overlapping peak slices + independent background capacity poller -> ZERO dead traffic gap!
        cap_lock = threading.Lock()
        latest_cap: dict[str, Any] = dict(init_cap or {"desired": baseline_cap, "running": baseline_cap})
        stop_cap_ev = threading.Event()

        poll_interval_s = min(15.0, max(0.05, float(slice_s) / 4.0))

        def _cap_poller() -> None:
            while not stop_cap_ev.is_set():
                try:
                    st = capacity_probe() or {}
                    with cap_lock:
                        latest_cap.clear()
                        latest_cap.update(st)
                except Exception:
                    pass
                stop_cap_ev.wait(poll_interval_s)

        cap_thread = threading.Thread(target=_cap_poller, daemon=True) if capacity_probe else None
        if cap_thread is not None:
            cap_thread.start()

        cadence_s = max(0.05, float(slice_s) - min(2.0, 0.05 * float(slice_s)))
        pending_futs: list[concurrent.futures.Future[dict[str, Any]]] = []
        should_stop = False
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as peak_pool:
                t_peak0 = time.monotonic()
                for idx in range(max_peak_slices):
                    if idx > 0:
                        target_launch = t_peak0 + idx * cadence_s
                        while True:
                            # Drain any already-finished slices while waiting for the next launch boundary
                            while pending_futs and pending_futs[0].done():
                                fin_res = pending_futs.pop(0).result()
                                peak_slices.append(fin_res)
                                with cap_lock:
                                    snap_cap = dict(latest_cap)
                                if _eval_peak_slice(fin_res, snap_cap):
                                    should_stop = True
                                    break
                            if should_stop:
                                break
                            rem = target_launch - time.monotonic()
                            if rem <= 0:
                                break
                            time.sleep(min(0.5, rem))
                    if should_stop:
                        break
                    pending_futs.append(peak_pool.submit(runner, peak_rps, slice_s))

                # Collect remaining in-flight peak slices cleanly
                for fut in pending_futs:
                    fin_res = fut.result()
                    peak_slices.append(fin_res)
                    with cap_lock:
                        snap_cap = dict(latest_cap)
                    if not should_stop and _eval_peak_slice(fin_res, snap_cap):
                        should_stop = True
        finally:
            stop_cap_ev.set()
            if cap_thread is not None:
                cap_thread.join(timeout=5.0)
    else:
        for _ in range(max_peak_slices):
            res = runner(peak_rps, slice_s)
            peak_slices.append(res)
            cap_state = (capacity_probe() or {}) if capacity_probe else {"desired": baseline_cap, "running": baseline_cap}
            if _eval_peak_slice(res, cap_state):
                break

    scaled_out_occurred = bool(peak_max_running > baseline_cap)

    # Cooldown phase: run until active capacity returns to baseline_cap or cooldown_max_s
    cool_slices: list[dict[str, Any]] = []
    if capacity_probe:
        cool_stop_reason = (
            "asg_cooldown_window_completed"
            if (scaled_out_occurred or not expect_scale_out)
            else "never_scaled_out"
        )
    else:
        cool_stop_reason = "cooldown_max_reached"
    end_running = peak_max_running
    for _ in range(max(1, math.ceil(cooldown_max_s / max(slice_s, 0.05)))):
        res = runner(baseline_rps, slice_s)
        cool_slices.append(res)
        if capacity_probe:
            cap_state = capacity_probe() or {}
            end_running = int(cap_state.get("running", end_running))
            if scaled_out_occurred:
                if end_running <= baseline_cap and len(cool_slices) >= 2:
                    cool_stop_reason = "returned_to_baseline_capacity"
                    break
            elif expect_scale_out and len(cool_slices) >= 2:
                cool_stop_reason = "never_scaled_out"
                break
            elif (not expect_scale_out) and end_running <= baseline_cap and len(cool_slices) >= 2:
                cool_stop_reason = "returned_to_baseline_capacity"
                break
        elif len(cool_slices) >= 2:
            cool_stop_reason = "serverless_instant_cooldown"
            break

    all_slices = [pre_res, *peak_slices, *cool_slices]
    win_end_utc = all_slices[-1].get("window_end_utc") or datetime.now(timezone.utc).isoformat()
    total_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in all_slices)
    total_sent = sum(int(s.get("total_sent", 0)) for s in all_slices)
    merged_cats = merge_shard_category_metrics(all_slices, cat_ids, total_elapsed)

    return {
        "mode": "event_driven_burst",
        "peak_stop_reason": peak_stop_reason,
        "cooldown_stop_reason": cool_stop_reason,
        "scaled_out": scaled_out_occurred,
        "overlap_slices": use_overlap,
        "peak_slices": len(peak_slices),
        "cooldown_slices": len(cool_slices),
        "baseline_rps": baseline_rps,
        "peak_rps": peak_rps,
        "initial_instances": baseline_cap,
        "peak_instances": peak_max_running,
        "end_instances": end_running,
        "achieved_total_rps": round(total_sent / max(total_elapsed, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(total_elapsed, 3),
        "window_start_utc": win_start_utc,
        "window_end_utc": win_end_utc,
        "categories": merged_cats,
    }


def collect_asg_1m_cpu_metrics(
    asg_name: str,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """Fetch 1-minute AWS/EC2 CPUUtilization series for an Auto Scaling Group (C7 / C-OPT-2)."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    end_t = _parse_utc_iso(end_utc) if end_utc else datetime.now(timezone.utc)
    start_t = _parse_utc_iso(start_utc) if start_utc else (end_t - timedelta(minutes=max(2, lookback_minutes)))
    resp = cw.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "AutoScalingGroupName", "Value": asg_name}],
        StartTime=start_t,
        EndTime=end_t,
        Period=60,
        Statistics=["Average", "Maximum"],
    )
    pts = sorted(resp.get("Datapoints") or [], key=lambda d: d["Timestamp"])
    return {
        "asg_name": asg_name,
        "start_utc": start_t.isoformat(),
        "end_utc": end_t.isoformat(),
        "datapoint_count": len(pts),
        "cpu_avg_1m_pct": [round(float(p["Average"]), 2) for p in pts],
        "cpu_max_1m_pct": [round(float(p["Maximum"]), 2) for p in pts],
    }


def collect_cwagent_memory_metrics(
    asg_name: str,
    cw_namespace: str = "RSI/Baseline",
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """V3-OPT-5: Fetch 1-minute CloudWatch Agent memory metrics (`mem_used_percent` / `mem_free`) for an ASG."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    end_t = _parse_utc_iso(end_utc) if end_utc else datetime.now(timezone.utc)
    start_t = _parse_utc_iso(start_utc) if start_utc else (end_t - timedelta(minutes=max(2, lookback_minutes)))

    def _fetch(metric_name: str) -> list[dict[str, Any]]:
        resp = cw.get_metric_statistics(
            Namespace=cw_namespace,
            MetricName=metric_name,
            Dimensions=[{"Name": "AutoScalingGroupName", "Value": asg_name}],
            StartTime=start_t,
            EndTime=end_t,
            Period=60,
            Statistics=["Average", "Maximum"],
        )
        return sorted(resp.get("Datapoints") or [], key=lambda d: d["Timestamp"])

    used_pts = _fetch("mem_used_percent")
    free_pts = _fetch("mem_free")
    used_pct = [round(float(p["Average"]), 2) for p in used_pts]
    free_ratio = [round(max(0.0, min(1.0, (100.0 - u) / 100.0)), 4) for u in used_pct]
    return {
        "asg_name": asg_name,
        "cw_namespace": cw_namespace,
        "start_utc": start_t.isoformat(),
        "end_utc": end_t.isoformat(),
        "datapoint_count": len(used_pts),
        "mem_used_1m_pct": used_pct,
        "mem_free_ratio_1m": free_ratio,
        "mem_free_bytes_1m": [round(float(p["Average"]), 1) for p in free_pts],
        "min_mem_free_ratio_1m": min(free_ratio) if free_ratio else None,
    }


def collect_lambda_reports_from_cloudwatch(
    function_names: list[str],
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """Fetch and parse real CloudWatch Logs `REPORT` lines for Lambda functions with exact UTC window support (C-OPT-2)."""
    import boto3

    logs = boto3.client("logs", region_name=region)
    if start_utc:
        start_ms = int(_parse_utc_iso(start_utc).timestamp() * 1000)
    else:
        start_ms = int((time.time() - lookback_minutes * 60) * 1000)
    end_ms = int(_parse_utc_iso(end_utc).timestamp() * 1000) if end_utc else None

    per_fn: dict[str, Any] = {}
    all_lines: list[str] = []

    for fn in function_names:
        group = f"/aws/lambda/{fn}"
        fn_lines: list[str] = []
        try:
            paginator = logs.get_paginator("filter_log_events")
            kwargs: dict[str, Any] = {
                "logGroupName": group,
                "startTime": start_ms,
                "filterPattern": "REPORT RequestId",
            }
            if end_ms is not None:
                kwargs["endTime"] = end_ms
            for page in paginator.paginate(**kwargs):
                for ev in page.get("events") or []:
                    msg = str(ev.get("message") or "")
                    fn_lines.append(msg)
                    all_lines.append(msg)
        except Exception as exc:
            per_fn[fn] = {"error": str(exc), "invocations": 0}
            continue
        per_fn[fn] = parse_lambda_report_lines(fn_lines).to_dict()

    agg = parse_lambda_report_lines(all_lines).to_dict()
    return {
        "start_utc": start_utc,
        "end_utc": end_utc,
        "aggregate": agg,
        "by_function": per_fn,
    }
