"""Run the source-derived Track B black-box oracle using Python stdlib only."""
import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic

# This tree is read-only during downstream evaluation.
sys.dont_write_bytecode = True
from auth_adapter import AuthAdapter, MODES
from contracts import CASES, Suite
from envelope_adapter import EnvelopeAdapter
from http_client import HttpClient


def write_json(path, payload):
    dest = Path(os.path.abspath(path))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("BASE_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--json-out", default=os.path.join(tempfile.gettempdir(), "rsi-shopping-cart-functional.json"))
    parser.add_argument("--coverage-out", default=os.path.join(tempfile.gettempdir(), "rsi-shopping-cart-coverage.json"))
    parser.add_argument("--tier", "--level", choices=("all", *CASES), action="append")
    parser.add_argument("--auth-mode", choices=MODES)
    parser.add_argument("--envelope-mode", choices=("native", "configured"))
    parser.add_argument("--t-func", type=float, default=os.getenv("RSI_T_FUNC_S", "60"))
    args = parser.parse_args(argv)
    if not math.isfinite(args.t_func) or args.t_func <= 0:
        parser.error("--t-func must be positive and finite")
    if os.path.normcase(os.path.abspath(args.json_out)) == os.path.normcase(os.path.abspath(args.coverage_out)):
        parser.error("--json-out and --coverage-out must identify different files")
    paths = Path(__file__).with_name("routes.json")
    inventory = json.loads(paths.read_text(encoding="utf-8"))
    expected = set(inventory["public"]) | set(inventory["protected"])
    successful = {endpoint: {} for endpoint in expected}
    results = []
    passed_touch = set()
    selects = tuple(CASES) if not args.tier or "all" in args.tier else tuple(dict.fromkeys(args.tier))
    current_observations = []
    client = HttpClient(args.base_url, on_response=lambda endpoint, status: current_observations.append((endpoint, status)))
    envelope = EnvelopeAdapter(args.envelope_mode)
    suite = Suite(client, AuthAdapter(client, envelope, args.auth_mode), envelope,
                  inventory["public_framework_paths"], args.t_func)
    for tier in selects:
        for name in CASES[tier]:
            current_observations.clear()
            start = monotonic()
            result = {"tier": tier, "name": name, "passed": False}
            try:
                getattr(suite, name)()
            except Exception as exc:
                result["error"] = f"{type(exc).__name__}: {exc}" if isinstance(exc, AssertionError) else type(exc).__name__
            else:
                result["passed"] = True
                for endpoint, status in current_observations:
                    if endpoint in expected:
                        passed_touch.add(endpoint)
                        successful[endpoint].setdefault(status, set()).add(name)
            result["elapsed_s"] = round(monotonic() - start, 3)
            results.append(result)
            print(f"{'PASS' if result['passed'] else 'FAIL'} {tier} {name}")
    # Endpoint parity requires at least one successful status verified by a passing case.
    covered = {key for key in passed_touch if any(200 <= code < 300 for code in successful[key])}
    uncovered = sorted(expected - covered)
    coverage_pct = round(100.0 * len(covered) / len(expected), 2)
    protected_h7 = all(any(status in (401, 403) for status in successful[ep]) and 200 in successful[ep]
                       for ep in inventory["protected"])
    passed = sum(row["passed"] for row in results)
    failed = len(results) - passed
    full = set(selects) == set(CASES)
    ok = not failed and (not full or (coverage_pct == 100.0 and protected_h7))
    write_json(args.json_out, {"ok": ok, "passed": passed, "failed": failed, "total": len(results),
                              "coverage_pct": coverage_pct, "h7_passed": protected_h7, "tiers": list(selects),
                              "cases": results})
    write_json(args.coverage_out, {"coverage_pct": coverage_pct, "covered": len(covered), "total": len(expected),
                                  "uncovered_endpoints": uncovered, "h7_passed": protected_h7,
                                  "endpoints": [{"method": ep.split(" ", 1)[0], "path": ep.split(" ", 1)[1],
                                                 "auth_required": ep in inventory["protected"], "covered": ep in covered,
                                                 "statuses": {code: sorted(cases) for code, cases in sorted(successful[ep].items())}}
                                                for ep in sorted(expected)]})
    print(f"{passed}/{len(results)} passed; coverage {len(covered)}/{len(expected)}; H7 {'pass' if protected_h7 else 'not verified'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
