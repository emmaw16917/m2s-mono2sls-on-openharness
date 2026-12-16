"""Executed inside the offline container; exercises the actual multipart endpoint."""
import json
import math
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from clip_runtime import digest, validate_fixture

ROOT, OUT = Path("/checks"), Path("/results")


def multipart(fields, image=None):
    boundary = "clip-local-" + uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode())
    if image:
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{image.name}"'
                      '\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + image.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def main():
    config = json.loads((ROOT / "baseline-config.json").read_text(encoding="utf-8-sig"))
    reference = json.loads((ROOT / "reference.json").read_text(encoding="utf-8-sig"))
    result = {"status": "running", "checks": [], "requests": [], "vectors": {}, "max_abs_diff": 0.0}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def check(name, valid, **facts):
        result["checks"].append({"name": name, "passed": bool(valid), **facts})
        if not valid:
            raise AssertionError(name)

    def post(name, fields, image=None):
        body, content_type = multipart(fields, image)
        request = urllib.request.Request("http://127.0.0.1:3003/predict", data=body,
                                         headers={"Content-Type": content_type})
        start = time.perf_counter()
        try:
            with opener.open(request, timeout=180) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        filename = f"{len(result['requests']):02d}-{name}.json"
        (OUT / filename).write_bytes(raw)
        result["requests"].append({"case": name, "status": status,
                                   "elapsed_ms": (time.perf_counter() - start) * 1000,
                                   "response_file": filename})
        return status, json.loads(raw)

    try:
        pins = json.loads(Path("/opt/clip/pins.json").read_text())
        validate_fixture(config, reference, pins)
        check("pinned_reference", digest(ROOT / "reference.json") == pins["reference_sha256"])
        check("reference_passed", reference["status"] == "passed")
        check("reference_pins", all(reference["config"][k] == config[k]
                                    for k in ("source_commit", "model_commit", "model")))
        check("non_root", os.getuid() != 0)
        deadline = time.monotonic() + 90
        while True:
            try:
                with opener.open("http://127.0.0.1:3003/ping", timeout=3) as response:
                    check("health", response.status == 200 and response.read() == b"pong")
                break
            except (urllib.error.URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Local image startup timed out")
                time.sleep(1)
        cache = Path("/tmp/immich-clip/clip") / config["model"]
        check("fresh_raw_cache", (cache / "visual/model.onnx").is_file()
              and (cache / "textual/model.onnx").is_file() and not list(cache.rglob("cpu")))
        cases = [(x["id"] + "-image", "visual", None, ROOT / "assets" / x["file"], x)
                 for x in config["images"]]
        cases += [(x["id"] + "-text", "textual", x["text"], None, None) for x in config["images"]]
        cases += [("unicode-text", "textual", config["unicode_text"], None, None)]
        for name, task, text, image, metadata in cases:
            fields = {"entries": json.dumps({"clip": {task: {"modelName": config["model"]}}})}
            if text is not None:
                fields["text"] = text
            for repeat in range(2):
                status, response = post(name + "-" + str(repeat), fields, image)
                check(name + f"/{repeat}/status", status == 200)
                check(name + f"/{repeat}/wire", isinstance(response.get("clip"), str))
                vector = json.loads(response["clip"])
                check(name + f"/{repeat}/vector", isinstance(vector, list) and len(vector) == config["dimension"]
                      and all(type(v) in (int, float) and math.isfinite(v) for v in vector)
                      and sum(v * v for v in vector) > 0)
                expected = reference["vectors"][name]["values"]
                check(name + f"/{repeat}/reference_shape", len(expected) == len(vector)
                      and all(type(v) in (int, float) and math.isfinite(v) for v in expected))
                difference = max(abs(a - b) for a, b in zip(vector, expected))
                check(name + f"/{repeat}/baseline", difference <= config["repeat_max_abs_tolerance"],
                      max_abs_diff=difference)
                result["max_abs_diff"] = max(result["max_abs_diff"], difference)
                result["vectors"][name] = vector
                if metadata:
                    check(name + f"/{repeat}/dimensions",
                          response.get("imageWidth") == metadata["width"]
                          and response.get("imageHeight") == metadata["height"])
            print(name + ": matched official baseline", flush=True)
        status, response = post("unknown-options-compatible", {
            "entries": json.dumps({"clip": {"textual": {"modelName": config["model"], "options": {"future_option": True}}}}),
            "text": config["images"][0]["text"],
        })
        check("unknown-options-compatible", status == 200)
        vector = json.loads(response["clip"])
        expected = reference["vectors"][config["images"][0]["id"] + "-text"]["values"]
        check("unknown-options-vector", len(vector) == len(expected)
              and max(abs(a - b) for a, b in zip(vector, expected)) <= config["repeat_max_abs_tolerance"])
        clip = {"clip": {"textual": {"modelName": config["model"]}}}
        invalid = [
            ("missing-input", {"entries": json.dumps(clip)}, 400),
            ("invalid-json", {"entries": "not-json", "text": "test"}, 422),
            ("empty-tasks", {"entries": "{}", "text": "test"}, 422),
            ("unpacked-model", {"entries": json.dumps({"clip": {"textual": {"modelName": "ViT-L-14__openai"}}}), "text": "test"}, 422),
            ("invalid-options", {"entries": json.dumps({"clip": {"textual": {"modelName": config["model"], "options": {"language": []}}}}), "text": "test"}, 422),
            ("face-retained", {"entries": json.dumps({"facial-recognition": {"detection": {"modelName": "buffalo_l"}}}), "text": "test"}, 422),
            ("ocr-retained", {"entries": json.dumps({"ocr": {"detection": {"modelName": "PP-OCRv4_mobile"}}}), "text": "test"}, 422),
            ("mixed-retained", {"entries": json.dumps({**clip, "ocr": {}}), "text": "test"}, 422),
            ("duplicate-tasks", {"entries": json.dumps(clip)[:-1] + ',"clip":' + json.dumps(clip["clip"]) + "}", "text": "test"}, 422),
        ]
        for name, fields, expected in invalid:
            status, response = post(name, fields)
            check(name, status == expected, actual=status, expected=expected)
            check(name + "/error", "detail" in response)
        check("no_retained_model_cache", set(x.name for x in Path("/tmp/immich-clip").iterdir()) == {"clip"})
        result["status"] = "passed"
    except Exception as error:
        result["status"] = "failed"
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        result["note"] = "Local CPU HTTP requests, not Lambda cold starts or cloud performance results."
        (OUT / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(json.dumps({k: result.get(k) for k in ("status", "max_abs_diff", "error")}), flush=True)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())

