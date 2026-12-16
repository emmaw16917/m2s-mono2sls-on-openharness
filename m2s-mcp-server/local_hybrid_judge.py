"""Opt-in local hybrid acceptance; never substitutes for the deployed/frozen V2 judge.

Host: runs pinned, already available images on a private Docker internal network.
Client: the same standard-library file sends fixed requests inside that network.
The host and gate recompute results from raw responses and routing logs.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import re
import shutil
import subprocess
import sys
import time
import uuid
import os
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CONFIG = "storage/local_hybrid.json"
CASES = "judge/local_hybrid_cases.json"
SCOPE = "storage/migration_scope.json"
VERDICT = "verification/verdict_local_hybrid.json"
ROLES = ("migrate", "retain", "gateway")
HEX = re.compile(r"[0-9a-f]{64}\Z")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result
    def bad(value):
        raise ValueError("non-finite JSON number: " + value)
    return json.loads(text, object_pairs_hook=pairs, parse_constant=bad)


def read(path):
    return strict_json(Path(path).read_text(encoding="utf-8-sig"))


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def decode(value):
    require(isinstance(value, str), "base64 data must be a string")
    try:
        return base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 data") from exc


def fields_of(request):
    """Decode only unambiguous complete forms; malformed/duplicate fields retain."""
    body = decode(request["body_b64"])
    headers = {k.lower(): v for k, v in request["headers"].items()}
    mime = headers.get("content-type", "")
    if mime.split(";", 1)[0].strip() == "application/x-www-form-urlencoded":
        try:
            values = parse_qs(body.decode("utf-8"), keep_blank_values=True, encoding="utf-8", errors="strict")
            return {k: v[0] for k, v in values.items() if len(v) == 1}
        except (ValueError, UnicodeError):
            return None
    if mime.startswith("multipart/form-data;"):
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: " + mime + "\r\nMIME-Version: 1.0\r\n\r\n").encode() + body)
        if not message.is_multipart() or any(p.defects for p in message.walk()):
            return None
        values, duplicated = {}, set()
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not isinstance(name, str):
                return None
            if name in values:
                duplicated.add(name)
            try:
                values[name] = None if part.get_filename() is not None else part.get_payload(decode=True).decode("utf-8")
            except (UnicodeError, AttributeError):
                return None
        return {k: v for k, v in values.items() if k not in duplicated and v is not None}
    return None


def numeric_vector(value, dimension):
    require(isinstance(value, list) and len(value) == dimension, "vector dimension differs")
    try:
        finite = all(type(x) in (int, float) and math.isfinite(x) for x in value)
    except OverflowError:
        finite = False
    require(finite, "vector contains non-numeric/non-finite/out-of-range values")
    require(any(x != 0 for x in value), "zero vector")
    return value


def read_inputs(ws, *, config=None, check_artifact=True):
    from coord.packages import load_migration_scope, request_destination
    ws = Path(ws)
    scope = load_migration_scope(ws)
    require(scope is not None, "local-hybrid requires an explicit migration_scope")
    cfg, cases = (read(ws / CONFIG) if config is None else config), read(ws / CASES)
    keys = {"version", "cases_sha256", "image_id", "commands", "ports", "gateway_env", "image_scope_path", "image_policy_path"}
    require(isinstance(cfg, dict) and set(cfg) in (keys, keys | {"artifact_receipt"}), "invalid local_hybrid configuration keys")
    if "artifact_receipt" in cfg:
        require(cfg["artifact_receipt"] == "storage/image_build.json", "invalid artifact provenance")
    require(type(cfg["version"]) is int and cfg["version"] == 1, "unsupported local hybrid version")
    require(cfg["cases_sha256"] == sha((ws / CASES).read_bytes()), "case contract hash differs")
    require(isinstance(cfg["image_id"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", cfg["image_id"]), "use an immutable local image ID")
    for key in ("commands", "ports"):
        require(isinstance(cfg[key], dict) and set(cfg[key]) == set(ROLES), "all three services must be configured")
    for role in ROLES:
        require(isinstance(cfg["commands"][role], list) and all(isinstance(x, str) and x and "\0" not in x for x in cfg["commands"][role]), "invalid container command")
        require(type(cfg["ports"][role]) is int and 1 <= cfg["ports"][role] <= 65535, "invalid service port")
    require(isinstance(cfg["gateway_env"], dict) and all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and isinstance(v, str) and "\0" not in v for k,v in cfg["gateway_env"].items()), "invalid gateway environment")
    for key in ("image_scope_path", "image_policy_path"):
        require(isinstance(cfg[key], str) and cfg[key].startswith("/") and "\0" not in cfg[key], "invalid image evidence path")
    require(isinstance(cases, list) and 1 <= len(cases) <= 200, "case contract must be non-empty (maximum 200)")
    ids, paths, coverage, retained = set(), set(), set(), set()
    for c in cases:
        require(isinstance(c, dict) and set(c) == {"id", "request", "destination", "expect"}, "invalid case keys")
        cid = c["id"]
        require(isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid) and cid not in ids, "invalid/duplicate case ID")
        ids.add(cid)
        r, exp = c["request"], c["expect"]
        require(isinstance(r, dict) and set(r) == {"method", "path", "headers", "body_b64"}, "invalid request keys")
        require(r["method"] in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"), "unsupported HTTP method")
        require(isinstance(r["path"], str) and r["path"].startswith("/") and not r["path"].startswith("//") and not any(ch in r["path"] for ch in "\r\n#"), "invalid request path")
        require((r["method"], r["path"]) not in paths, "each test requires a unique request path/query")
        paths.add((r["method"], r["path"]))
        require(isinstance(r["headers"], dict) and all(isinstance(k,str) and re.fullmatch(r"[A-Za-z0-9-]+", k) and isinstance(v,str) and not any(ch in v for ch in "\r\n") for k,v in r["headers"].items()), "invalid HTTP headers")
        names = [k.lower() for k in r["headers"]]
        require(len(names) == len(set(names)) and not set(names) & {"host", "content-length", "transfer-encoding", "connection"}, "ambiguous or transport headers are not supported")
        require(len(decode(r["body_b64"])) <= 16 * 1024 * 1024, "request too large")
        require(isinstance(exp, dict) and set(exp) <= {"status", "vector", "fields"} and "status" in exp, "invalid expectations")
        require(type(exp["status"]) is int and 100 <= exp["status"] <= 599, "invalid expected HTTP status")
        fields, path = fields_of(r), urlsplit(r["path"]).path
        dest = request_destination(scope, r["method"], path, fields)
        require(c["destination"] == dest, "expected destination disagrees with canonical migration scope")
        if "fields" in exp:
            require(isinstance(exp["fields"], dict), "expected fields must be an object")
        if "vector" in exp:
            v = exp["vector"]
            require(isinstance(v, dict) and set(v) == {"field", "dimension", "values", "atol"}, "invalid vector comparator")
            require(isinstance(v["field"], str) and v["field"], "invalid vector field")
            require(type(v["dimension"]) is int and 1 <= v["dimension"] <= 65536, "invalid vector dimension")
            require(type(v["atol"]) in (int, float) and math.isfinite(v["atol"]) and 0 <= v["atol"] <= 1e-6, "vector tolerance may not exceed 1e-6")
            numeric_vector(v["values"], v["dimension"])
        for route in scope["routes"]:
            if (r["method"], path) != (route["method"], route["path"]):
                continue
            if dest == "retain":
                retained.add(route["id"])
            elif 200 <= exp["status"] < 300:
                value = strict_json(fields[route["selector"]["body_field"]])
                for task in route["selector"]["allowed_tasks"]:
                    leaf = value
                    for part in task:
                        leaf = leaf.get(part) if isinstance(leaf, dict) else None
                    if isinstance(leaf, dict) and leaf:
                        coverage.add((route["id"], tuple(task)))
    needed = {(r["id"], tuple(t)) for r in scope["routes"] for t in r["selector"]["allowed_tasks"]}
    require(coverage == needed, "missing successful cases for selected tasks")
    require(retained == {r["id"] for r in scope["routes"]}, "each selected route needs a retained request")
    if check_artifact and ("artifact_receipt" in cfg or (ws / "storage/image_recipe.json").exists() or (ws / "storage/image_build.json").exists()):
        import image_artifacts
        artifact = image_artifacts.check(ws)
        require(artifact["status"] == "PASS", "image artifacts invalid: " + str(artifact.get("error")))
    return cfg, cases, scope


def compare_response(case, actual, original):
    """Compare a response to an independently selected original, without routing logs."""
    exp, max_diff = case["expect"], 0.0
    require(type(actual["status"]) is int and actual["status"] == exp["status"] == original["status"], "HTTP status differs")
    require(actual["headers"] == original["headers"], "declared response headers differ")
    blob, oracle_blob = decode(actual["body_b64"]), decode(original["body_b64"])
    if "fields" in exp:
        for response in (blob, oracle_blob):
            fields = strict_json(response)
            require(isinstance(fields, dict) and all(k in fields and
                    json.dumps(fields[k], sort_keys=True) == json.dumps(value, sort_keys=True)
                    for k, value in exp["fields"].items()), "declared response fields differ or are absent")
    if "vector" in exp:
        v = exp["vector"]
        payload, oracle = strict_json(blob), strict_json(oracle_blob)
        require(isinstance(payload, dict) and isinstance(oracle, dict), "response must be a JSON object")
        require(isinstance(payload.get(v["field"]), str) and isinstance(oracle.get(v["field"]), str), "vector wire field must remain a JSON string")
        vector = numeric_vector(strict_json(payload.pop(v["field"])), v["dimension"])
        baseline = numeric_vector(strict_json(oracle.pop(v["field"])), v["dimension"])
        require(payload == oracle, "non-vector response fields differ from original")
        difference = max(max(abs(a-b), abs(a-e), abs(b-e)) for a,b,e in zip(vector, baseline, v["values"]))
        require(difference <= v["atol"], "vector exceeds fixed tolerance: " + str(difference))
        max_diff = max(max_diff, difference)
    else:
        require(blob == oracle_blob, "response bytes differ from original")
    if case["destination"] == "retain":
        require(blob == oracle_blob, "retained response must be unchanged")
    return max_diff


def evaluate(cases, observations, events):
    """Recalculate every decision; a report's claimed status is never used."""
    failures, max_diff = [], 0.0
    expected_ids = [c["id"] for c in cases]
    if (not isinstance(observations, list) or len(observations) != len(cases)
            or not all(isinstance(x, dict) for x in observations) or [x.get("id") for x in observations] != expected_ids):
        return {"status": "FAIL", "failures": ["missing, duplicated or reordered observations"]}
    for c, actual in zip(cases, observations):
        try:
            request, exp = c["request"], c["expect"]
            max_diff = max(max_diff, compare_response(c, actual, actual["original"]))
            blob = decode(actual["body_b64"])
            expected = {"m2s_route": c["destination"], "method": request["method"], "path": request["path"], "request_sha256": sha(decode(request["body_b64"])), "response_sha256": sha(blob), "status": actual["status"]}
            matches = [e for e in events if e.get("method") == request["method"] and e.get("path") == request["path"]]
            require(len(matches) == 1 and all(matches[0].get(k) == v for k,v in expected.items()), "missing, repeated or mismatched route evidence")
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            failures.append({"case": c["id"], "error": str(exc)})
    return {"status": "FAIL" if failures else "PASS", "cases_run": len(cases), "migrated": sum(c["destination"] == "migrate" for c in cases), "retained": sum(c["destination"] == "retain" for c in cases), "max_abs_diff": max_diff, "failures": failures}


def fingerprint(ws):
    ws = Path(ws)
    root = Path(__file__).resolve().parent
    return {**{name: sha((ws / name).read_bytes()) for name in (CONFIG, CASES, SCOPE)},
            **{"tool/" + name: sha((root / name).read_bytes()) for name in ("local_hybrid_judge.py", "coord/packages.py", "judge.py", "gates.py")}}


def events_from(text):
    return [strict_json(line) for line in text.splitlines() if line.startswith('{"m2s_route":')]


def http_call(host, port, request):
    connection = http.client.HTTPConnection(host, port, timeout=180)
    try:
        connection.request(request["method"], request["path"], body=decode(request["body_b64"]), headers=request["headers"])
        response = connection.getresponse()
        blob = response.read(16 * 1024 * 1024 + 1)
        require(len(blob) <= 16 * 1024 * 1024, "response too large")
        return {"status": response.status, "body_b64": base64.b64encode(blob).decode(), "headers": {"content-type": response.getheader("content-type")}}
    finally:
        connection.close()


def client(root, out):
    cfg, cases = read(root / "config.json"), read(root / "cases.json")
    observations = []
    for c in cases:
        start = time.monotonic()
        actual = http_call("127.0.0.1", cfg["ports"]["gateway"], c["request"])
        actual["elapsed_ms"] = (time.monotonic() - start) * 1000
        actual["id"] = c["id"]
        actual["original"] = http_call("retain", cfg["ports"]["retain"], c["request"])
        observations.append(actual)
        write(out / "raw.json", observations)


def docker(*args, timeout=120):
    binary = shutil.which("docker")
    if binary is None and sys.platform == "win32":
        binary = "C:/Program Files/Docker/Docker/resources/bin/docker.exe"
    if not binary:
        raise RuntimeError("Docker CLI not found")
    proc = subprocess.run([binary, *args], capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode:
        raise RuntimeError("docker " + args[0] + " failed: " + proc.stderr[-2000:])
    return (proc.stdout + ("\n" + proc.stderr if args[0] == "logs" else "")).strip()


def container_output(path, *, posix=None):
    """Create only a NEW per-run output directory writable by the container uid.

    Sticky permissions prevent a different uid from replacing another writer's
    file; parent run directories and all read-only fixture permissions are kept.
    """
    path = Path(path)
    path.mkdir()
    if posix is True or (posix is None and os.name == 'posix'):
        os.chmod(path, 0o1777)


def _safe_outputs(ws):
    from image_artifacts import owned
    for name in ('verification', VERDICT, 'verification/local-hybrid', 'verification/local-hybrid.lock'):
        owned(ws, Path(ws) / name)


def execute(ws, cfg, out):
    """Private, free local run; all created resources are cleaned even after errors."""
    endpoint = strict_json(docker("context", "inspect"))[0]["Endpoints"]["docker"]["Host"]
    import os
    require(not os.environ.get("DOCKER_HOST") and endpoint.startswith(("npipe://", "unix://")), "a local Docker socket is required")
    image_info = strict_json(docker("image", "inspect", cfg["image_id"]))
    require(image_info[0]["Id"] == cfg["image_id"], "pinned image not available locally")
    write(out / "image.inspect.json", image_info)
    fixtures, results = out / "fixtures", out / "responses"
    fixtures.mkdir(); container_output(results)
    write(fixtures / "config.json", cfg)
    shutil.copyfile(ws / CASES, fixtures / "cases.json")
    shutil.copyfile(__file__, fixtures / "local_hybrid_judge.py")
    network, containers, cleanup_errors = None, {}, []
    try:
        network = docker("network", "create", "--internal", "m2s-hybrid-judge-" + uuid.uuid4().hex[:12])
        for role in ROLES:
            port = cfg["ports"][role]
            probe = "python -c \"import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:" + str(port) + "/ping', timeout=2).status == 200\""
            args = ["create", "--pull=never", "--name", "m2s-judge-" + role + "-" + uuid.uuid4().hex[:12], "--network", network, "--network-alias", role, "--read-only", "--cpus=1" if role == "gateway" else "--cpus=2", "--memory=512m" if role == "gateway" else "--memory=6g", "--tmpfs", "/tmp:rw,nosuid,mode=1777,size=" + ("256m" if role == "gateway" else "2g"), "--health-cmd", probe, "--health-interval=2s", "--health-retries=15"]
            if role == "gateway":
                for key, value in cfg["gateway_env"].items():
                    args.extend(["--env", key + "=" + value])
                args.extend(["--mount", f"type=bind,source={fixtures.resolve()},target=/m2s-checks,readonly", "--mount", f"type=bind,source={results.resolve()},target=/m2s-results"])
            containers[role] = docker(*args, cfg["image_id"], *cfg["commands"][role])
            docker("start", containers[role])
        deadline = time.monotonic() + 120
        for container in containers.values():
            while True:
                state = strict_json(docker("inspect", container))[0]["State"]
                if state.get("Health", {}).get("Status") == "healthy":
                    break
                require(state["Running"] and time.monotonic() < deadline, "container failed readiness")
                time.sleep(0.5)
        script = "import hashlib,json,pathlib,sys; print(json.dumps([hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest() for p in sys.argv[1:]]))"
        image_hashes = strict_json(docker("exec", containers["gateway"], "python", "-c", script, cfg["image_scope_path"], cfg["image_policy_path"]))
        require(image_hashes == [sha((ws / SCOPE).read_bytes()), sha((Path(__file__).parent / "coord/packages.py").read_bytes())], "image scope/policy does not match current inputs")
        write(out / "image-inputs.json", image_hashes)
        docker("exec", containers["gateway"], "python", "/m2s-checks/local_hybrid_judge.py", "--client", timeout=1800)
    finally:
        for role, container in containers.items():
            try:
                (out / (role + ".log")).write_text(docker("logs", container), encoding="utf-8")
                write(out / (role + ".inspect.json"), strict_json(docker("inspect", container)))
            except Exception as exc:
                cleanup_errors.append(str(exc))
            try:
                docker("rm", "--force", container)
            except Exception as exc:
                cleanup_errors.append(str(exc))
        if network:
            try:
                write(out / "network.json", strict_json(docker("network", "inspect", network)))
            except Exception as exc:
                cleanup_errors.append(str(exc))
            try:
                docker("network", "rm", network)
            except Exception as exc:
                cleanup_errors.append(str(exc))
        if cleanup_errors:
            raise RuntimeError("resource capture/cleanup failed: " + "; ".join(cleanup_errors))


def verify_backend_receipts(cases, migrated_log, retained_log):
    """Backend access logs prove where each unique request was actually received."""
    pattern = re.compile(r'"([A-Z]+) ([^ ]+) HTTP/[0-9.]+"\s+(\d{3})\b')
    migrate, retain = ([m.groups() for m in pattern.finditer(log)] for log in (migrated_log, retained_log))
    for case in cases:
        request = case["request"]
        key = (request["method"], request["path"], str(case["expect"]["status"]))
        for records, expected in ((migrate, 1 if case["destination"] == "migrate" else 0),
                                  (retain, 1 if case["destination"] == "migrate" else 2)):
            matches = [r for r in records if r[:2] == key[:2]]
            require(len(matches) == expected and all(r == key for r in matches),
                    "backend receipt count/status differs: " + case["id"])


def verify_runtime(out, cfg, ws):
    network = read(out / "network.json")[0]
    require(network["Internal"] is True, "network was not isolated")
    image_info = read(out / "image.inspect.json")[0]
    require(image_info["Id"] == cfg["image_id"], "image identity differs")
    ids = set()
    for role in ROLES:
        info = read(out / (role + ".inspect.json"))[0]
        require(info["Id"] not in ids, "duplicate container identity across roles")
        ids.add(info["Id"])
        require(info["Image"] == cfg["image_id"] and info["HostConfig"]["ReadonlyRootfs"] is True, "container identity or read-only policy differs")
        require(info["State"]["Running"] and not info["State"]["OOMKilled"] and info["State"].get("Health", {}).get("Status") == "healthy", "container unhealthy or OOM")
        networks = info["NetworkSettings"]["Networks"]
        require(len(networks) == 1, "container connected to unexpected networks")
        connection = next(iter(networks.values()))
        require(connection["NetworkID"] == network["Id"] and role in connection["Aliases"]
                and not (set(connection["Aliases"]) & (set(ROLES) - {role})), "container network/role alias differs")
        require(not info["HostConfig"].get("PortBindings"), "unexpected published host ports")
        expected_cmd = cfg["commands"][role] or image_info["Config"]["Cmd"]
        require(info["Config"]["Cmd"] == expected_cmd and info["Config"].get("Entrypoint") == image_info["Config"].get("Entrypoint"), "container command differs")
        if role == "gateway":
            require(all(k + "=" + v in info["Config"]["Env"] for k,v in cfg["gateway_env"].items()), "gateway configuration differs")
        mounts = info.get("Mounts", [])
        require(not mounts if role != "gateway" else len(mounts) == 2 and {m["Destination"] for m in mounts} == {"/m2s-checks", "/m2s-results"}, "unexpected host mounts")
        for mount in mounts:
            is_fixture = mount["Destination"] == "/m2s-checks"
            require(mount["Type"] == "bind" and mount["RW"] is (not is_fixture)
                    and Path(mount["Source"]).resolve() == (out / ("fixtures" if is_fixture else "responses")).resolve(), "host mount source/permissions differ")
    require(read(out / "image-inputs.json") == [sha((ws / SCOPE).read_bytes()), sha((Path(__file__).parent / "coord/packages.py").read_bytes())], "image input hashes differ")
    verify_backend_receipts(read(ws / CASES), (out / "migrate.log").read_text(encoding="utf-8"),
                            (out / "retain.log").read_text(encoding="utf-8"))


class LocalHybridBusy(RuntimeError):
    pass


@contextmanager
def workspace_lock(ws):
    """OS lock releases on exit/crash; never delete a lock inode another runner may use."""
    _safe_outputs(ws)
    path = Path(ws) / "verification/local-hybrid.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0"); handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LocalHybridBusy("another local hybrid verification is active") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run(ws):
    try:
        with workspace_lock(ws):
            return _run_locked(ws)
    except LocalHybridBusy as exc:
        return {"status": "ERROR", "code": "LOCAL_HYBRID_BUSY", "error": str(exc)}
    except (OSError, ValueError) as exc:
        return {"status": "ERROR", "error": str(exc)}


def _run_locked(ws, *, _baseline_only=False):
    _safe_outputs(ws)
    ws = Path(ws).resolve()
    doc = {"status": "ERROR", "mode": "local-hybrid", "scope": "local_hybrid_only", "pipeline_gate_released": False}
    write(ws / VERDICT, {**doc, "error": "local hybrid verification started; previous result invalidated"})
    try:
        cfg, cases, _ = read_inputs(ws)
        before = fingerprint(ws)
        import hybrid_contract
        if (ws / hybrid_contract.MANIFEST).exists() and not _baseline_only:
            started = hybrid_contract.begin_run(ws, _locked=True)
            require(started['status'] == 'PASS', 'frozen contract: ' + str(started.get('error')))
            out = ws / started['run_dir']
            doc['hybrid_contract'] = started['binding']
        else:
            require(_baseline_only or (not (ws / hybrid_contract.RUN).exists() and not (ws / hybrid_contract.VERDICT).exists()),
                    'frozen contract manifest was removed')
            out = ws / "verification/local-hybrid" / uuid.uuid4().hex
            out.mkdir(parents=True)
        doc["run_dir"] = out.relative_to(ws).as_posix()
        execute(ws, cfg, out)
        require(fingerprint(ws) == before, "inputs changed during verification")
        verify_runtime(out, cfg, ws)
        result = evaluate(cases, read(out / "responses/raw.json"), events_from((out / "gateway.log").read_text(encoding="utf-8")))
        names = ["responses/raw.json", "gateway.log", "migrate.log", "retain.log", "network.json", "image-inputs.json", "image.inspect.json"] + [r + ".inspect.json" for r in ROLES]
        doc.update(result)
        doc["inputs"] = before
        doc["evidence"] = {name: sha((out / name).read_bytes()) for name in names}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, AttributeError, OverflowError, subprocess.SubprocessError) as exc:
        doc.update(status="ERROR", error=str(exc))
    write(ws / VERDICT, doc)
    return {**doc, "verdict": VERDICT}


def check_evidence(ws):
    try:
        with workspace_lock(ws):
            return _check_evidence_locked(ws)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "ERROR", "error": str(exc)}


def _check_evidence_locked(ws):
    ws = Path(ws).resolve()
    try:
        cfg, cases, _ = read_inputs(ws)
        doc = read(ws / VERDICT)
        require(doc["status"] == "PASS" and doc["scope"] == "local_hybrid_only" and doc["pipeline_gate_released"] is False, "no passing local verdict")
        require(doc["inputs"] == fingerprint(ws), "local verdict is stale: inputs/framework changed")
        out = (ws / doc["run_dir"]).resolve()
        require(out.is_relative_to((ws / "verification/local-hybrid").resolve()), "invalid evidence location")
        names = {"responses/raw.json", "gateway.log", "migrate.log", "retain.log", "network.json", "image-inputs.json", "image.inspect.json"} | {r + ".inspect.json" for r in ROLES}
        require(set(doc["evidence"]) == names, "missing raw evidence")
        for name in names:
            path = (out / name).resolve()
            require(path.is_relative_to(out) and sha(path.read_bytes()) == doc["evidence"][name], "evidence hash differs: " + name)
        verify_runtime(out, cfg, ws)
        result = evaluate(cases, read(out / "responses/raw.json"), events_from((out / "gateway.log").read_text(encoding="utf-8")))
        require(all(doc.get(k) == v for k,v in result.items()), "saved verdict differs from recomputed evidence")
        return {**result, "scope": "local_hybrid_only", "pipeline_gate_released": False}
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
        return {"status": "ERROR", "error": str(exc)}


if __name__ == "__main__":
    if sys.argv[1:] != ["--client"]:
        raise SystemExit("Use run_judge(mode='local-hybrid') on the host")
    client(Path("/m2s-checks"), Path("/m2s-results"))
