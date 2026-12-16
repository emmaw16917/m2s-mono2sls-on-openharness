"""Free unit checks; Docker inference is an explicit local_image.py test action."""
import hashlib
import importlib.util
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).parent

@pytest.fixture
def runtime():
    path = ROOT / "clip_runtime.py"
    assert path.is_file(), "CLIP image runtime has not been implemented"
    spec = importlib.util.spec_from_file_location("clip_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

@pytest.mark.parametrize("task", ["visual", "textual"])
def test_packed_model_tasks_are_supported(runtime, task):
    runtime.validate_tasks(json.dumps({"clip": {task: {"modelName": "test-model"}}}), "test-model")

@pytest.mark.parametrize("entries", [
    '{}', '[]', 'null', 'not-json',
    '{"clip":{}}', '{"clip":{"visual":null}}',
    '{"clip":{"unknown":{"modelName":"test-model"}}}',
    '{"ocr":{"detection":{"modelName":"test-model"}}}',
    '{"clip":{"visual":{"modelName":"test-model"}},"ocr":{}}',
    '{"clip":{"visual":{"modelName":"other"}}}',
    '{"clip":{"textual":{"modelName":"test-model"}},"clip":{}}',
    '{"clip":{"textual":{"modelName":"test-model","options":{"x":NaN}}}}',
])
def test_nonselected_or_unavailable_tasks_do_not_run(runtime, entries):
    with pytest.raises(ValueError):
        runtime.validate_tasks(entries, "test-model")

def model_fixture(tmp_path):
    source = tmp_path / "source"
    (source / "visual" / "cpu").mkdir(parents=True)
    (source / "visual/model.onnx").write_bytes(b"raw-model")
    (source / "visual/cpu/host-optimized.onnx").write_bytes(b"not-portable")
    records = [{"path": "visual/model.onnx", "sha256": hashlib.sha256(b"raw-model").hexdigest()}]
    return source, records

def test_only_raw_pinned_files_enter_fresh_cache(runtime, tmp_path):
    source, records = model_fixture(tmp_path)
    destination = tmp_path / "cache"
    runtime.copy_models(source, destination, records)
    assert (destination / "visual/model.onnx").read_bytes() == b"raw-model"
    assert not (destination / "visual/cpu").exists()
    assert (source / "visual/cpu/host-optimized.onnx").exists()

def test_corrupt_weight_is_rejected(runtime, tmp_path):
    source, records = model_fixture(tmp_path)
    (source / "visual/model.onnx").write_bytes(b"wrong")
    with pytest.raises(ValueError, match="hash"):
        runtime.copy_models(source, tmp_path / "cache", records)

@pytest.mark.parametrize("path", ["../outside", "/absolute", "visual/../../outside", "C:/outside", "visual\\model.onnx"])
def test_model_manifest_paths_stay_in_bundle(runtime, tmp_path, path):
    source, records = model_fixture(tmp_path)
    records[0]["path"] = path
    with pytest.raises(ValueError, match="path"):
        runtime.copy_models(source, tmp_path / "cache", records)



@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    spec = importlib.util.spec_from_file_location("local_image", ROOT / "local_image.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_contract():
    config = {"dimension": 512, "repeat_max_abs_tolerance": 1e-6,
              "images": [{"id": name, "file": name + ".png", "text": name, "sha256": "test"}
                         for name in ("cat", "coffee", "rocket")],
              "unicode_text": "一杯咖啡"}
    keys = [x["id"] + suffix for x in config["images"] for suffix in ("-image", "-text")] + ["unicode-text"]
    reference = {"status": "passed", "config": json.loads(json.dumps(config)),
                 "vectors": {key: {"values": [0.5] * 512} for key in keys}}
    return config, reference, {"baseline_config": json.loads(json.dumps(config))}


def test_fixed_fixture_contract_accepts_all_seven_vectors(runtime):
    config, reference, pins = fixture_contract()
    runtime.validate_fixture(config, reference, pins)


@pytest.mark.parametrize("drift", ["fewer_cases", "loose_tolerance", "wrong_dimension", "escape_path", "missing_vector", "nonfinite_vector"])
def test_fixture_drift_cannot_pass(runtime, drift):
    config, reference, pins = fixture_contract()
    if drift == "fewer_cases":
        config["images"].pop()
    elif drift == "loose_tolerance":
        config["repeat_max_abs_tolerance"] = 10
    elif drift == "wrong_dimension":
        config["dimension"] = 1
    elif drift == "escape_path":
        config["images"][0]["file"] = "../outside"
    elif drift == "missing_vector":
        reference["vectors"].pop("rocket-image")
    else:
        reference["vectors"]["cat-text"]["values"][0] = float("nan")
    with pytest.raises(ValueError):
        runtime.validate_fixture(config, reference, pins)


def test_start_failure_removes_the_created_container(builder, monkeypatch, tmp_path):
    containers = set()
    def fake_docker(*args, **kwargs):
        if args[:2] == ("docker", "create"):
            containers.add("owned-container")
            return "owned-container"
        if args[:2] == ("docker", "start"):
            raise RuntimeError("simulated start failure")
        if args[:2] == ("docker", "rm"):
            containers.remove(args[-1])
        return ""
    monkeypatch.setattr(builder, "run", fake_docker)
    with pytest.raises(RuntimeError, match="start failure"):
        with builder.test_container("image-id", [], tmp_path):
            pytest.fail("A failed container must never enter the test")
    assert not containers



def test_oci_export_uses_the_pinned_local_blob(builder, monkeypatch, tmp_path):
    import io
    import tarfile
    body = b'{"schemaVersion":2,"manifests":[]}'
    pinned = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(builder, "PINS", {"image": "local@sha256:" + pinned})
    archive_path = tmp_path / "base.tar"
    with tarfile.open(archive_path, "w") as archive:
        for name, content in [("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
                              ("blobs/sha256/" + pinned, body)]:
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    target = tmp_path / "oci"
    builder.unpack_base(archive_path, target)
    assert (target / "blobs/sha256" / pinned).read_bytes() == body


def test_non_oci_export_fails_without_registry_fallback(builder, tmp_path):
    import tarfile
    archive_path = tmp_path / "base.tar"
    with tarfile.open(archive_path, "w"):
        pass
    with pytest.raises(ValueError, match="OCI layout"):
        builder.unpack_base(archive_path, tmp_path / "oci")


def test_archive_paths_cannot_write_outside_temporary_area(builder, tmp_path):
    import io
    import tarfile
    archive_path = tmp_path / "base.tar"
    with tarfile.open(archive_path, "w") as archive:
        member = tarfile.TarInfo("../outside")
        member.size = 1
        archive.addfile(member, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="archive path"):
        builder.unpack_base(archive_path, tmp_path / "oci")
    assert not (tmp_path / "outside").exists()



def test_nullable_unused_encoder_keeps_official_compatibility(runtime):
    runtime.validate_tasks('{"clip":{"visual":null,"textual":{"modelName":"test-model"}}}', "test-model")



def test_unhealthy_service_cannot_pass_hybrid_precheck(builder, monkeypatch):
    monkeypatch.setattr(builder, "run", lambda *args, **kwargs: "unhealthy")
    with pytest.raises(RuntimeError, match="healthy"):
        builder.wait_healthy("test-only", timeout=0)


def test_healthy_service_passes_hybrid_precheck(builder, monkeypatch):
    monkeypatch.setattr(builder, "run", lambda *args, **kwargs: "healthy")
    builder.wait_healthy("test-only", timeout=0)

