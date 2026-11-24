"""Smoke gate: fail fast if the 20-image split did not actually work."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT.parents[1] / "Mono2Sls-artifacts" / "tests" / "results-e2e" / "immich-ml-split"


def latest_results() -> Path:
    dirs = sorted([p for p in RESULTS.glob("*") if p.is_dir()])
    if not dirs:
        raise SystemExit(f"no results dirs under {RESULTS}")
    return dirs[-1]


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def main() -> None:
    root = latest_results()
    b = load(root / "baseline" / "smoke" / "batch.json")
    s = load(root / "serverless" / "smoke" / "batch.json")
    sem = load(root / "semantic.json")
    failures = []
    if not b:
        failures.append("missing baseline smoke batch")
    if not s:
        failures.append("missing serverless smoke batch")
    for name, batch in (("baseline", b), ("serverless", s)):
        if batch and batch.get("drain", {}).get("failed", 0) != 0:
            failures.append(f"{name}: failed jobs")
        if batch and batch.get("counts_after", {}).get("asset", 0) < 1:
            failures.append(f"{name}: no assets")
    if s and s.get("counts_after", {}).get("smart_search", 0) < 1:
        failures.append("serverless smoke produced no smart_search rows")
    if not sem:
        failures.append("missing semantic.json")
    if failures:
        print("SMOKE FAIL:")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print(f"SMOKE PASS: {root}")
    print(json.dumps({"baseline": b.get("wall_seconds"), "serverless": s.get("wall_seconds")}, indent=2))


if __name__ == "__main__":
    main()
