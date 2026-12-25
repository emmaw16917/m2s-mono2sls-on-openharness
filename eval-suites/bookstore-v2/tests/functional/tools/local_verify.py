#!/usr/bin/env python3
"""A2 self-verification harness (Track B golden-oracle dry run before A4).

Boots the REAL monolith source (MONOLITH/server.js, express + aws-sdk v2) on a local port against a
dedicated, disposable DynamoDB table set (`RSI-A2-Verify-Bookstore-*`), imports the frozen seed
snapshot, then runs the self-generated contract suite end to end and prints the verdict.

    python tests/functional/tools/local_verify.py [--tier all] [--port 3199] [--keep-tables]

Notes:
  * Nothing in the pipeline reads this file; it exists only so A2 can prove the suite is actually
    executable and 100% green against real monolith behaviour (not a stub).
  * The server subprocess is killed by exact PID in `finally` (no name-based process killing).
  * Exit code mirrors run.cjs: 0 = 100% PASS + 100% endpoint coverage.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

WS = Path(__file__).resolve().parents[3]
MONOLITH = Path(os.environ.get("MONOLITH_DIR", r"D:\Emma\MyLab\Mono2SLs\Mono2Sls-artifacts\mono_benchmark\bookstore"))
PREFIX = os.environ.get("BOOKSTORE_TABLE_PREFIX", "RSI-A2-Verify-Bookstore-")
OUT_REPORT = WS / "tests" / "functional" / "tools" / "local-report.json"


def wait_ready(base: str, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/books", timeout=5) as r:
                r.read()
        except urllib.error.HTTPError as e:
            return True  # 401/403/500 all mean express is listening
        except Exception:  # noqa: BLE001
            time.sleep(1.0)
            continue
        return True
    return False


def run(cmd: list[str], cwd: Path, env: dict[str, str], log, timeout: float) -> int:
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=log, stderr=subprocess.STDOUT)
    start = time.time()
    while proc.poll() is None:
        if time.time() - start > timeout:
            proc.kill()
            return 124
        time.sleep(0.5)
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=3199)
    ap.add_argument("--tier", default="all")
    ap.add_argument("--server-timeout", type=float, default=1500.0)
    ap.add_argument("--skip-reset", action="store_true")
    args = ap.parse_args()

    base = f"http://127.0.0.1:{args.port}"
    env = dict(os.environ)
    env.update({
        "PORT": str(args.port),
        "NODE_ENV": "production",
        "AUTH_DEV_MODE": "false",
        "AWS_REGION": "us-east-1",
        "BOOKS_TABLE": f"{PREFIX}Books",
        "CART_TABLE": f"{PREFIX}Cart",
        "ORDERS_TABLE": f"{PREFIX}Orders",
        "USERS_TABLE": f"{PREFIX}Users",
        "BESTSELLERS_TABLE": f"{PREFIX}Bestsellers",
        "BOOKSTORE_TABLE_PREFIX": PREFIX,
    })

    log_path = WS / "tests" / "functional" / "tools" / "local-monolith.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    server = subprocess.Popen(["node", "server.js"], cwd=str(MONOLITH), env=env,
                              stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_ready(base, 60.0):
            print("monolith did not come up; see", log_path)
            return 3
        print(f"monolith up on {base} (pid {server.pid}, tables {PREFIX}*)", flush=True)

        if not args.skip_reset:
            rc = run([sys.executable, str(WS / "seed_data" / "reset_seed.py"),
                      "--base-url", base, "--strict"], WS, env, log, 600.0)
            print(f"reset_seed rc={rc}", flush=True)
            if rc != 0:
                return 4

        rc = run(["node", str(WS / "tests" / "functional" / "run.cjs"),
                  "--base-url", base, "--tier", args.tier, "--out", str(OUT_REPORT)],
                 WS, env, log, args.server_timeout)
        print(f"run.cjs exit={rc}", flush=True)
        try:
            rep = json.loads(OUT_REPORT.read_text(encoding="utf-8"))
            print(json.dumps({"summary": rep["summary"], "endpoint_coverage": rep["endpoint_coverage"],
                              "t_func_s": rep.get("t_func_s"),
                              "async_effects": rep.get("async_effects")}, indent=2, ensure_ascii=False))
            for c in rep.get("cases", []):
                if c.get("status") != "pass":
                    print(f"NONPASS {c['tier']} {c['name']}\n  {str(c.get('error'))[:600]}")
        except Exception as exc:  # noqa: BLE001
            print("could not parse report:", exc)
        return rc
    finally:
        try:
            subprocess.run(["taskkill", "/PID", str(server.pid), "/F", "/T"],
                           capture_output=True, text=True, timeout=30)
        except Exception as exc:  # noqa: BLE001
            print("server kill failed:", exc)
        log.close()


if __name__ == "__main__":
    sys.exit(main())
