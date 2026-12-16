"""Small stdlib helpers shared by the packager and the local-only CLIP entry."""
import hashlib
import json
import shutil
from pathlib import Path, PurePosixPath


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate task key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Non-finite JSON constant")


def validate_tasks(entries, model):
    """Reject requests outside this packaged target; this is not a router."""
    value = json.loads(entries, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    if not isinstance(value, dict) or set(value) != {"clip"}:
        raise ValueError("This local target only accepts pure CLIP requests")
    tasks = value["clip"]
    if not isinstance(tasks, dict) or not tasks or not set(tasks) <= {"visual", "textual"}:
        raise ValueError("This local target only accepts visual/textual CLIP tasks")
    active = 0
    for slot in tasks.values():
        if slot is None:
            continue
        active += 1
        if not isinstance(slot, dict) or slot.get("modelName") not in (model, "immich-app/" + model):
            raise ValueError("Requested model is not packaged in this offline image")
    if not active:
        raise ValueError("No active CLIP task")


def copy_models(source, destination, records):
    """Copy only hash-verified raw files, never a host's prepared CPU graphs."""
    source, destination = Path(source).resolve(), Path(destination)
    files = []
    for entry in records:
        name = entry["path"]
        path = PurePosixPath(name)
        if (not name or path.is_absolute() or ".." in path.parts or ":" in name
                or "\\" in name or path.as_posix() != name):
            raise ValueError("Invalid model path")
        file = source / name
        if not file.resolve().is_relative_to(source) or file.is_symlink():
            raise ValueError("Model path escapes bundle")
        if not file.is_file() or digest(file) != entry["sha256"]:
            raise ValueError("Model hash mismatch: " + name)
        files.append((file, destination / name))
    destination.mkdir(parents=True, exist_ok=False)
    for src, dst in files:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)



def validate_fixture(config, reference, pins):
    """The test inputs and tolerance are part of this fixed local experiment."""
    import math
    if config != pins["baseline_config"] or reference.get("config") != config:
        raise ValueError("Baseline configuration drift")
    if config["dimension"] != 512 or config["repeat_max_abs_tolerance"] != 1e-6:
        raise ValueError("Invalid fixed vector contract")
    images = config["images"]
    if len(images) != 3 or len({x["id"] for x in images}) != 3:
        raise ValueError("Expected three unique fixed images")
    if any(Path(x["file"]).name != x["file"] or "/" in x["file"] or "\\" in x["file"]
           or ":" in x["file"] or x["file"] in ("", ".", "..") for x in images):
        raise ValueError("Invalid fixture path")
    keys = {x["id"] + suffix for x in images for suffix in ("-image", "-text")} | {"unicode-text"}
    vectors = reference.get("vectors", {})
    if reference.get("status") != "passed" or set(vectors) != keys:
        raise ValueError("Expected all seven reference vectors")
    for record in vectors.values():
        vector = record.get("values")
        if (not isinstance(vector, list) or len(vector) != 512
                or not all(type(x) in (int, float) and math.isfinite(x) for x in vector)
                or not sum(x * x for x in vector) > 0):
            raise ValueError("Invalid reference vector")



def official_app():
    """Start the unchanged official app with a fresh pinned raw-model cache."""
    pins = json.loads(Path("/opt/clip/pins.json").read_text(encoding="utf-8"))
    copy_models("/opt/clip-model", Path("/tmp/immich-clip/clip") / pins["model"], pins["files"])
    from immich_ml.main import app
    return app
