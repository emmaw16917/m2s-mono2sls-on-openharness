"""Build/test an already downloaded Immich CLIP bundle. No network or cloud SDK."""
import argparse
import json
import shutil
import subprocess
import tempfile
import time
import tarfile
from contextlib import contextmanager, ExitStack
import uuid
from pathlib import Path

from clip_runtime import copy_models, digest, validate_fixture

ROOT = Path(__file__).resolve().parent
PINS = json.loads((ROOT / "pins.json").read_text(encoding="utf-8-sig"))


def run(*args, log=None, cwd=None):
    result = subprocess.run([str(x) for x in args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace", cwd=cwd)
    if log:
        Path(log).write_text(result.stdout, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed ({result.returncode}): {result.stdout[-2500:]}")
    return result.stdout.strip()


def inspect_image(tag):
    return json.loads(run("docker", "image", "inspect", tag))[0]


def unpack_base(archive_path, destination):
    """Accept a local OCI archive; no registry fallback."""
    with tarfile.open(archive_path) as archive:
        for member in archive.getmembers():
            path = Path(member.name)
            if (not (member.isfile() or member.isdir()) or path.is_absolute()
                    or ".." in path.parts or ":" in member.name or "\\" in member.name):
                raise ValueError("Invalid local image archive path")
        archive.extractall(destination, filter="data")
    if not (destination / "oci-layout").is_file():
        raise ValueError("Docker must export OCI layout (containerd image store required)")
    pinned = PINS["image"].split("@sha256:")[1]
    if digest(destination / "blobs/sha256" / pinned) != pinned:
        raise ValueError("Local base image digest mismatch")


@contextmanager
def test_container(image, options, out, command=()):
    # An ID exists before start, so even startup failure has a cleanup target.
    container = run("docker", "create", "--pull=never", "--name",
                    "m2s-clip-local-" + uuid.uuid4().hex[:12], *options, image, *command)
    try:
        run("docker", "start", container)
        yield container
    finally:
        try:
            run("docker", "logs", container, log=out / "container.log")
            run("docker", "inspect", container, log=out / "container.json")
        finally:
            run("docker", "rm", "--force", container)


def build(source, baseline, work, tag):
    source, work = source.resolve(), work.resolve()
    if run("git", "-C", source, "rev-parse", "HEAD") != PINS["source_commit"]:
        raise ValueError("Official source commit mismatch")
    run("git", "-C", source, "diff", "--exit-code", "HEAD", "--", "machine-learning/immich_ml", "LICENSE")
    base = inspect_image(PINS["image"])  # Must already exist; never pulls.
    if PINS["image"] not in base.get("RepoDigests", []) or base["Architecture"] != "amd64":
        raise ValueError("Pinned CPU base image mismatch")
    revision = base["Config"]["Labels"].get("org.opencontainers.image.revision")
    if revision != PINS["source_commit"]:
        raise ValueError("Base image/source revision mismatch")
    builder = run("docker", "context", "show")
    description = run("docker", "buildx", "inspect", builder)
    driver = next((line.split(":", 1)[1].strip() for line in description.splitlines() if line.startswith("Driver:")), None)
    if driver != "docker":
        raise ValueError("Use the current local Docker engine builder")
    scratch = Path(tempfile.mkdtemp(prefix="context-", dir=work))
    context = scratch / "recipe"
    context.mkdir()
    try:
        archive = scratch / "base.tar"
        layout = scratch / "base"
        run("docker", "image", "save", "--output", archive, PINS["image"])
        unpack_base(archive, layout)
        names = run("git", "-C", source, "ls-files", "machine-learning/immich_ml").splitlines()
        if not names:
            raise ValueError("Official Python package not found")
        for name in names:
            src = source / name
            if src.is_symlink() or not src.resolve().is_relative_to(source):
                raise ValueError("Source path escapes checkout")
            dst = context / Path(name).relative_to("machine-learning")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        shutil.copyfile(source / "LICENSE", context / "LICENSE")
        copy_models(baseline / "cache/clip" / PINS["model"], context / "models", PINS["files"])
        for name in ("Dockerfile", "clip_app.py", "clip_runtime.py", "pins.json", "hybrid_app.py", "migration_scope.json"):
            shutil.copyfile(ROOT / name, context / name)
        shutil.copyfile(ROOT.parents[1] / "m2s-mcp-server/coord/packages.py", context / "scope_rules.py")
        manifest = {p.relative_to(context).as_posix(): digest(p) for p in context.rglob("*") if p.is_file()}
        (work / "build-inputs.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        # Buildx 0.33.0 needs a nonempty tag even with a pinned OCI digest (#3793).
        run("docker", "buildx", "build", "--builder", builder, "--load",
            "--pull=false", "--network=none", "--platform=linux/amd64",
            "--build-context", f"immich-base=oci-layout://{layout.relative_to(work).as_posix()}:pinned@{PINS['image'].split('@')[1]}",
            "--tag", tag, context, log=work / "build.log", cwd=work)
        info = inspect_image(tag)
        (work / "image.json").write_text(json.dumps(
            {"id": info["Id"], "tag": tag, "size": info["Size"], "architecture": info["Architecture"],
             "pins": PINS}, indent=2), encoding="utf-8")
        print("Built " + info["Id"], flush=True)
    finally:
        # This exact unique directory was created by this call, never caller data.
        if scratch.resolve().parent != work.resolve():
            raise ValueError("Temporary build path escaped output directory")
        shutil.rmtree(scratch)


def prepare_fixtures(baseline, reference, work):
    fixtures = work / "fixtures"
    fixtures.mkdir()
    config = json.loads((baseline / "baseline-config.json").read_text(encoding="utf-8-sig"))
    validate_fixture(config, json.loads(reference.read_text(encoding="utf-8-sig")), PINS)
    if digest(reference) != PINS["reference_sha256"]:
        raise ValueError("Official reference hash mismatch")
    for entry in config["images"]:
        src = baseline / "assets" / entry["file"]
        if digest(src) != entry["sha256"]:
            raise ValueError("Baseline image hash mismatch")
        dst = fixtures / "assets" / entry["file"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    shutil.copyfile(baseline / "baseline-config.json", fixtures / "baseline-config.json")
    shutil.copyfile(reference, fixtures / "reference.json")
    shutil.copyfile(ROOT / "smoke.py", fixtures / "smoke.py")
    return fixtures


def smoke(baseline, reference, work, tag):
    fixtures = prepare_fixtures(baseline, reference, work)
    info = inspect_image(tag)
    reports = []
    for index in range(2):
        out = work / f"run-{index + 1}"
        out.mkdir()
        options = ["--network=none", "--read-only", "--cpus=4", "--memory=6g",
                   "--tmpfs", "/tmp:rw,nosuid,size=2g,mode=1777",
                   "--mount", f"type=bind,source={fixtures.resolve()},target=/checks,readonly",
                   "--mount", f"type=bind,source={out.resolve()},target=/results"]
        with test_container(info["Id"], options, out) as container:
            run("docker", "exec", container, "python", "/checks/smoke.py", log=out / "client.log")
            reports.append(json.loads((out / "result.json").read_text(encoding="utf-8")))
        if reports[-1]["status"] != "passed":
            raise RuntimeError("Local CLIP smoke failed")
        print(f"Fresh container {index + 1}: passed", flush=True)
    summary = {"status": "passed", "image_id": info["Id"], "fresh_containers": len(reports),
               "checks": sum(len(r["checks"]) for r in reports),
               "max_abs_diff": max(r["max_abs_diff"] for r in reports),
               "note": "Local HTTP image only; not AWS or full hybrid migration acceptance."}
    (work / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary), flush=True)


def wait_healthy(container, timeout=90):
    deadline = time.monotonic() + timeout
    while True:
        state = run("docker", "inspect", "--format", "{{.State.Health.Status}}", container)
        if state == "healthy":
            return
        if state == "unhealthy" or time.monotonic() >= deadline:
            raise RuntimeError("Local service is not healthy: " + state)
        time.sleep(0.5)


def hybrid_smoke(baseline, reference, work, tag):
    fixtures = prepare_fixtures(baseline, reference, work)
    for name in ("hybrid_unit.py", "hybrid_checks.py"):
        shutil.copyfile(ROOT / name, fixtures / name)
    info = inspect_image(tag)
    outputs = {name: work / name for name in ("clip", "original", "gateway")}
    for path in outputs.values():
        path.mkdir()
    network = run("docker", "network", "create", "--internal", "m2s-clip-test-" + uuid.uuid4().hex[:12])
    try:
        with ExitStack() as stack:
            containers = []
            for name, memory, command in [
                ("clip", "6g", ()),
                ("original", "4g", ("python", "-m", "uvicorn", "clip_runtime:official_app", "--factory",
                                    "--host", "0.0.0.0", "--port", "3003")),
            ]:
                containers.append(stack.enter_context(test_container(info["Id"], [
                    "--network", network, "--network-alias", name, "--read-only", "--cpus=2", "--memory=" + memory,
                    "--tmpfs", "/tmp:rw,nosuid,size=2g,mode=1777"], outputs[name], command)))
            gateway = stack.enter_context(test_container(info["Id"], [
                "--network", network, "--read-only", "--cpus=1", "--memory=512m",
                "--tmpfs", "/tmp:rw,nosuid,size=256m,mode=1777",
                "--health-cmd", "python -c \"import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:3004/ping', timeout=2).read() == b'pong'\"",
                "--health-interval=2s",
                "--env", "M2S_CLIP_URL=http://clip:3003", "--env", "M2S_RETAINED_URL=http://original:3003",
                "--mount", f"type=bind,source={fixtures.resolve()},target=/checks,readonly",
                "--mount", f"type=bind,source={outputs['gateway'].resolve()},target=/results",
            ], outputs["gateway"], ("python", "-m", "uvicorn", "hybrid_app:configured_app", "--factory",
                                     "--host", "0.0.0.0", "--port", "3004")))
            containers.append(gateway)
            for container in containers:
                wait_healthy(container)
            run("docker", "exec", gateway, "python", "/checks/hybrid_unit.py", log=work / "hybrid-unit.log")
            run("docker", "exec", gateway, "python", "/checks/hybrid_checks.py", log=work / "hybrid-client.log")
            for container in containers:
                wait_healthy(container)
    finally:
        try:
            run("docker", "network", "inspect", network, log=work / "network.json")
        finally:
            run("docker", "network", "rm", network)
    report = json.loads((outputs["gateway"] / "hybrid-result.json").read_text(encoding="utf-8"))
    if report["status"] != "passed":
        raise RuntimeError("Hybrid request checks failed")
    source = ROOT.parents[1] / "m2s-mcp-server/coord/packages.py"
    if report["scope_rules_sha256"] != digest(source) or report["scope_sha256"] != digest(ROOT / "migration_scope.json"):
        raise RuntimeError("The image did not use the current canonical scope rules/configuration")
    routes = []
    for line in (outputs["gateway"] / "container.log").read_text(encoding="utf-8").splitlines():
        if line.startswith('{"m2s_route":'):
            routes.append(json.loads(line))
    evidence = []
    for request in report["requests"]:
        observed = [r for r in routes if (r["method"], r["path"], r["request_sha256"]) ==
                    (request["method"], request["path"], request["request_sha256"])]
        if len(observed) != 1 or any(observed[0][key] != value for key, value in {
                "m2s_route": request["expected_destination"], "status": request["status"],
                "response_sha256": request["response_sha256"]}.items()):
            raise RuntimeError("Missing or mismatched real routing evidence: " + request["case"])
        evidence.append({"case": request["case"], **observed[0]})
    (work / "route-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    summary = {"status": "passed", "scope": "local_hybrid_only", "image_id": info["Id"],
               "requests": len(evidence), "checks": len(report["checks"]),
               "migrated": sum(r["m2s_route"] == "migrate" for r in evidence),
               "retained": sum(r["m2s_route"] == "retain" for r in evidence),
               "max_abs_diff": report["max_abs_diff"], "pipeline_gate_released": False}
    (work / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "test", "hybrid-test"])
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--work-dir", type=Path, required=True, help="New output directory outside the repository")
    parser.add_argument("--tag", default="m2s-immich-clip:local-v3.4.2")
    args = parser.parse_args()
    if args.action == "build" and args.source is None:
        parser.error("--source is required for build")
    if args.action in ("test", "hybrid-test") and args.reference is None:
        parser.error("--reference is required for test")
    args.work_dir.mkdir(parents=True, exist_ok=False)
    if args.action == "build":
        build(args.source, args.baseline, args.work_dir, args.tag)
    elif args.action == "test":
        smoke(args.baseline, args.reference, args.work_dir, args.tag)
    else:
        hybrid_smoke(args.baseline, args.reference, args.work_dir, args.tag)


if __name__ == "__main__":
    main()

