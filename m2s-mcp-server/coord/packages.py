"""Work packages: the deterministic split of a monolith's endpoints (v3 M2/W2.4).

PIPELINE_V3_PLAN.md §4.9 and PIPELINE_V3_EXPLORATION.md §3.6 define the rules.
Grouping only affects efficiency and annotation consistency; correctness is
checked per endpoint and by the global judge, so a heuristic is fine as long as
it is deterministic and every decision is recorded in `reasons` / `merge_log`.

Rules implemented here (1-6, 8):
 1. operational endpoints (status/health/check/metrics/config/loader/admin/
    stream, no login, no business writes) become one package;
 2. login/registration/session endpoints become one identity package;
 3. remaining business endpoints start as URL-first-segment groups and merge
    through affinity: a shared non-hub table, helper, or file, or a request /
    path field that names another group's entity;
 4. packages are sized by an estimated line count (handler + reachable
    helpers); oversize groups are split by weakest affinity, unconnected small
    groups are folded into the smallest neighbour;
 5. code used by 2+ packages is listed as shared_code (one F2:shared task);
 6. an application with fewer than 10 endpoints gets at most two packages;
 8. `impl_packages` stays null here; S1 fills it from the blueprint's domains.

Rule 7 (regroup after J3, using per-case coverage) needs J2 coverage data and
is not part of W2.4.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# One recipe currently produces one local three-service bundle, not Lambda images.
LOCAL_IMAGE = "local-image"
IMAGE_GENERATED_PATHS = ("output/images", "storage/image_build.json",
                         "storage/local_hybrid.json", "verification/local-hybrid.lock")


def local_image_package(ws: Path) -> str | None:
    """Validate opt-in artifact metadata; legacy package maps keep their meaning."""
    path = Path(ws) / "storage/work_packages.json"
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    plan = json.loads(text)
    # Legacy untyped package files retain their original JSON reader semantics.
    if not isinstance(plan, dict):
        return None
    if '"artifact_type"' in text:
        plan = read_scope_document(path)
    impl = plan.get("impl_packages")
    if not isinstance(impl, dict):
        return None
    images = []
    for pid, info in impl.items():
        if not isinstance(info, dict) or "artifact_type" not in info:
            continue
        kind = info["artifact_type"]
        if kind not in ("zip", LOCAL_IMAGE):
            raise ValueError(f"impl_packages[{pid}]: unsupported artifact_type {kind!r}")
        if kind == LOCAL_IMAGE:
            images.append(pid)
    if not images:
        return None
    if len(images) != 1 or len(impl) != 1:
        raise ValueError("local-image currently requires exactly one implementation package/bundle")
    pid = images[0]
    if not isinstance(pid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", pid) or pid == "shared":
        raise ValueError("local-image package id must be a safe non-shared task identifier")
    functions = impl[pid].get("functions")
    if not isinstance(functions, list) or not functions or not all(isinstance(f, str) and f for f in functions):
        raise ValueError("local-image requires a non-empty function set")
    if load_migration_scope(ws) is None:
        raise ValueError("local-image requires an explicit migration_scope")
    if not (Path(ws) / "storage/image_recipe.json").is_file():
        raise ValueError("local-image requires a prepared storage/image_recipe.json")
    return pid


def local_image_identity(ws: Path) -> dict[str, Any] | None:
    pid = local_image_package(ws)
    if pid is None:
        return None
    info = read_scope_document(Path(ws) / "storage/work_packages.json")["impl_packages"][pid]
    return {"package": pid, "dir": re.sub(r"[^a-z0-9_]+", "_", str(info.get("dir") or pid).lower()),
            "functions": list(info["functions"])}


def _image_source(path: str) -> Path:
    from image_artifacts import linked
    source = Path(path)
    if not source.is_absolute() or not source.is_file() or any(linked(p) for p in (source, *source.parents)):
        raise ValueError("image source must be an absolute regular file without linked ancestors")
    return source.resolve()


def capture_image_inputs(ws: Path, task: str, identity: dict, closed: list[str]) -> str:
    """Dispatcher-only snapshot of prepared inputs, before the image worker starts."""
    from image_artifacts import digest, owned
    from coord.tools import write_json_atomic
    ws = Path(ws).resolve()
    path = ws / "coord/image_inputs" / (task + ".json")
    owned(ws, path)
    recipe = read_scope_document(ws / "storage/image_recipe.json")
    files = recipe.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("prepared image recipe must contain input files")
    allowed_root = ws / "output/image_sources" / identity["dir"]
    inputs = []
    for item in files:
        source = _image_source(item["source"])
        if (source.is_relative_to(ws) and not source.is_relative_to(allowed_root)) or any(
                source.is_relative_to(Path(root).resolve()) for root in closed):
            raise ValueError("prepared image source is outside the worker's readable inputs")
        if digest(source) != item.get("sha256"):
            raise ValueError("prepared image source digest differs")
        inputs.append({"source": str(source), "sha256": item["sha256"]})
    write_json_atomic(path, {"identity": identity, "inputs": inputs})
    return digest(path)


def image_input_manifest(ws: Path, task: str, expected_sha: str) -> dict:
    from image_artifacts import digest, owned
    path = Path(ws) / "coord/image_inputs" / (task + ".json")
    owned(ws, path)
    if not expected_sha or digest(path) != expected_sha:
        raise ValueError("dispatcher image input manifest missing or changed")
    doc = read_scope_document(path)
    if doc["identity"] != local_image_identity(ws):
        raise ValueError("image package identity changed since input authorization")
    return doc


def validate_managed_image_recipe(ws: Path, task: str, expected_sha: str) -> None:
    """MCP reads only pinned original bytes or this task's own editable sources."""
    from image_artifacts import digest, owned
    from coord.tools import write_json_atomic
    ws = Path(ws).resolve()
    doc = image_input_manifest(ws, task, expected_sha)
    allowed = {(Path(row["source"]), row["sha256"]) for row in doc["inputs"]}
    root = ws / "output/image_sources" / doc["identity"]["dir"]
    recipe_path = ws / "storage/image_recipe.json"
    owned(ws, recipe_path)
    recipe = read_scope_document(recipe_path)
    changed = False
    for item in recipe.get("files") or []:
        source = _image_source(item["source"])
        if source.is_relative_to(root):
            # No shell/hash command is needed in this restricted worker.
            actual = digest(source)
            changed |= item.get("sha256") != actual
            item["sha256"] = actual
        elif (source, item.get("sha256")) not in allowed or (source.is_relative_to(ws) and not source.is_relative_to(root)):
            raise ValueError("image source is not in the pinned input manifest or this package's source directory")
    if changed:
        write_json_atomic(recipe_path, recipe)


RULES_VERSION = "v3-2026-10-30"
LOC_BUDGET = 1200          # one worker's slice of the monolith
LOC_MIN = 120              # below this a group is folded into its neighbour
SMALL_APP_ENDPOINTS = 10   # rule 6

OPS_WORDS = ("status", "health", "check", "metrics", "config", "loader", "admin", "stream")
IDENTITY_SEGMENTS = {"login", "logout", "register", "auth", "session", "sessions",
                     "token", "tokenid", "me", "users"}
AUTH_FILE_RE = re.compile(r"(?:^|/)(?:auth|authservice|sessions?|tokens?)(?:[._/-]|$)", re.I)
WRITE_OPS = re.compile(r"^(put|update|delete|insert|remove|save|create|replace|batch_writer|transact)", re.I)
# SDK / data-access method names are shared by nearly every handler; they say
# nothing about business affinity and are not a function to annotate once.
GENERIC_HELPERS = {
    "get", "put", "update", "delete", "query", "scan", "send", "getitem", "putitem",
    "updateitem", "deleteitem", "batchgetitem", "batchget", "batchwrite",
    "transactwriteitems", "transactgetitems", "find", "findone", "insertone", "insertmany",
    "updateone", "updatemany", "deleteone", "deletemany", "aggregate", "count", "distinct",
    "replaceone", "findoneandupdate", "findoneanddelete", "save", "remove", "create",
    "destroy", "bulkwrite", "insert", "updatebyid", "deletebyid", "execute", "fetchall",
    "fetchone", "commit", "rollback",
}
PREFIX_SEGMENTS = {"api", "rest", "v1", "v2"}


def validate_migration_scope(scope: Any, report: dict[str, Any] | None = None) -> None:
    """Validate an opt-in request boundary; no scope means the legacy full migration."""
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError("migration_scope: " + message)

    require(isinstance(scope, dict), "must be an object")
    require(set(scope) == {"version", "default_action", "retained_service", "routes"}, "unexpected or missing fields")
    require(type(scope["version"]) is int and scope["version"] == 1, "version must be 1")
    require(scope["default_action"] == "retain", "default_action must be retain")
    require(isinstance(scope["retained_service"], str) and bool(scope["retained_service"].strip()), "retained_service is required")
    routes = scope["routes"]
    require(isinstance(routes, list) and bool(routes), "routes must be non-empty")
    ids, endpoints = set(), set()
    for route in routes:
        require(isinstance(route, dict) and set(route) == {"id", "method", "path", "selector"}, "invalid route fields")
        rid, method, path = route["id"], route["method"], route["path"]
        require(isinstance(rid, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]+", rid)), "invalid route id")
        require(isinstance(method, str) and method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}, "invalid method")
        require(isinstance(path, str) and path.startswith("/") and not any(c.isspace() for c in path), "invalid path")
        require(not re.search(r"[{}<>*?#]|(?:^|/):", path), "only fixed paths are supported by a request-task scope")
        require(rid not in ids and (method, path) not in endpoints, "duplicate id or endpoint")
        ids.add(rid)
        endpoints.add((method, path))
        selector = route["selector"]
        require(isinstance(selector, dict) and set(selector) == {"body_field", "encoding", "allowed_tasks"}, "invalid selector fields")
        require(isinstance(selector["body_field"], str) and bool(selector["body_field"].strip()), "body_field is required")
        require(selector["encoding"] == "json", "selector encoding must be json")
        tasks = selector["allowed_tasks"]
        require(isinstance(tasks, list) and bool(tasks), "allowed_tasks must be non-empty")
        paths: list[tuple[str, ...]] = []
        for task in tasks:
            require(isinstance(task, list) and bool(task) and all(isinstance(k, str) and bool(k) for k in task), "invalid task path")
            current = tuple(task)
            require(not any(current[:len(p)] == p or p[:len(current)] == current for p in paths), "duplicate or overlapping task paths")
            paths.append(current)
        if report is not None:
            require(isinstance(report, dict), "analysis report must be an object")
            eps = report.get("entry_points", [])
            require(isinstance(eps, list) and all(isinstance(ep, dict) for ep in eps), "entry_points must be objects")
            require(all(isinstance(ep.get("method"), str) and isinstance(ep.get("path"), str) for ep in eps), "invalid endpoint identity")
            matches = [ep for ep in eps
                       if ep.get("method") == method and ep.get("path") == path]
            require(len(matches) == 1, f"{method} {path} must identify one analyzed endpoint")
            request = matches[0].get("request")
            require(isinstance(request, dict), "request must be an object")
            fields = request.get("body", [])
            require(isinstance(fields, list) and all(isinstance(f, dict) for f in fields), "request.body must be field objects")
            require(any(f.get("name") == selector["body_field"] for f in fields), f"body field {selector['body_field']!r} is not in the spec")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def read_scope_document(path: Path) -> dict[str, Any]:
    """Strict JSON for configured boundary artifacts, never legacy artifacts."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: expected an object")
    return data


def _has_scope_marker(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    meta, fns, groups = data.get("metadata"), data.get("lambda_functions"), data.get("packages")
    return ("migration_scope" in data
            or isinstance(meta, dict) and "migration_scope" in meta
            or isinstance(fns, list) and any(isinstance(f, dict) and "migration_scope_ids" in f for f in fns)
            or isinstance(groups, list) and any(isinstance(p, dict) and "migration_routes" in p for p in groups))


def load_migration_scope(ws: str | Path) -> dict[str, Any] | None:
    path = Path(ws) / "storage" / "migration_scope.json"
    if not path.exists():
        # Removing the input must not erase the last record of a partial run
        # on reanalysis. Do not impose strict parsing on unconfigured old runs.
        for name in ("analysis_report.json", "work_packages.json", "blueprint.json"):
            artifact = path.parent / name
            if not artifact.is_file():
                continue
            try:
                data = json.loads(artifact.read_text(encoding="utf-8"))
            except (ValueError, RecursionError):
                continue  # Existing readers own malformed legacy documents.
            if _has_scope_marker(data):
                raise ValueError(f"migration_scope.json is missing but {name} declares a scope; restore the input")
        return None
    scope = read_scope_document(path)
    validate_migration_scope(scope)
    return scope


def request_destination(scope: dict[str, Any], method: str, path: str, body: Any) -> str:
    """Classify a decoded form body without modifying it or executing inference.

    Unknown/mixed/malformed requests remain intact at the original service. This
    selects a destination, not request validity; the service still validates it.
    """
    validate_migration_scope(scope)
    route = next((r for r in scope["routes"] if r["method"] == method and r["path"] == path), None)
    if route is None or not isinstance(body, dict):
        return "retain"
    selector = route["selector"]
    raw = body.get(selector["body_field"])
    if not isinstance(raw, str):
        return "retain"
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        tree: dict[str, Any] = {}
        for task in selector["allowed_tasks"]:
            node = tree
            for key in task[:-1]:
                node = node.setdefault(key, {})
            node[task[-1]] = None

        def count(value: Any, allowed: dict[str, Any]) -> int:
            if not isinstance(value, dict) or set(value) - set(allowed):
                raise ValueError("unselected or malformed task")
            active = 0
            for key, item in value.items():
                if allowed[key] is not None:
                    active += count(item, allowed[key])
                elif item is not None:
                    if not isinstance(item, dict) or not item:
                        raise ValueError("malformed task options")
                    active += 1
            return active

        return "migrate" if count(payload, tree) > 0 else "retain"
    except (ValueError, RecursionError):
        return "retain"


def _generic(helper: tuple[str, str]) -> bool:
    return helper[1].lower() in GENERIC_HELPERS


def _segments(path: str) -> list[str]:
    return [s for s in re.split(r"[/<>]", path) if s and not s.startswith(":") and not s.startswith("<")]


def _singular(word: str) -> str:
    w = word.lower()
    if w.endswith("ies") and len(w) > 3:
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _tokens(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


@dataclass
class Endpoint:
    method: str
    path: str
    file: str
    handler_start: int
    handler_end: int
    auth: str
    tables: set[str] = field(default_factory=set)
    # (resolved file or module spec, function name)
    helpers: set[tuple[str, str]] = field(default_factory=set)
    fields: set[str] = field(default_factory=set)
    loc: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return (self.method, self.path)

    @property
    def handler_loc(self) -> int:
        return max(1, self.handler_end - self.handler_start + 1)


def _table_name(item: dict[str, Any]) -> str | None:
    table = item.get("table") or {}
    return table.get("default_name") or table.get("config_key") or None


def _writes(raw: dict[str, Any]) -> bool:
    for item in raw.get("data_access") or []:
        if WRITE_OPS.match(str(item.get("operation") or "")):
            return True
    return False


def _resolve_module(handler_file: str, spec: str) -> str | None:
    """`../utils/dynamodb` from bookstore/routes/auth.js -> bookstore/utils/dynamodb.js"""
    if not spec.startswith("."):
        return None
    parts = handler_file.split("/")
    base = parts[:-1] + spec.split("/")
    out: list[str] = []
    for part in base:
        if part == "..":
            if out:
                out.pop()
        elif part not in ("", "."):
            out.append(part)
    stem = "/".join(out)
    for cand in (f"{stem}.js", f"{stem}.ts", f"{stem}/index.js", f"{stem}/index.ts"):
        return cand
    return stem


def _endpoints(report: dict[str, Any], symbol_index: dict[tuple[str, str], int]) -> list[Endpoint]:
    deps: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for dep in report.get("entry_point_dependencies") or []:
        ep = dep.get("entry_point") or {}
        deps[(ep.get("method"), ep.get("path"))] = dep.get("cross_file_calls") or []
    symbol_files: dict[str, list[str]] = {}
    for (file, name) in symbol_index:
        symbol_files.setdefault(name, []).append(file)
    out = []
    for raw in report.get("entry_points") or []:
        hl = raw.get("handler_location") or {}
        if not hl.get("file"):
            continue
        request = raw.get("request") or {}
        fields = {f.get("name") for f in request.get("body") or [] if f.get("name")}
        fields |= {p.get("name") for p in request.get("path_params") or [] if p.get("name")}
        files = {hl["file"]}
        helpers: set[tuple[str, str]] = set()
        for call in deps.get((raw.get("method"), raw.get("path")), []):
            symbol = call.get("callee_symbol") or ""
            name = symbol.rsplit(".", 1)[-1]
            module = call.get("callee_module") or ""
            resolved = _resolve_module(hl["file"], module) or module
            if name:
                helpers.add((resolved, name))
            if resolved:
                files.add(resolved)
        auth = raw.get("auth") or {}
        auth_files = {s.get("symbol"): s.get("file") for s in auth.get("source") or [] if isinstance(s, dict)}
        for name in auth.get("middleware") or []:
            short = name.rsplit(".", 1)[-1]
            candidates = sorted(symbol_files.get(short) or [])
            file = next((f for f in candidates if "middleware" in f.lower()),
                        candidates[0] if candidates else "")
            file = file or auth_files.get(name) or auth_files.get(short) or ""
            helpers.add((file, short))
        ep = Endpoint(
            method=raw.get("method") or "", path=raw.get("path") or "", file=hl["file"],
            handler_start=int(hl.get("start_line") or 0), handler_end=int(hl.get("end_line") or 0),
            auth=((raw.get("auth") or {}).get("classification") or "none"),
            tables={n for n in (_table_name(d) for d in raw.get("data_access") or []) if n},
            helpers=helpers, fields={str(f) for f in fields},
        )
        ep.loc = ep.handler_loc + sum(
            size for (file, name), size in symbol_index.items()
            if file in files and (file, name) in ep.helpers)
        out.append(ep)
    return out


def _is_ops(ep: Endpoint, raw: dict[str, Any]) -> bool:
    segments = [s for s in _segments(ep.path) if s.lower() not in PREFIX_SEGMENTS]
    first = segments[0].lower() if segments else ""
    word = any(word in first for word in OPS_WORDS)
    return bool(word) and ep.auth != "required" and not _writes(raw)


def _is_identity(ep: Endpoint) -> bool:
    if any(seg.lower() in IDENTITY_SEGMENTS for seg in _segments(ep.path)):
        return True
    return bool(AUTH_FILE_RE.search(ep.file))


def _common_prefix(paths: list[list[str]]) -> list[str]:
    if not paths:
        return []
    prefix = list(paths[0])
    for segs in paths[1:]:
        i = 0
        while i < len(prefix) and i < len(segs) and prefix[i] == segs[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    return prefix


def _affinities(eps: list[Endpoint]):
    """Non-hub tables, helpers and files, with the endpoints that use each."""
    n = len(eps)
    tables: dict[str, set[tuple[str, str]]] = {}
    helpers: dict[tuple[str, str], set[tuple[str, str]]] = {}
    files: dict[str, set[tuple[str, str]]] = {}
    for ep in eps:
        for table in ep.tables:
            tables.setdefault(table, set()).add(ep.key)
        for helper in ep.helpers:
            if _generic(helper):
                continue
            helpers.setdefault(helper, set()).add(ep.key)
        files.setdefault(ep.file, set()).add(ep.key)
    half = n / 2
    hubs = {
        "tables": sorted(t for t, users in tables.items() if len(users) > half),
        "files": sorted(f for f, users in files.items() if len(users) > half),
        "functions": sorted(f"{fn} ({f})" for (f, fn), users in helpers.items() if len(users) > half),
    }
    return tables, helpers, files, hubs


def _group_affinity(a: str, b: str, groups: dict[str, list[Endpoint]], members: dict[str, list[str]],
                    tables: dict[str, set[tuple[str, str]]], helpers: dict[tuple[str, str], set[tuple[str, str]]],
                    files: dict[str, set[tuple[str, str]]], hubs: dict[str, list[str]]) -> str | None:
    """Why two groups should merge, or None. Rule 3."""
    keys_a = {e.key for e in groups[a]}
    keys_b = {e.key for e in groups[b]}
    for table, users in sorted(tables.items()):
        if table in hubs["tables"]:
            continue
        if users & keys_a and users & keys_b:
            return f"shares table {table} with {b}"
    for helper, users in sorted(helpers.items()):
        if f"{helper[1]} ({helper[0]})" in hubs["functions"]:
            continue
        if users & keys_a and users & keys_b:
            return f"shares helper {helper[1]} with {b}"
    for file, users in sorted(files.items()):
        if file in hubs["files"]:
            continue
        if users & keys_a and users & keys_b:
            return f"shares file {file} with {b}"
    tokens_a = {_singular(part) for name in members[a] for part in name.split("-") if part}
    tokens_b = {_singular(part) for name in members[b] for part in name.split("-") if part}
    for group, tokens, other, other_name in ((a, tokens_a, b, b), (b, tokens_b, a, a)):
        for ep in groups[other]:
            field_text = " ".join(_tokens(f) for f in ep.fields)
            for token in sorted(tokens):
                if len(token) >= 3 and token in field_text:
                    return f"{other_name} field references {token} of {group}"
    return None


def _merge(packages: dict[str, list[Endpoint]], members: dict[str, list[str]],
           tables, helpers, files, hubs):
    log: list[dict[str, Any]] = []
    changed = True
    while changed:
        changed = False
        ids = sorted(packages)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if b not in packages or a not in packages:
                    continue
                why = _group_affinity(a, b, packages, members, tables, helpers, files, hubs)
                if not why:
                    continue
                packages[a] = packages[a] + packages.pop(b)
                members[a] = sorted(members[a] + members.pop(b))
                log.append({"rule": 3, "merged": [a, b], "why": why})
                changed = True
                break
            if changed:
                break
    return packages, members, log


def _package_id(keys: list[str]) -> str:
    return "-".join(sorted(k.lower() for k in keys))


def _split_oversize(name: str, eps: list[Endpoint], budget: int):
    """Rule 4: peel the least-connected endpoint off until each group fits."""
    total = sum(e.loc for e in eps)
    if total <= budget or len(eps) <= 1:
        return [(name, eps, [])]
    groups = [list(eps)]
    log: list[dict[str, Any]] = []
    while any(sum(e.loc for e in g) > budget and len(g) > 1 for g in groups):
        for g in groups:
            if sum(e.loc for e in g) <= budget or len(g) <= 1:
                continue
            shared: dict[tuple[str, str], int] = {e.key: 0 for e in g}
            for e in g:
                for other in g:
                    if other is e:
                        continue
                    shared_helpers = (e.helpers & other.helpers) - {h for h in e.helpers if _generic(h)}
                    if e.tables & other.tables or shared_helpers or e.file == other.file:
                        shared[e.key] += 1
            victim = sorted(g, key=lambda e: (shared[e.key], -e.loc, e.path))[0]
            g.remove(victim)
            groups.append([victim])
            log.append({"rule": 4, "split": name, "endpoint": f"{victim.method} {victim.path}", "why": "least connected"})
            break
    groups.sort(key=lambda g: (-sum(e.loc for e in g), sorted(e.path for e in g)))
    if len(groups) == 1:
        return [(name, groups[0], log)]
    return [(f"{name}-{i + 1}", g, log if i == 0 else []) for i, g in enumerate(groups)]


def plan(report: dict[str, Any], symbol_table: list[dict[str, Any]] | None = None,
         report_sha256: str | None = None) -> dict[str, Any]:
    """The deterministic work-package plan for one analysis report."""
    if "migration_scope" in report:
        validate_migration_scope(report["migration_scope"], report)
    symbol_index: dict[tuple[str, str], int] = {}
    for sym in symbol_table or []:
        file = sym.get("file_path")
        name = (sym.get("id") or "").rsplit(".", 1)[-1]
        if file and name:
            symbol_index[(file, name)] = max(1, int(sym.get("end_line", 0)) - int(sym.get("start_line", 0)) + 1)

    raw_by_key = {(e.get("method"), e.get("path")): e for e in report.get("entry_points") or []}
    endpoints = _endpoints(report, symbol_index)
    ops = [e for e in endpoints if _is_ops(e, raw_by_key.get(e.key, {}))]
    ops_keys = {e.key for e in ops}
    identity = [e for e in endpoints if e.key not in ops_keys and _is_identity(e)]
    identity_keys = {e.key for e in identity}
    business = [e for e in endpoints if e.key not in ops_keys and e.key not in identity_keys]

    packages: list[dict[str, Any]] = []
    merge_log: list[dict[str, Any]] = []

    def add(name: str, kind: str, eps: list[Endpoint], why: list[str]) -> None:
        if not eps:
            return
        packages.append({
            "id": name, "kind": kind,
            "endpoints": [{"method": e.method, "path": e.path} for e in sorted(eps, key=lambda x: (x.path, x.method))],
            "files": sorted({e.file for e in eps}),
            "tables": sorted({t for e in eps for t in e.tables}),
            "loc_estimate": sum(e.loc for e in eps),
            "reasons": why,
        })

    add("ops", "ops", ops, ["rule1: operational endpoints, no login, no business writes"])
    add("identity", "identity", identity, ["rule2: login/registration/session endpoints"])

    hubs: dict[str, list[str]] = {"tables": [], "files": [], "functions": []}
    if business:
        prefixes = _common_prefix([_segments(e.path) for e in business])
        groups: dict[str, list[Endpoint]] = {}
        for e in business:
            segs = _segments(e.path)
            rest = segs[len(prefixes):] if segs[:len(prefixes)] == prefixes else segs
            key = (rest[0] if rest else "root")
            groups.setdefault(key, []).append(e)
        members = {key: [key] for key in groups}

        if len(endpoints) < SMALL_APP_ENDPOINTS:
            add("app", "app", business, ["rule6: fewer than 10 endpoints, no further split"])
        else:
            tables, helpers, files, hubs = _affinities(business)
            groups, members, log = _merge(groups, members, tables, helpers, files, hubs)
            merge_log.extend(log)
            for key in sorted(groups):
                eps = groups[key]
                if key not in groups or len(groups) == 1:
                    continue
                if len(eps) != 1 or sum(e.loc for e in eps) >= LOC_MIN:
                    continue
                if any(_group_affinity(key, other, groups, members, tables, helpers, files, hubs)
                       for other in groups if other != key):
                    continue
                others = [(k, sum(e.loc for e in v)) for k, v in groups.items() if k != key]
                if not others:
                    continue
                target = sorted(others, key=lambda kv: (kv[1], kv[0]))[0][0]
                groups[target] = groups[target] + groups.pop(key)
                members[target] = sorted(members[target] + members.pop(key))
                merge_log.append({"rule": 4, "merged": [key, target],
                                  "why": f"a single endpoint with no affinity and below {LOC_MIN} lines"})
            for key in sorted(groups):
                for name, eps, split_log in _split_oversize(key, groups[key], LOC_BUDGET):
                    merge_log.extend(split_log)
                    add(_package_id(members[key] if len(groups[key]) == len(eps) else [name]),
                        "domain", eps, [f"rule3: URL group {key}"])

    # rule 5: code shared by two or more packages
    by_key: dict[tuple[str, str], str] = {}
    for pkg in packages:
        for ep in pkg["endpoints"]:
            by_key[(ep["method"], ep["path"])] = pkg["id"]
    shared: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for ep in endpoints:
        pkg = by_key.get(ep.key)
        if not pkg:
            continue
        for helper in sorted(ep.helpers):
            if _generic(helper):
                continue
            if (pkg, f"{helper[0]}:{helper[1]}") in seen:
                continue
            users = sorted({by_key[e.key] for e in endpoints
                            if helper in e.helpers and e.key in by_key})
            if len(users) >= 2:
                shared.append({"file": helper[0], "function": helper[1], "used_by": users})
                seen.update((u, f"{helper[0]}:{helper[1]}") for u in users)
    shared = _dedupe_shared(shared)

    all_ids = [p["id"] for p in packages]
    self_check = {
        "every_endpoint_once": sorted(f"{e.method} {e.path}" for e in endpoints)
        == sorted(f"{ep['method']} {ep['path']}" for p in packages for ep in p["endpoints"]),
        "package_count": len(packages),
        "over_budget": [p["id"] for p in packages if p["loc_estimate"] > LOC_BUDGET],
        "duplicate_ids": sorted({i for i in all_ids if all_ids.count(i) > 1}),
    }
    result = {
        "version": 1,
        "rules_version": RULES_VERSION,
        "source": {"analysis_report_sha256": report_sha256, "footprint": None},
        "packages": packages,
        "shared_code": shared,
        "hubs": hubs,
        "impl_packages": None,
        "merge_log": merge_log,
        "self_check": self_check,
    }
    if "migration_scope" in report:
        result["migration_scope"] = deepcopy(report["migration_scope"])
        for package in packages:
            keys = {(ep["method"], ep["path"]) for ep in package["endpoints"]}
            package["migration_routes"] = [deepcopy(r) for r in report["migration_scope"]["routes"]
                                           if (r["method"], r["path"]) in keys]
    return result


def _dedupe_shared(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], set[str]] = {}
    for item in items:
        key = (item["file"], item["function"])
        merged.setdefault(key, set()).update(item["used_by"])
    return [{"file": f, "function": fn, "used_by": sorted(u)} for (f, fn), u in sorted(merged.items())]


def write(ws: str | Path) -> dict[str, Any]:
    """Plan from <ws>/storage/analysis_report.json; write storage/work_packages.json."""
    ws = Path(ws).resolve()
    report_path = ws / "storage" / "analysis_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    scope = load_migration_scope(ws)
    if scope != report.get("migration_scope"):
        raise ValueError("migration_scope input and analysis disagree; reanalyze before planning")
    symbol_path = ws / "storage" / "symbol_table.json"
    symbols = json.loads(symbol_path.read_text(encoding="utf-8")) if symbol_path.exists() else []
    result = plan(report, symbols, hashlib.sha256(report_path.read_bytes()).hexdigest())
    out = ws / "storage" / "work_packages.json"
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan work packages for a workspace")
    parser.add_argument("--ws", required=True)
    args = parser.parse_args(argv)
    result = write(args.ws)
    print(json.dumps({"packages": [(p["id"], len(p["endpoints"]), p["loc_estimate"]) for p in result["packages"]],
                      "self_check": result["self_check"]}, ensure_ascii=False, indent=2))
    return 0 if result["self_check"]["every_endpoint_once"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
