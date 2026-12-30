"""V3-OPT-2: Built-in Q4.7 Minimal Bundler & Dependency Closure Validator Scaffold Generator.

Eliminates manual hand-written `tools/bundle.cjs` / `tools/bundle.py` boilerplate bugs observed in
bookstore-live-01 (builtin modules mistakenly flagged as third-party, missing per-entry neverBundle
overrides, UTF-8 BOM breaking JSON.parse on Windows, and Windows/Linux path case mismatches).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_NODE_NEVER_BUNDLE = [
    "aws-sdk",
    "@aws-sdk/*",
    "aws-cdk-lib",
    "constructs",
    "esbuild",
    "typescript",
    "jest",
    "vitest",
    "mocha",
    "nodemon",
]

DEFAULT_PYTHON_NEVER_BUNDLE = [
    "boto3",
    "botocore",
    "s3transfer",
    "jmespath",
    "pytest",
    "aws_cdk",
    "constructs",
    "mypy",
    "ruff",
]

_NODE_BUNDLE_CJS = r"""#!/usr/bin/env node
'use strict';

/**
 * RSI-Mono2eSLS Built-in Q4.7 Minimal Bundler & Dependency Closure Validator (Node.js CJS/ESM).
 * Features:
 *  - Automatically excludes all Node.js core modules via `module.builtinModules` (bare & `node:` prefixed)
 *  - Supports global `neverBundle` + per-entry `neverBundle` and `allowBundle` override allowlist
 *  - Enforces UTF-8 without BOM across all JS/CJS/MJS/JSON files (prevents Windows JSON.parse crashes)
 *  - Verifies exact Linux case-sensitive relative path resolution on case-insensitive Windows FS
 *  - Copies only reachable per-entry files into dist/<entry>/ and writes report to os.tmpdir()/rsi_bundle_report.json (V9-OPT-5: never dirties tools/)
 */
const fs = require('fs');
const os = require('os');
const path = require('path');
const { builtinModules } = require('module');

const REPO_ROOT = path.resolve(__dirname, '..');
const MANIFEST_PATH = path.join(__dirname, 'bundle-manifest.json');
const REPORT_PATH = path.join(os.tmpdir(), 'rsi_bundle_report.json');

const BUILTIN_SET = new Set();
for (const mod of builtinModules) {
  BUILTIN_SET.add(mod);
  BUILTIN_SET.add(mod.startsWith('node:') ? mod.slice(5) : `node:${mod}`);
}

function readUtf8NoBom(filePath) {
  const buf = fs.readFileSync(filePath);
  const hasBom = buf.length >= 3 && buf[0] === 0xef && buf[1] === 0xbb && buf[2] === 0xbf;
  return { text: buf.toString('utf8').replace(/^\uFEFF/, ''), hasBom };
}

function writeUtf8NoBom(filePath, text) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, Buffer.from(text, 'utf8'));
}

function matchesPattern(pkgName, pattern) {
  if (pattern.endsWith('/*')) {
    const prefix = pattern.slice(0, -1);
    return pkgName.startsWith(prefix);
  }
  return pkgName === pattern || pkgName.startsWith(`${pattern}/`);
}

function extractPackageRoot(spec) {
  if (spec.startsWith('@')) {
    const parts = spec.split('/');
    return parts.length >= 2 ? `${parts[0]}/${parts[1]}` : spec;
  }
  return spec.split('/')[0];
}

function checkExactCasePath(absPath) {
  const rel = path.relative(REPO_ROOT, absPath);
  if (rel.startsWith('..') || path.isAbsolute(rel)) return { ok: true };
  let cur = REPO_ROOT;
  for (const seg of rel.split(path.sep)) {
    if (!seg || seg === '.') continue;
    let entries;
    try {
      entries = fs.readdirSync(cur);
    } catch {
      return { ok: false, mismatch: `missing directory: ${cur}` };
    }
    if (!entries.includes(seg)) {
      const ci = entries.find((e) => e.toLowerCase() === seg.toLowerCase());
      return {
        ok: false,
        mismatch: ci
          ? `case mismatch in ${cur}: referenced '${seg}' but on-disk is '${ci}'`
          : `missing segment '${seg}' in ${cur}`,
      };
    }
    cur = path.join(cur, seg);
  }
  return { ok: true };
}

function resolveLocalImport(fromFile, spec) {
  const base = path.resolve(path.dirname(fromFile), spec);
  const candidates = [
    base,
    `${base}.js`,
    `${base}.cjs`,
    `${base}.mjs`,
    `${base}.json`,
    path.join(base, 'index.js'),
    path.join(base, 'index.cjs'),
    path.join(base, 'index.mjs'),
  ];
  for (const cand of candidates) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) {
      return cand;
    }
  }
  return null;
}

function extractSpecifiers(code) {
  const specs = new Set();
  const patterns = [
    /require\s*\(\s*['"]([^'"]+)['"]\s*\)/g,
    /import\s+(?:[^'"]+?\s+from\s+)?['"]([^'"]+)['"]/g,
    /export\s+(?:[^'"]+?\s+from\s+)['"]([^'"]+)['"]/g,
    /import\s*\(\s*['"]([^'"]+)['"]\s*\)/g,
  ];
  for (const re of patterns) {
    let m;
    while ((m = re.exec(code)) !== null) {
      if (m[1]) specs.add(m[1]);
    }
  }
  return Array.from(specs);
}

function main() {
  const args = new Set(process.argv.slice(2));
  const checkOnly = args.has('--check');

  if (!fs.existsSync(MANIFEST_PATH)) {
    console.error(`Missing manifest: ${MANIFEST_PATH}`);
    process.exit(1);
  }
  const manifestRaw = readUtf8NoBom(MANIFEST_PATH);
  const violations = [];
  if (manifestRaw.hasBom) {
    violations.push({ entry: '_manifest', type: 'utf8_bom', message: 'tools/bundle-manifest.json has UTF-8 BOM' });
  }
  const manifest = JSON.parse(manifestRaw.text);
  const globalNever = Array.isArray(manifest.globalNeverBundle) ? manifest.globalNeverBundle : [];
  const entries = Array.isArray(manifest.entries) ? manifest.entries : [];

  const entryReports = [];
  for (const entry of entries) {
    const entryName = String(entry.name || entry.id || 'unnamed');
    const entryRel = String(entry.entry || '');
    const entryAbs = path.resolve(REPO_ROOT, entryRel);
    const allowBundle = new Set(Array.isArray(entry.allowBundle) ? entry.allowBundle : []);
    const neverList = [
      ...globalNever.filter((p) => !allowBundle.has(p)),
      ...(Array.isArray(entry.neverBundle) ? entry.neverBundle : []),
    ];

    if (!fs.existsSync(entryAbs)) {
      violations.push({ entry: entryName, type: 'missing_entry', message: `Entry file not found: ${entryRel}` });
      continue;
    }

    const visited = new Set();
    const queue = [entryAbs];
    const thirdParty = new Set();
    const builtinsUsed = new Set();

    while (queue.length > 0) {
      const cur = queue.shift();
      if (visited.has(cur)) continue;
      visited.add(cur);

      const caseChk = checkExactCasePath(cur);
      if (!caseChk.ok) {
        violations.push({ entry: entryName, type: 'case_mismatch', file: path.relative(REPO_ROOT, cur), message: caseChk.mismatch });
      }

      const { text, hasBom } = readUtf8NoBom(cur);
      if (hasBom) {
        violations.push({ entry: entryName, type: 'utf8_bom', file: path.relative(REPO_ROOT, cur), message: 'File contains UTF-8 BOM' });
      }

      if (cur.endsWith('.json')) {
        try {
          JSON.parse(text);
        } catch (err) {
          violations.push({ entry: entryName, type: 'invalid_json', file: path.relative(REPO_ROOT, cur), message: String(err.message) });
        }
        continue;
      }

      for (const spec of extractSpecifiers(text)) {
        if (spec.startsWith('.') || spec.startsWith('/')) {
          const resolved = resolveLocalImport(cur, spec);
          if (!resolved) {
            violations.push({
              entry: entryName,
              type: 'unresolved_local',
              file: path.relative(REPO_ROOT, cur),
              message: `Cannot resolve local import '${spec}'`,
            });
          } else {
            queue.push(resolved);
          }
          continue;
        }
        const rootPkg = extractPackageRoot(spec);
        if (BUILTIN_SET.has(spec) || BUILTIN_SET.has(rootPkg)) {
          builtinsUsed.add(spec);
          continue;
        }
        thirdParty.add(rootPkg);
        const blocked = neverList.some((pat) => matchesPattern(spec, pat) || matchesPattern(rootPkg, pat));
        const allowed = Array.from(allowBundle).some((pat) => matchesPattern(spec, pat) || matchesPattern(rootPkg, pat));
        if (blocked && !allowed) {
          violations.push({
            entry: entryName,
            type: 'never_bundle_violation',
            file: path.relative(REPO_ROOT, cur),
            message: `Disallowed package '${spec}' (matched neverBundle; add to entry.allowBundle if intentional)`,
          });
        }
      }
    }

    const outDir = path.resolve(REPO_ROOT, entry.outDir || path.join('dist', entryName));
    if (!checkOnly) {
      fs.rmSync(outDir, { recursive: true, force: true });
      for (const f of visited) {
        const rel = path.relative(REPO_ROOT, f);
        const dest = path.join(outDir, rel);
        fs.mkdirSync(path.dirname(dest), { recursive: true });
        fs.copyFileSync(f, dest);
      }
    }

    entryReports.push({
      name: entryName,
      entry: entryRel,
      outDir: path.relative(REPO_ROOT, outDir),
      localFileCount: visited.size,
      thirdPartyPackages: Array.from(thirdParty).sort(),
      builtinsExcluded: Array.from(builtinsUsed).sort(),
    });
  }

  const report = {
    ok: violations.length === 0,
    runtime: 'nodejs',
    checkOnly,
    entriesChecked: entryReports.length,
    violationCount: violations.length,
    violations,
    entries: entryReports,
  };
  writeUtf8NoBom(REPORT_PATH, JSON.stringify(report, null, 2) + '\n');

  if (violations.length > 0) {
    console.error(`Bundle validation FAILED with ${violations.length} violation(s). See ${REPORT_PATH}.`);
    for (const v of violations.slice(0, 20)) {
      console.error(`  [${v.entry}] ${v.type}: ${v.message}`);
    }
    process.exit(1);
  }
  console.log(`Bundle validation PASSED (${entryReports.length} entries, 0 violations).`);
  process.exit(0);
}

main();
"""

_PYTHON_BUNDLE_PY = r'''#!/usr/bin/env python3
"""RSI-Mono2eSLS Built-in Q4.7 Minimal Bundler & Dependency Closure Validator (Python 3).

Features:
  - Automatically excludes all Python standard library modules via `sys.stdlib_module_names`
  - Supports global `neverBundle` + per-entry `neverBundle` and `allowBundle` override allowlist
  - Enforces UTF-8 without BOM across all .py/.json files
  - Verifies exact Linux case-sensitive module paths on Windows FS
  - Writes UTF-8 (no BOM) report to tempfile/rsi_bundle_report.json (V9-OPT-5: never dirties tools/) and copies minimal closure into dist/<entry>/
"""
from __future__ import annotations

import ast
import json
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = Path(__file__).resolve().parent / "bundle-manifest.json"
REPORT_PATH = Path(tempfile.gettempdir()) / "rsi_bundle_report.json"
STDLIB = set(getattr(sys, "stdlib_module_names", set())) | set(sys.builtin_module_names)


def _read_no_bom(path: Path) -> tuple[str, bool]:
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = (raw[3:] if has_bom else raw).decode("utf-8")
    return text, has_bom


def _check_exact_case(abs_path: Path) -> tuple[bool, str]:
    try:
        rel = abs_path.relative_to(REPO_ROOT)
    except ValueError:
        return True, ""
    cur = REPO_ROOT
    for part in rel.parts:
        entries = [p.name for p in cur.iterdir()] if cur.is_dir() else []
        if part not in entries:
            ci = next((e for e in entries if e.lower() == part.lower()), None)
            if ci:
                return False, f"case mismatch in {cur}: referenced '{part}' but on-disk is '{ci}'"
            return False, f"missing segment '{part}' in {cur}"
        cur = cur / part
    return True, ""


def _resolve_local_module(mod_name: str, base_dirs: list[Path]) -> Path | None:
    rel_parts = mod_name.split(".")
    for base in base_dirs:
        cand_py = base.joinpath(*rel_parts).with_suffix(".py")
        if cand_py.is_file():
            return cand_py
        cand_pkg = base.joinpath(*rel_parts) / "__init__.py"
        if cand_pkg.is_file():
            return cand_pkg
    return None


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    if not MANIFEST_PATH.is_file():
        print(f"Missing manifest: {MANIFEST_PATH}", file=sys.stderr)
        return 1

    m_text, m_bom = _read_no_bom(MANIFEST_PATH)
    violations: list[dict[str, str]] = []
    if m_bom:
        violations.append({"entry": "_manifest", "type": "utf8_bom", "message": "tools/bundle-manifest.json has UTF-8 BOM"})
    manifest = json.loads(m_text)
    global_never = list(manifest.get("globalNeverBundle") or [])
    entries = list(manifest.get("entries") or [])

    entry_reports: list[dict] = []
    for entry in entries:
        name = str(entry.get("name") or entry.get("id") or "unnamed")
        entry_rel = str(entry.get("entry") or "")
        entry_abs = (REPO_ROOT / entry_rel).resolve()
        allow_bundle = set(entry.get("allowBundle") or [])
        never_set = {p for p in global_never if p not in allow_bundle} | set(entry.get("neverBundle") or [])

        if not entry_abs.is_file():
            violations.append({"entry": name, "type": "missing_entry", "message": f"Entry file not found: {entry_rel}"})
            continue

        visited: set[Path] = set()
        queue: list[Path] = [entry_abs]
        third_party: set[str] = set()
        stdlib_used: set[str] = set()
        search_dirs = [REPO_ROOT, entry_abs.parent]

        while queue:
            cur = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)

            ok_case, msg = _check_exact_case(cur)
            if not ok_case:
                violations.append({"entry": name, "type": "case_mismatch", "file": str(cur.relative_to(REPO_ROOT)), "message": msg})

            text, has_bom = _read_no_bom(cur)
            if has_bom:
                violations.append({"entry": name, "type": "utf8_bom", "file": str(cur.relative_to(REPO_ROOT)), "message": "File contains UTF-8 BOM"})

            try:
                tree = ast.parse(text, filename=str(cur))
            except SyntaxError as exc:
                violations.append({"entry": name, "type": "syntax_error", "file": str(cur.relative_to(REPO_ROOT)), "message": str(exc)})
                continue

            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        rel_base = cur.parent
                        for _ in range(node.level - 1):
                            rel_base = rel_base.parent
                        if node.module:
                            loc = _resolve_local_module(node.module, [rel_base])
                            if loc:
                                queue.append(loc)
                        continue
                    if node.module:
                        mods = [node.module]

                for mod in mods:
                    top = mod.split(".")[0]
                    if top in STDLIB:
                        stdlib_used.add(top)
                        continue
                    loc = _resolve_local_module(mod, search_dirs)
                    if loc is not None:
                        queue.append(loc)
                        continue
                    third_party.add(top)
                    if top in never_set and top not in allow_bundle:
                        violations.append({
                            "entry": name,
                            "type": "never_bundle_violation",
                            "file": str(cur.relative_to(REPO_ROOT)),
                            "message": f"Disallowed package '{top}' (add to entry.allowBundle if intentional)",
                        })

        out_dir = (REPO_ROOT / (entry.get("outDir") or f"dist/{name}")).resolve()
        if not check_only:
            if out_dir.exists():
                shutil.rmtree(out_dir)
            for f in visited:
                dest = out_dir / f.relative_to(REPO_ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)

        entry_reports.append({
            "name": name,
            "entry": entry_rel,
            "outDir": str(out_dir.relative_to(REPO_ROOT)).replace("\\", "/"),
            "localFileCount": len(visited),
            "thirdPartyPackages": sorted(third_party),
            "stdlibExcluded": sorted(stdlib_used),
        })

    # V12.1: Optional offline Lambda import smoke (--smoke-import) catches `pip install --no-deps`
    # missing transitive deps (e.g. typing_extensions, certifi) before deploying to AWS.
    if "--smoke-import" in sys.argv[1:]:
        import os
        import subprocess
        for entry in entries:
            name = str(entry.get("name") or entry.get("id") or "unnamed")
            mod_name = str(entry.get("importModule") or "")
            asset_dir = (REPO_ROOT / (entry.get("assetDir") or entry.get("outDir") or f"dist/{name}")).resolve()
            if not mod_name:
                entry_rel = str(entry.get("entry") or "")
                if entry_rel.endswith(".py"):
                    mod_name = Path(entry_rel).stem
            if not mod_name or not asset_dir.is_dir():
                continue
            env = dict(os.environ)
            env["AWS_EC2_METADATA_DISABLED"] = "true"
            env["PYTHONPATH"] = str(asset_dir) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            proc = subprocess.run(
                [sys.executable, "-c", f"import importlib; importlib.import_module({mod_name!r})"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                violations.append({
                    "entry": name,
                    "type": "smoke_import_failed",
                    "message": (proc.stderr or proc.stdout).strip()[:500],
                })

    report = {
        "ok": len(violations) == 0,
        "runtime": "python",
        "checkOnly": check_only,
        "entriesChecked": len(entry_reports),
        "violationCount": len(violations),
        "violations": violations,
        "entries": entry_reports,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if violations:
        print(f"Bundle validation FAILED with {len(violations)} violation(s). See {REPORT_PATH}.", file=sys.stderr)
        return 1
    print(f"Bundle validation PASSED ({len(entry_reports)} entries, 0 violations).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def generate_bundler_scaffold(
    repo_dir: Path,
    runtime: str = "nodejs",
    *,
    entries: list[dict[str, Any]] | None = None,
    never_bundle_global: list[str] | None = None,
) -> dict[str, Any]:
    """V3-OPT-2: Generate standardized Q4.7 minimal bundler + validator under ``repo_dir/tools/``."""
    root = Path(repo_dir)
    tools_dir = root / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)

    rt_norm = (runtime or "nodejs").strip().lower()
    is_python = rt_norm.startswith("py")

    if is_python:
        script_name = "bundle.py"
        script_path = tools_dir / script_name
        script_path.write_text(_PYTHON_BUNDLE_PY, encoding="utf-8")
        default_never = list(DEFAULT_PYTHON_NEVER_BUNDLE)
        run_cmd = "python tools/bundle.py"
        check_cmd = "python tools/bundle.py --check"
    else:
        script_name = "bundle.cjs"
        script_path = tools_dir / script_name
        script_path.write_text(_NODE_BUNDLE_CJS, encoding="utf-8")
        default_never = list(DEFAULT_NODE_NEVER_BUNDLE)
        run_cmd = "node tools/bundle.cjs"
        check_cmd = "node tools/bundle.cjs --check"

    manifest = {
        "runtime": "python" if is_python else "nodejs",
        "globalNeverBundle": list(never_bundle_global) if never_bundle_global is not None else default_never,
        "entries": list(entries or []),
    }
    manifest_path = tools_dir / "bundle-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "runtime": manifest["runtime"],
        "repo_dir": str(root),
        "files": [f"tools/{script_name}", "tools/bundle-manifest.json"],
        "run_cmd": run_cmd,
        "check_cmd": check_cmd,
    }


def check_pip_dep_closure(asset_dir: Path, *, ignored_packages: set[str] | None = None) -> dict[str, Any]:
    """V12.1: Statically inspect ``*.dist-info/METADATA`` in a staged Python Lambda asset dir.

    Catches missing transitive dependencies omitted by ``pip install --no-deps`` (e.g.
    ``typing_extensions`` or ``certifi``) in milliseconds without importing handler code.
    """
    import re

    root = Path(asset_dir)
    if not root.is_dir():
        return {"ok": False, "asset_dir": str(root), "installed": [], "missing": [], "error": "directory not found"}

    def _norm(pkg: str) -> str:
        return re.sub(r"[-_.]+", "-", pkg.strip()).lower()

    ignored = {_norm(p) for p in (ignored_packages or set(DEFAULT_PYTHON_NEVER_BUNDLE))}
    installed: set[str] = set()
    requires: list[tuple[str, str]] = []

    for dist in sorted(root.glob("*.dist-info")):
        meta = dist / "METADATA"
        if not meta.is_file():
            continue
        text = meta.read_text(encoding="utf-8", errors="ignore")
        pkg_name = dist.name.split("-")[0]
        for line in text.splitlines():
            if line.startswith("Name:"):
                pkg_name = line.split(":", 1)[1].strip()
                break
        norm_pkg = _norm(pkg_name)
        installed.add(norm_pkg)
        for line in text.splitlines():
            if not line.startswith("Requires-Dist:"):
                continue
            spec = line.split(":", 1)[1].strip()
            # Skip optional extras and conditional markers (e.g., python_version < "3.8")
            if ";" in spec:
                spec_pkg, marker = spec.split(";", 1)
                if "extra" in marker.lower():
                    continue
                spec = spec_pkg.strip()
            m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
            if m:
                requires.append((norm_pkg, _norm(m.group(1))))

    missing_map: dict[str, list[str]] = {}
    for parent, dep in requires:
        if dep in installed or dep in ignored:
            continue
        missing_map.setdefault(dep, [])
        if parent not in missing_map[dep]:
            missing_map[dep].append(parent)

    missing = [{"package": k, "required_by": v} for k, v in sorted(missing_map.items())]
    return {
        "ok": len(missing) == 0,
        "asset_dir": str(root),
        "installed": sorted(installed),
        "missing": missing,
    }
