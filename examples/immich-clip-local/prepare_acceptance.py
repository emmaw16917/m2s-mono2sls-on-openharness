"""Prepare a new formal local-hybrid workspace from the pinned official CLIP baseline.

This prepares inputs only. It does not run services, change the image, or freeze V2.
"""
import argparse
import base64
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1] / "m2s-mcp-server"))
from local_hybrid_judge import docker, read_inputs, sha, write
from clip_runtime import validate_fixture
from smoke import multipart


def make_cases(config, reference, assets):
    cases = []
    def add(cid, destination, fields=None, image=None, status=200, key=None, path="/predict", method="POST"):
        body, mime = multipart(fields, assets / image["file"] if image else None) if fields is not None else (b"", None)
        exp = {"status": status}
        if key:
            exp["vector"] = {"field": "clip", "dimension": 512, "values": reference["vectors"][key]["values"], "atol": 1e-6}
        if image:
            exp["fields"] = {"imageWidth": image["width"], "imageHeight": image["height"]}
        cases.append({"id":cid, "request":{"method":method,"path":path+"?m2s_case="+cid,
                      "headers":{"Content-Type":mime} if mime else {}, "body_b64":base64.b64encode(body).decode()},
                      "destination":destination,"expect":exp})
    slot = {"modelName": config["model"]}
    for image in config["images"]:
        add(image["id"]+"-image", "migrate", {"entries":json.dumps({"clip":{"visual":slot}})}, image=image, key=image["id"]+"-image")
        add(image["id"]+"-text", "migrate", {"entries":json.dumps({"clip":{"textual":slot}}),"text":image["text"]}, key=image["id"]+"-text")
    add("unicode-text", "migrate", {"entries":json.dumps({"clip":{"textual":slot}}),"text":config["unicode_text"]}, key="unicode-text")
    first = config["images"][0]
    add("nullable-encoder", "migrate", {"entries":json.dumps({"clip":{"visual":None,"textual":slot}}),"text":first["text"]}, key=first["id"]+"-text")
    add("mixed-empty-group", "retain", {"entries":json.dumps({"clip":{"textual":slot},"ocr":{}}),"text":first["text"]}, key=first["id"]+"-text")
    for cid, dest, entry, text, status in [
        ("clip-missing-input", "migrate", json.dumps({"clip":{"textual":slot}}), False, 400),
        ("clip-invalid-options", "migrate", json.dumps({"clip":{"textual":{**slot,"options":{"language":[]}}}}), True, 422),
        ("invalid-json", "retain", "not-json", True, 422),
        ("empty-tasks", "retain", "{}", True, 422),
        ("face-invalid-slot", "retain", json.dumps({"facial-recognition":{"detection":{"modelName":[]}}}), True, 422),
        ("ocr-invalid-slot", "retain", json.dumps({"ocr":{"detection":{"modelName":[]}}}), True, 422),
        ("mixed-invalid-slot", "retain", json.dumps({"clip":{"textual":slot},"ocr":{"detection":{"modelName":[]}}}), True, 422),
    ]:
        add(cid,dest,{"entries":entry,**({"text":"test"} if text else {})},status=status)
    add("health","retain",path="/ping",method="GET")
    add("not-found","retain",path="/does-not-exist",method="GET",status=404)
    return cases


def build_contract(baseline, reference):
    config = json.loads((baseline / "baseline-config.json").read_text(encoding="utf-8-sig"))
    oracle = json.loads(reference.read_text(encoding="utf-8-sig"))
    pins = json.loads((ROOT / "pins.json").read_text(encoding="utf-8"))
    validate_fixture(config, oracle, pins)
    if sha(reference.read_bytes()) != pins["reference_sha256"]:
        raise ValueError("Pinned official reference hash differs")
    for image in config["images"]:
        if sha((baseline / "assets" / image["file"]).read_bytes()) != image["sha256"]:
            raise ValueError("Baseline asset hash differs")
    return make_cases(config, oracle, baseline / "assets")


def prepare(workspace, baseline, reference, tag):
    if workspace.exists():
        raise ValueError("Use a NEW workspace; existing contracts and frozen judges must not be overwritten")
    cases = build_contract(baseline, reference)
    image = json.loads(docker("image", "inspect", tag))[0]["Id"]
    workspace.mkdir(parents=True)
    write(workspace / "judge/local_hybrid_cases.json", cases)
    (workspace / "storage").mkdir()
    shutil.copyfile(ROOT / "migration_scope.json", workspace / "storage/migration_scope.json")
    command = ["python","-m","uvicorn"]
    cfg = {"version":1,"cases_sha256":sha((workspace/"judge/local_hybrid_cases.json").read_bytes()),"image_id":image,
           "commands":{"migrate":[],"retain":command+["clip_runtime:official_app","--factory","--host","0.0.0.0","--port","3003"],
                       "gateway":command+["hybrid_app:configured_app","--factory","--host","0.0.0.0","--port","3004"]},
           "ports":{"migrate":3003,"retain":3003,"gateway":3004},
           "gateway_env":{"M2S_CLIP_URL":"http://migrate:3003","M2S_RETAINED_URL":"http://retain:3003"},
           "image_scope_path":"/opt/clip/migration_scope.json","image_policy_path":"/opt/clip/scope_rules.py"}
    write(workspace/"storage/local_hybrid.json",cfg)
    read_inputs(workspace)
    return {"workspace":str(workspace),"cases":len(cases),"image_id":image,"note":"Inputs prepared only; run_judge(mode='local-hybrid') executes acceptance."}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace",type=Path,required=True)
    parser.add_argument("--baseline",type=Path,required=True)
    parser.add_argument("--reference",type=Path,required=True)
    parser.add_argument("--tag",default="m2s-immich-clip:local-v3.4.2")
    args=parser.parse_args()
    print(json.dumps(prepare(args.workspace,args.baseline,args.reference,args.tag),ensure_ascii=False,indent=2))
