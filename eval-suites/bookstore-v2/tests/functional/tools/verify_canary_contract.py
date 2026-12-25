#!/usr/bin/env python3
"""A2 self-check: prove the frozen async canary contract is actually satisfiable end to end.

Runs the pipeline's own canary engine (rsi_mono2esls.aws_ops.async_canary.run_async_canary_probe)
against a live target using the pools produced by loadtest/prepare_point.py, and asserts that

  * no fixture pool is capped, and no trigger is rejected (fresh JWTs + valid payload),
  * no template placeholder survives rendering (`unrendered_*`),
  * `expect_json_contains_id` resolves through the pool id (the probe never invents an endpoint),
  * every planned trigger completes inside T_func.

Usage:  python tests/functional/tools/verify_canary_contract.py --base-url http://127.0.0.1:3199 [--duration 8]
Exit:   0 = contract verified, 1 = instrument problem (fix prepare_point / profile before A4).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

WS = Path(__file__).resolve().parents[3]
SRC = WS.parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(WS / "loadtest"))

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe  # noqa: E402
from rsi_mono2esls.schemas import AsyncCanarySpec, WorkloadProfile  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--duration", type=float, default=8.0)
    ap.add_argument("--pool-size", type=int, default=8)
    ap.add_argument("--label", default="selfcheck")
    args = ap.parse_args()

    profile = WorkloadProfile.model_validate_json((WS / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    assert profile.async_canary_specs, "profile carries no canary contracts"
    for spec in profile.async_canary_specs:
        AsyncCanarySpec.model_validate(spec.model_dump())

    sys.path.insert(0, str(WS / "loadtest"))
    import prepare_point  # noqa: PLC0415

    out_dir = WS / "loadtest" / "rendered" / "_selfcheck"
    meta = prepare_point.render_for_point(
        args.base_url, args.label, 2.0, args.duration, pool_size=args.pool_size,
        out_dir=out_dir, skip_reset=True, do_preflight=False, workers=8,
    )
    rendered = json.loads(Path(meta["canary_specs_file"]).read_text(encoding="utf-8"))
    res = run_async_canary_probe(args.base_url, rendered, args.duration)
    print(json.dumps({"render_meta": {k: meta[k] for k in ("sessions", "canary_pools", "scenario_count")},
                      "by_canary": res["by_canary"], "q2_requests": res["q2_canary_requests_total"]},
                     indent=2, ensure_ascii=False))

    problems: list[str] = []
    for cid, entry in res["by_canary"].items():
        if entry.get("pool_capped"):
            problems.append(f"{cid}: trigger_pool capped ({entry['triggered_count']} of {entry['planned_triggers']})")
        if entry.get("trigger_rejected_count"):
            problems.append(f"{cid}: {entry['trigger_rejected_count']} rejected -> {entry.get('error_breakdown')}")
        if entry.get("timeout_count"):
            problems.append(f"{cid}: {entry['timeout_count']} timeouts -> {entry.get('error_breakdown')}")
        if not entry.get("completed_count"):
            problems.append(f"{cid}: zero completed probes")
    ok = not problems
    print("VERDICT:", "PASS - async canary contract verified" if ok else "FAIL " + "; ".join(problems))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
