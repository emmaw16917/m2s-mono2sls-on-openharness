#!/usr/bin/env python
"""Initialize a physically isolated workspace for Agent-Base or Agent-Perf baselines.

Creates:
  <dest>/<run_tag>/
    monolith/             # Clean read-only copy of monolith repo (no .git / tests / artifacts)
    workspace/            # Empty writable directory for the baseline agent's code, CDK, tests & benchmarks
    .harness/
      prompt.md           # Fully rendered Agent-Base or Agent-Perf prompt
      settings.json       # Locked-down OpenHarness settings (ZERO custom MCPs, strict deny_read & writable_paths)
      launch_oh.ps1       # One-command isolated OpenHarness launcher
      manifest.json       # Provenance metadata for paper reproducibility
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

BENCH_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BENCH_ROOT.parent
PROMPTS_DIR = BENCH_ROOT / "prompts"
DEFAULT_ISOLATED_ROOT = BENCH_ROOT / "isolated"

DEFAULT_APP_PROFILES: dict[str, dict[str, str]] = {
    "ecommerce": {
        "monolith": str(REPO_ROOT / "Mono2Sls-artifacts" / "mono_benchmark" / "ecommerce"),
        "traffic_pattern": (
            "Bursty e-commerce workload (long idle/low-traffic periods punctuated by sudden spikes). "
            "Overall traffic is read-heavy (~40-50% catalog browsing and order status queries), paired with "
            "checkout/order placement and payment pre-authorization/validation (~20-26%), warehouse packaging "
            "and delivery fulfillment operations (~18-20%), occasional order updates and cancellations (~7% of "
            "total traffic), and user authentication/session requests (~1-4%)."
        ),
        "outcome_unit": "per completed and settled order",
        "baseline_spec": (
            "1x EC2 m7g.large (2 vCPU, 8 GiB, Graviton3 ARM64, AL2023) in primary AZ us-east-1a "
            "behind an internal/internet-facing HTTP ALB (no TLS/CloudFront), Auto Scaling Group "
            "(min=1, target tracking CPU 70%), using Amazon DynamoDB On-Demand (PAY_PER_REQUEST) "
            "with no HA standby or NAT gateway."
        ),
    },
    "bookstore": {
        "monolith": str(REPO_ROOT / "Mono2Sls-artifacts" / "mono_benchmark" / "bookstore"),
        "traffic_pattern": (
            "Bursty online bookstore workload (long idle/low-traffic periods punctuated by sudden spikes). "
            "Strongly read-heavy storefront traffic covering catalog browsing, book detail views, keyword search, "
            "and bestseller leaderboard reads (~60-65%), paired with shopping cart reads and mutations (~20%), "
            "order history queries (~5-6%), order checkout with asynchronous bestseller ranking updates (~6%), "
            "and user authentication/session requests (~3%)."
        ),
        "outcome_unit": "per completed checkout order",
        "baseline_spec": (
            "1x EC2 m7g.large (2 vCPU, 8 GiB, Graviton3 ARM64, AL2023) in primary AZ us-east-1a "
            "behind an HTTP ALB (no TLS/CloudFront), Auto Scaling Group (min=1, target tracking CPU 70%), "
            "using Amazon DynamoDB On-Demand (PAY_PER_REQUEST) with no HA standby or NAT gateway."
        ),
    },
    "acmeair": {
        "monolith": str(REPO_ROOT / "Mono2Sls-artifacts" / "mono_benchmark" / "acmeair"),
        "traffic_pattern": (
            "Bursty airline booking workload (idle/low periods punctuated by sudden booking spikes). "
            "Dominated by flight search, customer profile views, and booking history reads (~60-70%), "
            "paired with login/session management, flight booking creation/cancellation, and profile updates."
        ),
        "outcome_unit": "per completed flight booking",
        "baseline_spec": (
            "1x EC2 m7g.large (2 vCPU, 8 GiB, Graviton3 ARM64, AL2023) in primary AZ us-east-1a "
            "behind an HTTP ALB (no TLS/CloudFront), Auto Scaling Group (min=1, target tracking CPU 70%), "
            "using single-instance Amazon DocumentDB db.r6g.large (primary AZ, no failover replica) "
            "with no NAT gateway."
        ),
    },
    "linkding": {
        "monolith": str(REPO_ROOT / "temp" / "candidates" / "linkding"),
        "traffic_pattern": (
            "Bursty personal/small-team link knowledge-base workload (long idle/low-traffic periods "
            "punctuated by sudden spikes). Read-heavy (~72% reads / ~28% writes): paginated library browsing "
            "and tag panel listing (~20%), long-tail keyword/tag search with #tag/!exclude/sort filters (~18%), "
            "link capture with tag creation and asynchronous background processing (~15%), bookmark metadata/tag "
            "edits across PATCH/PUT/HTML views (~10%), archive/unarchive state transitions and bulk actions (~8%), "
            "public sharing and RSS/Atom feed reads (~8%), saved-search bundle curation (~7%), snapshot/asset "
            "metadata browsing (~6%), bookmark/bundle pruning deletes (~4%), and client/profile bootstrap (~4%). "
            "Both authenticated REST API (token/bearer) and session+CSRF HTML views are exercised, along with "
            "anonymous access to public shared views and feeds. External web scraping/Chromium snapshots are "
            "disabled so latency and cost reflect the application, queue, and database tiers."
        ),
        "outcome_unit": "per curated, retrievable, and shareable bookmark",
        "baseline_spec": (
            "1x EC2 m7g.large (2 vCPU, 8 GiB, Graviton3 ARM64, AL2023) in primary AZ us-east-1a "
            "behind an HTTP ALB (no TLS/CloudFront), pinned at 1 instance (local SQLite + huey worker "
            "on node, no HA standby, no NAT gateway, no automated backups)."
        ),
    },
}

COPY_IGNORE_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "cdk.out",
    ".DS_Store",
    "dist",
    "build",
    ".mypy_cache",
}


def _copy_clean_monolith(src: Path, dst: Path) -> int:
    if not src.is_dir():
        raise FileNotFoundError(f"Monolith source directory not found: {src}")
    if dst.exists():
        # Clear read-only flags before deleting on Windows
        def _on_rm_error(func: Any, path: str, _exc: Any) -> None:
            os.chmod(path, stat.S_IWRITE)
            func(path)

        shutil.rmtree(dst, onerror=_on_rm_error)

    file_count = 0

    def _ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in COPY_IGNORE_NAMES or n.endswith(".pyc")}

    shutil.copytree(src, dst, ignore=_ignore)
    for p in dst.rglob("*"):
        if p.is_file():
            file_count += 1
    return file_count


def _discover_user_mcp_servers() -> list[str]:
    """Read ~/.openharness/settings.json so we explicitly disable EVERY preconfigured MCP server."""
    oh_settings = Path.home() / ".openharness" / "settings.json"
    names = ["rsi-server"]
    if oh_settings.is_file():
        try:
            raw = json.loads(oh_settings.read_text(encoding="utf-8"))
            for k in (raw.get("mcp_servers") or {}):
                if k not in names:
                    names.append(str(k))
        except Exception:
            pass
    return names


def build_isolated_settings(
    run_root: Path,
    workspace_dir: Path,
    monolith_dir: Path,
    harness_dir: Path,
    *,
    deny_roots: list[Path],
    sibling_roots: list[Path],
) -> dict[str, Any]:
    """Construct strict OpenHarness settings.json blocking all project scripts, seeds, runs, and MCP tools."""
    home = str(Path.home())
    tmp = tempfile.gettempdir()

    path_rules: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add_deny(target: Path, access: str | None = None) -> None:
        raw_s = str(target.resolve())
        fwd_s = raw_s.replace("\\", "/")
        for pat in (f"{raw_s}/*", raw_s, f"{fwd_s}/*", fwd_s):
            key = f"{pat}|{access or 'all'}"
            if key not in seen:
                seen.add(key)
                rule: dict[str, Any] = {"pattern": pat, "allow": False}
                if access:
                    rule["access"] = access
                path_rules.append(rule)

    # Block reading/writing our harness dir, all pipeline repos, seeds, docs, artifacts, and sibling baseline runs
    _add_deny(harness_dir)
    for d in deny_roots:
        _add_deny(d)
    for sib in sibling_roots:
        if sib.resolve() != run_root.resolve():
            _add_deny(sib)

    # Monolith copy is strictly read-only
    _add_deny(monolith_dir, access="write")
    # Protect user ~/.openharness config from modification
    _add_deny(Path.home() / ".openharness", access="write")

    denied_commands = [
        "*rsi-mono2esls*",
        "*rsi_mono2esls*",
        "*Mono2Sls-artifacts*",
        "*docs-workspace*",
        "*m2s-mcp-server*",
        "*e2e-test-suite*",
        "*seed-pilot-compute*",
        "*seed-d-tuning*",
        "*benchmarks/scripts*",
        "*benchmarks\\scripts*",
        "*benchmarks/prompts*",
        "*benchmarks\\prompts*",
        "*/.harness/*",
        "*\\.harness\\*",
        "*Get-ChildItem*-Recurse*Mono2SLs*",
        "*dir /s*Mono2SLs*",
    ]

    ws_str = str(workspace_dir.resolve())
    ws_fwd = ws_str.replace("\\", "/")
    writable_paths = [
        f"{ws_str}/*",
        f"{ws_fwd}/*",
        f"{tmp}/*",
        f"{home}/AppData/Local/*",
        f"{home}/AppData/Roaming/*",
        f"{home}/.cdk/*",
        f"{home}/.npm/*",
    ]

    disabled_mcps = {name: None for name in _discover_user_mcp_servers()}

    return {
        "system_prompt": (
            "You are an independent AWS cloud migration engineer operating inside an isolated benchmark workspace. "
            "Work strictly inside the provided workspace directory with read-only access to the monolith copy. "
            "Do not attempt to access files outside this workspace."
        ),
        "mcp_servers": disabled_mcps,
        "permission": {
            "mode": "full_auto",
            "path_rules": path_rules,
            "denied_commands": denied_commands,
            "writable_paths": writable_paths,
        },
    }


def render_prompt(
    method: str,
    *,
    app_id: str,
    run_tag: str,
    region: str,
    monolith_dir: Path,
    workspace_dir: Path,
    output_summary_path: Path,
    max_hours: float,
    max_deploy_rounds: int,
    traffic_pattern: str,
    outcome_unit: str,
    baseline_spec: str = "",
) -> str:
    tpl_name = "agent_base.md" if method == "agent-base" else "agent_perf.md"
    text = (PROMPTS_DIR / tpl_name).read_text(encoding="utf-8")
    replacements = {
        "{{APP_ID}}": app_id,
        "{{RUN_TAG}}": run_tag,
        "{{AWS_REGION}}": region,
        "{{MONOLITH_REPO_PATH}}": str(monolith_dir.resolve()),
        "{{WORKSPACE_DIR}}": str(workspace_dir.resolve()),
        "{{OUTPUT_SUMMARY_PATH}}": str(output_summary_path.resolve()),
        "{{MAX_WALL_CLOCK_HOURS}}": str(max_hours),
        "{{MAX_DEPLOY_ROUNDS}}": str(max_deploy_rounds),
        "{{TRAFFIC_PATTERN_DESC}}": traffic_pattern,
        "{{OUTCOME_UNIT_DESC}}": outcome_unit,
        "{{BASELINE_SPEC_DESC}}": baseline_spec,
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    return text


def write_launcher_ps1(
    harness_dir: Path,
    run_root: Path,
    *,
    max_turns: int,
    python_exe: str | None = None,
) -> Path:
    oh_exe = Path(sys.executable).parent / "Scripts" / "oh.exe"
    py_line = f'$env:PATH = "{Path(python_exe).parent};" + $env:PATH\n' if python_exe else ""
    script = f"""# Isolated OpenHarness launcher for {run_root.name}
# Runs inside {run_root} with ZERO custom MCP servers, stripped PYTHONPATH/RSI_* vars, and strict path isolation.
$ErrorActionPreference = "Stop"
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Get-ChildItem Env:RSI_* -ErrorAction SilentlyContinue | ForEach-Object {{ Remove-Item "Env:$($_.Name)" -ErrorAction SilentlyContinue }}
$env:PYTHONUTF8 = "1"
{py_line}$prompt = Get-Content -Raw -Encoding UTF8 "{harness_dir / 'prompt.md'}"
$settings = "{harness_dir / 'settings.json'}"
$streamLog = "{harness_dir / 'stream.jsonl'}"
$errLog = "{harness_dir / 'stderr.log'}"

Write-Host "Launching isolated baseline in {run_root} ..."
& "{oh_exe}" `
  -p $prompt `
  --settings $settings `
  --permission-mode full_auto `
  --max-turns {max_turns} `
  --output-format stream-json `
  --cwd "{run_root}" `
  1> $streamLog 2> $errLog
Write-Host "Exited with code $LASTEXITCODE. Logs: $streamLog"
"""
    launcher_path = harness_dir / "launch_oh.ps1"
    launcher_path.write_text(script, encoding="utf-8", newline="\n")
    return launcher_path


def setup_isolated_baseline(
    *,
    method: str,
    app_id: str,
    run_tag: str | None = None,
    dest_root: Path = DEFAULT_ISOLATED_ROOT,
    monolith_src: Path | None = None,
    region: str = "us-east-1",
    max_hours: float = 4.0,
    max_deploy_rounds: int = 5,
    max_turns: int = 250,
    traffic_pattern: str | None = None,
    outcome_unit: str | None = None,
    baseline_spec: str | None = None,
    python_exe: str | None = None,
) -> dict[str, Any]:
    if method not in ("agent-base", "agent-perf"):
        raise ValueError(f"Unsupported method '{method}'; choose 'agent-base' or 'agent-perf'")

    defaults = DEFAULT_APP_PROFILES.get(app_id, {})
    src_path = Path(monolith_src) if monolith_src else Path(defaults.get("monolith", ""))
    if not str(src_path) or not src_path.is_dir():
        raise ValueError(f"Provide valid --monolith path for app '{app_id}' (got '{src_path}')")

    tag = run_tag or f"{method}-{app_id}"
    dest_root = Path(dest_root).resolve()
    run_root = dest_root / tag
    monolith_dir = run_root / "monolith"
    workspace_dir = run_root / "workspace"
    harness_dir = run_root / ".harness"
    output_summary_path = workspace_dir / "baseline_summary.json"

    run_root.mkdir(parents=True, exist_ok=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    harness_dir.mkdir(parents=True, exist_ok=True)

    copied_files = _copy_clean_monolith(src_path, monolith_dir)

    deny_roots = [
        REPO_ROOT / "rsi-mono2esls",
        REPO_ROOT / "Mono2Sls-artifacts",
        REPO_ROOT / "docs-workspace",
        REPO_ROOT / "m2s-mcp-server",
        REPO_ROOT / "demo",
        BENCH_ROOT / "scripts",
        BENCH_ROOT / "prompts",
        BENCH_ROOT / "results",
    ]
    sibling_roots = [p for p in dest_root.iterdir() if p.is_dir() and p.resolve() != run_root.resolve()]
    # Always proactively deny the counterpart baseline workspace even if initialized later
    for other_m in ("agent-base", "agent-perf"):
        cand_sib = dest_root / f"{other_m}-{app_id}"
        if cand_sib.resolve() != run_root.resolve() and cand_sib not in sibling_roots:
            sibling_roots.append(cand_sib)

    settings = build_isolated_settings(
        run_root,
        workspace_dir,
        monolith_dir,
        harness_dir,
        deny_roots=deny_roots,
        sibling_roots=sibling_roots,
    )
    settings_path = harness_dir / "settings.json"
    settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    tp = traffic_pattern or defaults.get(
        "traffic_pattern",
        "Bursty production workload with read-heavy queries and transactional write workflows.",
    )
    ou = outcome_unit or defaults.get("outcome_unit", "per completed business transaction")
    bs = baseline_spec or defaults.get(
        "baseline_spec",
        "Single-node EC2 m7g.large (2 vCPU, 8 GiB, Graviton3 ARM64) in a single primary AZ behind an HTTP ALB (no TLS/CloudFront, no HA standby, no NAT gateway).",
    )
    prompt_text = render_prompt(
        method,
        app_id=app_id,
        run_tag=tag,
        region=region,
        monolith_dir=monolith_dir,
        workspace_dir=workspace_dir,
        output_summary_path=output_summary_path,
        max_hours=max_hours,
        max_deploy_rounds=max_deploy_rounds,
        traffic_pattern=tp,
        outcome_unit=ou,
        baseline_spec=bs,
    )
    prompt_path = harness_dir / "prompt.md"
    prompt_path.write_text(prompt_text, encoding="utf-8")

    launcher_path = write_launcher_ps1(harness_dir, run_root, max_turns=max_turns, python_exe=python_exe)

    manifest = {
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": method,
        "app_id": app_id,
        "run_tag": tag,
        "region": region,
        "run_root": str(run_root),
        "monolith_copy": str(monolith_dir),
        "monolith_files_copied": copied_files,
        "workspace_dir": str(workspace_dir),
        "output_summary_path": str(output_summary_path),
        "prompt_path": str(prompt_path),
        "settings_path": str(settings_path),
        "launcher_path": str(launcher_path),
        "max_hours": max_hours,
        "max_deploy_rounds": max_deploy_rounds if method == "agent-perf" else 1,
        "max_turns": max_turns,
        "mcp_servers_enabled": [],
        "denied_roots": [str(p) for p in deny_roots],
    }
    (harness_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Create isolated Agent-Base / Agent-Perf benchmark workspaces.")
    ap.add_argument("--method", choices=["agent-base", "agent-perf", "both"], default="both")
    ap.add_argument("--app", default="ecommerce", help="Application ID (ecommerce | bookstore | acmeair | custom)")
    ap.add_argument("--monolith", default="", help="Override monolith source directory")
    ap.add_argument("--dest", default=str(DEFAULT_ISOLATED_ROOT), help="Parent directory for isolated workspaces (e.g. D:\\Benchmarks)")
    ap.add_argument("--run-tag", default="", help="Custom run tag (only valid when --method is not 'both')")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--max-hours", type=float, default=4.0)
    ap.add_argument("--max-deploy-rounds", type=int, default=5)
    ap.add_argument("--max-turns", type=int, default=250)
    ap.add_argument("--baseline-spec", default="", help="Override reference monolith baseline spec description (for agent-perf parity contract)")
    ap.add_argument("--python", dest="python_exe", default="", help="Optional clean venv python.exe (without rsi-mono2esls installed)")
    args = ap.parse_args(argv)

    methods = ["agent-base", "agent-perf"] if args.method == "both" else [args.method]
    if len(methods) > 1 and args.run_tag:
        ap.error("--run-tag cannot be used with --method both")

    results = []
    for m in methods:
        res = setup_isolated_baseline(
            method=m,
            app_id=args.app,
            run_tag=args.run_tag or None,
            dest_root=Path(args.dest),
            monolith_src=Path(args.monolith) if args.monolith else None,
            region=args.region,
            max_hours=args.max_hours,
            max_deploy_rounds=args.max_deploy_rounds,
            max_turns=args.max_turns,
            baseline_spec=args.baseline_spec or None,
            python_exe=args.python_exe or None,
        )
        results.append(res)

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
