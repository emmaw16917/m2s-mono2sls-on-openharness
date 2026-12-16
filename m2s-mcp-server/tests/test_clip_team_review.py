"""Offline CLIP review tests. Never start OpenHarness, Docker or a model."""
import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from test_clip_team import modules, dump
from coord import workers
from coord.checks import CheckResult
from coord.events import EventLog


def review_job(tmp_path, monkeypatch, mode="generate"):
    c, r = modules()
    ws = tmp_path / "复核"
    cfg = dict(source="upstream", source_commit="b"*40, model="fixed-model",
               implementation_mode=mode, scope_sha256="a"*64)
    monkeypatch.setattr(c, "read_config", lambda ws: cfg)
    dump(ws/c.VALID, {"state":"ACCEPTED", "binding":{"ignored":"sensitive-file-index"*3000}})
    dump(ws/"storage/clip_review_context.json", {"validation_sha256":"obsolete-hash"})
    dump(ws/"storage/clip_review_packet.json", {"data":"stale-packet"*5000})
    proof = {"directory":"verification/clip-runs/current", "cases":3, "review_evidence":{
        "frozen_cases":{"cases_run":3, "migrated":2, "retained":1, "max_abs_diff":0.0000004},
        "official_client":{"cases":2,"max_abs_diff":0},
        "cold_text_first":{"ids":["cat-text","cat-image"],"max_abs_diff":0},
        "outage":{"clip_status":502,"retained_health_status":200,"fallback":False},
        "summary_sha256":"1"*64,
        "routes":[["cat-image","migrate",200],["cat-text","migrate",200],["health","retain",200]],
        "response_checks":{key:{"response_sha256":sha*64,"bridge_checked":key!="health",
                                "expected_status":200,"max_abs_diff":None if key=="health" else 4e-7}
                           for key,sha in (("cat-image","2"),("cat-text","3"),("health","3"))}}}
    monkeypatch.setattr(c,"check_validation",lambda ws:CheckResult("clip_validation",True,"verified",detail=proof))
    return workers.WorkerJob("CLIP-R1",5,"m2s-verifier",ws,ws/"coord","initial","initial",
        (c.REVIEW,"storage/stage_reports/CLIP-R1.json"),24,900,
        mode="local-image-shared",pipeline=r.NAME,extra_env={"M2S_AWS":"0"})


@pytest.mark.parametrize("mode",["generate","adapt"])
def test_launcher_delivers_current_review_without_context_fetch(tmp_path,monkeypatch,mode):
    c,r=modules()
    job=review_job(tmp_path,monkeypatch,mode)
    log=EventLog(job.coord_dir/"events.jsonl")
    log.append("feedback",task=job.task_id,source="checks",text="x"*26000+" inspect the order")
    received=[]
    monkeypatch.setattr(workers,"_popen",lambda argv,job,env,cwd:received.append((argv,job)))
    settings=tmp_path/"settings.json"
    dump(settings,{"mcp_servers":{"m2s-server":{"command":"python","args":[]}}})
    r.ScopedLauncher(workers.OhLauncher(oh_exe=tmp_path/"unused",settings_file=settings)).start(job)
    argv, launched=received[0]
    prompt=argv[argv.index("-p")+1]
    assert prompt==launched.prompt and len(prompt)<min(16000,workers.INLINE_PROMPT_LIMIT)
    assert c.digest(job.ws/c.VALID) in prompt and "verification/clip-runs/current" in prompt
    assert "4e-07" in prompt and "cat-text" in prompt and "502" in prompt and mode in prompt
    assert "inspect the order" in prompt
    assert "Generate the CLIP entry" not in prompt
    assert all(x not in prompt for x in ("sensitive-file-index","obsolete-hash","stale-packet","get_task_context"))
    assert all(x in prompt for x in (*job.scope,"report_blocked","submit_task","no-aws","no-legacy-gate",
                                     "no-full-immich","no-performance-claim"))
    assert launched.scope==job.scope and launched.extra_env==job.extra_env
    assert launched.max_turns==job.max_turns and launched.timeout_s==job.timeout_s
    assert not (job.ws/c.REVIEW).exists()


@pytest.mark.parametrize("dest,status,vector",[("migrate",200,True),("retain",200,True),
                                              ("migrate",422,False),("retain",404,False)])
def test_response_evidence_hashes_decoded_bytes_and_marks_nonvector_cases(dest,status,vector):
    c,_=modules()
    raw=b'{"opaque":"omitted from the review input"}'
    case={"id":"sample","destination":dest,"expect":{"status":status}}
    if vector:
        case["expect"]["vector"]={"dimension":512,"values":[0.2]*512}
    row={"status":status,"body_b64":base64.b64encode(raw).decode(),"original":{"body_b64":"unused"}}
    check=c._review_response(case,row,4e-7 if vector else 0.0)
    assert check=={"response_sha256":hashlib.sha256(raw).hexdigest(),"bridge_checked":dest=="migrate",
                   "expected_status":status,"max_abs_diff":4e-7 if vector else None}


def test_reviewer_receives_case_evidence_and_a_submission_deadline(tmp_path,monkeypatch):
    c,r=modules()
    job=review_job(tmp_path,monkeypatch)
    launched=r.ScopedLauncher(SimpleNamespace(start=lambda job:job)).start(job)
    text=launched.prompt
    facts=json.loads(next(line for line in text.splitlines() if line.startswith("{")))
    checks=facts["response_checks"]
    assert checks["cat-text"]["response_sha256"]==checks["health"]["response_sha256"]
    assert checks["cat-text"]["bridge_checked"] and not checks["health"]["bridge_checked"]
    assert facts["summary_sha256"]=="1"*64 and facts["validation_sha256"]==c.digest(job.ws/c.VALID)
    assert "case ID" in text and "gateway-cases.log" in text and "bridge-cases.log" in text
    assert "by turn 3" in text and "by turn 4" in text and "one batch" in text
    assert "submit_task(summary" in text and "report_blocked(reason" in text
    assert "submit_task" in launched.system_prompt and "report_blocked" in launched.system_prompt
    assert "body_b64" not in text and "clip_review_packet" not in text
    assert not (job.ws/c.REVIEW).exists()


def test_incomplete_case_evidence_stops_before_launch(tmp_path,monkeypatch):
    c,r=modules()
    job=review_job(tmp_path,monkeypatch)
    detail=c.check_validation(job.ws).detail
    del detail["review_evidence"]["response_checks"]["cat-text"]
    with pytest.raises(r.ReviewInputError,match="case evidence"):
        r.ScopedLauncher(SimpleNamespace(start=lambda job:pytest.fail("must not start"))).start(job)


def test_invalid_proof_does_not_launch_or_reuse_a_saved_review(tmp_path,monkeypatch):
    c,r=modules()
    job=review_job(tmp_path,monkeypatch)
    monkeypatch.setattr(c,"check_validation",lambda ws:CheckResult("clip_validation",False,"changed evidence"))
    launcher=r.ScopedLauncher(SimpleNamespace(start=lambda job:pytest.fail("worker must not start")))
    with pytest.raises(ValueError,match="changed evidence"):
        launcher.start(job)


def test_review_has_no_prefilled_decision_and_keeps_current_failure_feedback(tmp_path,monkeypatch):
    c,r=modules()
    job=review_job(tmp_path,monkeypatch)
    EventLog(job.coord_dir/"events.jsonl").append("feedback",task=job.task_id,source="checks",
        text="the last review belongs to another validation")
    prompt=r.prompt(job)
    assert "the last review belongs to another validation" in prompt
    assert "official_client" in prompt and "cold_text_first" in prompt
    assert '"decision":"accept"' not in prompt.replace(" ","")
    assert "blocked" in prompt and "accept" in prompt


@pytest.mark.parametrize("fault",["missing","changed","oversized"])
def test_bad_input_returns_the_claimed_task_for_attention_without_starting_a_worker(tmp_path,monkeypatch,fault):
    from coord.dispatcher import Dispatcher
    c,r=modules()
    job=review_job(tmp_path,monkeypatch)
    original=c.check_validation
    def check(ws):
        result=original(ws)
        if fault=="changed":
            dump(ws/c.VALID,{"state":"RUNNING"})
        if fault=="oversized":
            result.detail["review_evidence"]["routes"][0][0]="x"*workers.INLINE_PROMPT_LIMIT
            checks=result.detail["review_evidence"]["response_checks"]
            checks["x"*workers.INLINE_PROMPT_LIMIT]=checks.pop("cat-image")
        return result
    if fault=="missing":
        (job.ws/c.VALID).unlink()
    monkeypatch.setattr(c,"check_validation",check)
    launcher=r.ScopedLauncher(SimpleNamespace(start=lambda job:pytest.fail("worker must not start")))
    monkeypatch.setattr(Dispatcher,"_spawn",lambda self,spec:launcher.start(job))
    escalations=[]
    fake=object.__new__(r.ClipDispatcher)
    fake._escalate=lambda task,reason:escalations.append((task,reason))
    fake._spawn(SimpleNamespace(id=job.task_id))
    assert len(escalations)==1 and escalations[0][0]==job.task_id
    if fault=="oversized":
        assert "inline limit" in escalations[0][1]
    assert not (job.ws/c.REVIEW).exists()
