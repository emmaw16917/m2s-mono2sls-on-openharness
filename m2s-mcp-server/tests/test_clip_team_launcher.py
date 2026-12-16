"""No model calls: verify the CLIP entry's actual OpenHarness launch contract."""
import json
import os
from pathlib import Path
import sysconfig

import pytest

from test_clip_team import modules, fixture, dump
from coord import workers
from coord.workers import WorkerJob


def executable(scripts):
    return Path(scripts)/('oh.exe' if os.name=='nt' else 'oh')


def test_default_launcher_uses_active_python_install_scripts(tmp_path,monkeypatch):
    _,r=modules();ws,_,_=fixture(tmp_path)
    scripts=tmp_path/'venv/Scripts';scripts.mkdir(parents=True)
    expected=executable(scripts);expected.write_bytes(b'test only; never executed')
    monkeypatch.setattr(sysconfig,'get_path',lambda key:str(scripts) if key=='scripts' else pytest.fail('unexpected lookup'))
    old=workers.OH_EXE
    d=r.build_dispatcher(ws,token_budget=1000)
    assert d.launcher.inner.oh_exe==expected
    assert workers.OH_EXE==old  # the original pipeline default is untouched


def test_missing_local_oh_fails_before_worker_or_board_start(tmp_path,monkeypatch):
    _,r=modules();ws,_,_=fixture(tmp_path)
    monkeypatch.setattr(sysconfig,'get_path',lambda key:str(tmp_path/'missing'))
    with pytest.raises(ValueError,match='OpenHarness'):r.build_dispatcher(ws,token_budget=1000)
    assert not (ws/'coord/events.jsonl').exists()


def test_explicit_launcher_is_preserved_even_when_falsey(tmp_path,monkeypatch):
    _,r=modules();ws,_,_=fixture(tmp_path)
    class Launcher:
        def __bool__(self):return False
        def start(self,job):pytest.fail('must not start during construction')
    custom=Launcher()
    monkeypatch.setattr(r,'OhLauncher',lambda *a,**kw:pytest.fail('explicit launcher must not become a model launcher'))
    d=r.build_dispatcher(ws,token_budget=1000,launcher=custom)
    assert d.launcher.inner is custom and d.execution=='scripted-replay'


def test_real_launcher_retains_settings_mcp_and_restricted_mode(tmp_path,monkeypatch):
    c,r=modules();ws,_,_=fixture(tmp_path)
    scripts=tmp_path/'Scripts';scripts.mkdir();oh=executable(scripts);oh.write_bytes(b'never executed')
    monkeypatch.setattr(sysconfig,'get_path',lambda key:str(scripts))
    d=r.build_dispatcher(ws,token_budget=1000)
    settings=tmp_path/'settings.json'
    dump(settings,{'mcp_servers':{'m2s-server':{'command':'python','args':['old/m2s-mcp-server/server.py'],
                 'env':{'PREFLIGHT_MARKER':'kept'}},'unused-server':{'command':'must-not-start'}}})
    d.launcher.inner.settings_file=settings
    seen=[]
    monkeypatch.setattr(workers,'_popen',lambda argv,job,env,cwd:seen.append((argv,job,env,cwd)))
    job=WorkerJob('CLIP-P1',1,'m2s-architect',ws,ws/'coord','system','task',(c.PLAN,),24,900,
                  mode='local-image-shared',pipeline=r.NAME,extra_env={'M2S_AWS':'0'})
    d.launcher.start(job)
    argv,launched,env,cwd=seen[0]
    assert argv[0]==str(oh)
    assert argv[argv.index('--permission-mode')+1]=='default'
    assert argv[argv.index('--max-turns')+1]=='24'
    overlay=c.read(launched.run_dir/'settings.json');mcp=c.read(launched.run_dir/'mcp.json')
    assert overlay['permission']['mode']=='default' and 'bash' in overlay['permission']['denied_tools']
    assert overlay['mcp_servers']=={'unused-server':None}
    server=mcp['mcpServers']['m2s-server']
    assert server['args']==[str(workers.SERVER_PY)]
    assert server['env']['PREFLIGHT_MARKER']=='kept' and server['env']['M2S_TASK_ID']=='CLIP-P1'
    assert server['env']['M2S_AWS']=='0'
    assert 'clip_team_inputs.json' in (launched.run_dir/'prompt.md').read_text(encoding='utf-8')
