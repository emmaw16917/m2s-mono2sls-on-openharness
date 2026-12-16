"""Actual local hybrid requests; fixed CLIP vectors plus retained-service comparisons."""
import hashlib
import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path

from clip_runtime import digest, validate_fixture
from smoke import multipart

ROOT, OUT = Path("/checks"), Path("/results")
GATEWAY, ORIGINAL = "http://127.0.0.1:3004", "http://original:3003"


def main():
    config = json.loads((ROOT / "baseline-config.json").read_text(encoding="utf-8-sig"))
    reference = json.loads((ROOT / "reference.json").read_text(encoding="utf-8-sig"))
    pins = json.loads(Path("/opt/clip/pins.json").read_text(encoding="utf-8"))
    result = {"status": "running", "scope": "local_hybrid_only", "checks": [], "requests": [], "max_abs_diff": 0.0}
    result["scope_rules_sha256"] = digest(Path("/opt/clip/scope_rules.py"))
    result["scope_sha256"] = digest(Path("/opt/clip/migration_scope.json"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def check(name, valid, **facts):
        result["checks"].append({"name": name, "passed": bool(valid), **facts})
        if not valid:
            raise AssertionError(name)

    def send(origin, method, path, body=None, mime=None):
        req = urllib.request.Request(origin + path, data=body, method=method,
                                     headers={"Content-Type": mime} if mime else {})
        try:
            with opener.open(req, timeout=180) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def request(name, destination, fields=None, image=None, method="POST", path="/predict"):
        body, mime = multipart(fields, image) if fields is not None else (None, None)
        path += ("&" if "?" in path else "?") + "local_case=" + name
        status, raw = send(GATEWAY, method, path, body, mime)
        filename = name + ".response"
        (OUT / filename).write_bytes(raw)
        result["requests"].append({"case": name, "method": method, "path": path, "expected_destination": destination,
                                   "request_sha256": hashlib.sha256(body or b"").hexdigest(),
                                   "response_sha256": hashlib.sha256(raw).hexdigest(), "status": status,
                                   "response_file": filename})
        if destination == "retain":
            original_status, original_raw = send(ORIGINAL, method, path, body, mime)
            (OUT / (name + ".original.response")).write_bytes(original_raw)
            check(name + "/original-status", status == original_status, actual=status, original=original_status)
            check(name + "/original-body", raw == original_raw)
        return status, raw

    def vector(name, raw, key, image=None):
        payload = json.loads(raw)
        check(name + "/wire", isinstance(payload.get("clip"), str))
        value = json.loads(payload["clip"])
        check(name + "/vector", isinstance(value, list) and len(value) == 512
              and all(type(v) in (int, float) and math.isfinite(v) for v in value)
              and sum(v*v for v in value) > 0)
        expected = reference["vectors"][key]["values"]
        difference = max(abs(a-b) for a,b in zip(value, expected))
        check(name + "/baseline", difference <= 1e-6, max_abs_diff=difference)
        result["max_abs_diff"] = max(result["max_abs_diff"], difference)
        if image:
            check(name + "/dimensions", payload.get("imageWidth") == image["width"] and payload.get("imageHeight") == image["height"])

    try:
        validate_fixture(config, reference, pins)
        check("pinned-reference", digest(ROOT / "reference.json") == pins["reference_sha256"])
        for image in config["images"]:
            check("asset/" + image["id"], digest(ROOT / "assets" / image["file"]) == image["sha256"])
        for service in (GATEWAY, ORIGINAL, "http://clip:3003"):
            deadline = time.monotonic() + 90
            while True:
                try:
                    status, body = send(service, "GET", "/ping")
                    if status == 200 and body == b"pong":
                        break
                except (urllib.error.URLError, TimeoutError):
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("Local service startup timed out: " + service)
                time.sleep(1)
        cases = [(x["id"] + "-image", "visual", None, x) for x in config["images"]]
        cases += [(x["id"] + "-text", "textual", x["text"], None) for x in config["images"]]
        cases += [("unicode-text", "textual", config["unicode_text"], None)]
        for name, task, text, image in cases:
            fields = {"entries": json.dumps({"clip": {task: {"modelName": config["model"]}}})}
            if text is not None:
                fields["text"] = text
            status, raw = request(name, "migrate", fields, ROOT / "assets" / image["file"] if image else None)
            check(name + "/status", status == 200)
            vector(name, raw, name, image)
        text_case = config["images"][0]
        slot = {"modelName": config["model"]}
        for name, destination, entries in [
            ("nullable-encoder", "migrate", {"clip": {"visual": None, "textual": slot}}),
            ("mixed-empty-group", "retain", {"clip": {"textual": slot}, "ocr": {}}),
        ]:
            status, raw = request(name, destination, {"entries": json.dumps(entries), "text": text_case["text"]})
            check(name + "/status", status == 200)
            vector(name, raw, text_case["id"] + "-text")
        for name, destination, entries, with_text, expected in [
            ("clip-missing-input", "migrate", json.dumps({"clip": {"textual": slot}}), False, 400),
            ("clip-invalid-options", "migrate", json.dumps({"clip": {"textual": {**slot, "options": {"language": []}}}}), True, 422),
            ("invalid-json", "retain", "not-json", True, 422),
            ("empty-tasks", "retain", "{}", True, 422),
            ("face-invalid-slot", "retain", json.dumps({"facial-recognition": {"detection": {"modelName": []}}}), True, 422),
            ("ocr-invalid-slot", "retain", json.dumps({"ocr": {"detection": {"modelName": []}}}), True, 422),
            ("mixed-invalid-slot", "retain", json.dumps({"clip": {"textual": slot}, "ocr": {"detection": {"modelName": []}}}), True, 422),
        ]:
            fields = {"entries": entries}
            if with_text:
                fields["text"] = "test"
            status, raw = request(name, destination, fields)
            check(name + "/status", status == expected, actual=status)
            check(name + "/detail", "detail" in json.loads(raw))
        for name, path, expected in [("health", "/ping", 200), ("not-found", "/does-not-exist", 404)]:
            status, _ = request(name, "retain", method="GET", path=path)
            check(name + "/status", status == expected)
        check("complete-cases", len(result["requests"]) == 18)
        result["status"] = "passed"
    except Exception as error:
        result["status"] = "failed"
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        result["note"] = "CLIP vectors and HTTP routing only; face/OCR inference, pipeline judge and AWS are not accepted by this result."
        (OUT / "hybrid-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(json.dumps({k:result.get(k) for k in ("status","max_abs_diff","error")}), flush=True)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())

