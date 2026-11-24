"""Verify teardown.json and print remaining resources."""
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


def main() -> None:
    root = latest_results()
    path = root / "teardown.json"
    if not path.exists():
        raise SystemExit(f"missing {path}; run teardown first")
    data = json.loads(path.read_text(encoding="utf-8"))
    remaining = {
        "ec2": data.get("remaining_ec2"),
        "ecr": data.get("remaining_ecr_repos"),
        "lambda": data.get("remaining_lambda_functions"),
    }
    print(json.dumps(data, indent=2))
    bad = []
    for k, v in remaining.items():
        if isinstance(v, list) and v:
            bad.append(f"{k}: {v}")
    if bad:
        print("TEARDOWN INCOMPLETE:")
        for b in bad:
            print(" -", b)
        sys.exit(1)
    print("TEARDOWN OK")


if __name__ == "__main__":
    main()
