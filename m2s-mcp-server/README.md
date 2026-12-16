# m2s-mcp-server

Runbook for the Mono2Sls → OpenHarness migration pipeline (implements the plan at
`C:\Users\36029\.claude\plans\golden-discovering-sloth.md`). This directory holds the
deterministic MCP tools that back the migration; the orchestration skill and the four
migration agents live outside this directory (see "Where things live" below) because
OpenHarness only discovers them at fixed paths.

For a detailed, chronological account of what was built, what broke, and why —
including six distinct LLM failure modes hit and fixed during development — read
`CHANGELOG.md`. This README is the "how do I run it / where is everything" reference;
the CHANGELOG is the "why does it work this way" reference.

## What this does

Migrates the `todo` monolith under `Mono2Sls-artifacts/mono_benchmark/todo` to an AWS
SAM serverless design, entirely offline (no AWS credentials, no deployment). The
pipeline produces:

- `storage/blueprint.json` — the architecture design (Lambdas, DynamoDB, Cognito, API
  Gateway, dropped auth endpoints)
- `output/lambdas/<domain>/<name>/` — one handler + dependency file per Lambda
- `output/template.yaml` — a SAM template that passes `cfn-lint`
- `output/consistency_report.json` — a 12-check cross-validation report

## Prerequisites

- conda env `mono2sls` (M2S's own env): has FastMCP (`mcp` 1.28.1) and `cfn-lint.exe`
  next to `python.exe`. Runs `server.py`, `gates.py`, `m2s_merge.py`, `wrap_m2s.py`.
- conda env `mono2esls` (OpenHarness's own env): runs `oh`. Must have `mcp` pinned to a
  **1.x** release (see "Known environment gotchas" below) — this is unrelated to this
  project's own code but will silently break every MCP tool if violated.
- For Python (Flask) monoliths, which migrate to `python3.12` Lambdas:
  - conda env `m2s-py312` next to `mono2sls` (Python 3.12 with Lambda's boto3/botocore 1.35.92):
    `sam build` needs a local Python 3.12 for python3.12 functions, and the perf harness runs there
    (`M2S_PY312_DIR` overrides the location);
  - Docker image `amazon/aws-lambda-python:3.12` (linux/amd64) for RIE runs; verification,
    coverage (coverage.py, unpacked on first use into `verify-tools/py/vendor/`) and RIE
    verdicts of Python functions use it. `public.ecr.aws/lambda/python` did not pull through
    this machine's Docker proxy; the Docker Hub mirror did.
- `~/.openharness/settings.json` already has `mcp_servers.m2s-server`,
  `permission.allowed_tools` (the four `mcp__m2s-server__*` tools), and two hooks
  wired up (see "Where things live"). If you're setting this up fresh on another
  machine, see "Fresh-machine setup" below.

## Running the pipeline

```powershell
# from D:\Emma\MyLab\Mono2SLs
& "C:\Users\36029\miniconda3\envs\mono2esls\Scripts\oh.exe" -p "/m2s-migrate 严格按 SKILL.md 里的阶段拓扑执行，从 P0 开始，不要跳过任何一步的 gate 检查。全程不要调用 mcp_auth。你自己的进程必须保持存活直到整条流水线结束（成功、失败或达到重试上限）才能退出——不要在 spawn 子 Agent 后过早结束会话，必须持续轮询直到子 Agent 状态变成 completed 或 failed，只有 task_get 明确返回 failed 才算失败，不要凭经过时间猜测子 Agent 卡住了，也不要主动停止仍在运行的子 Agent 或改写它的 system prompt。如果 gate(final) 不是 PASS，最终回复必须明确说迁移未完成，不要说成功。" --output-format text --max-turns 200
```

Why the prompt is this long: the orchestration skill's own text (`m2s-migrate/SKILL.md`)
covers the *protocol*, but three behavioral guardrails were cheap enough to also repeat
in the invoking prompt as belt-and-suspenders, because each one was an actual failure
mode hit during development (see CHANGELOG "P3" section): declaring the run stalled
based on elapsed time and killing a healthy subagent, self-rewriting a spawned agent's
prompt, and declaring success when `gate(final)` actually failed. Run with
`PYTHONIOENCODING=utf-8` / `PYTHONUTF8=1` set if invoking from a shell where the
console codepage isn't UTF-8 (Windows GBK consoles otherwise crash on emoji/CJK output
partway through a long run).

**Always start from a clean workspace** unless you're deliberately resuming a partial
run (see "Resuming from a specific stage" below):

```bash
rm -rf "D:\Emma\MyLab\Mono2SLs\Mono2Sls-artifacts\M2S\runs"
```

A full clean run takes on the order of tens of minutes (four sequential agent spawns,
each with a 15s inter-spawn cooldown and 20-30s poll intervals, plus real LLM latency
per step). Run it in the background and wait for the process to exit; don't try to
babysit it turn-by-turn.

### Verifying the result yourself (don't trust the model's own summary)

The orchestrator's final chat message is not authoritative — independently confirmed
during P3 that it can (and once did, before a fix) claim success when `gate(final)`
had actually failed. Check the real artifacts:

```bash
# from m2s-mcp-server/, in the mono2sls env
conda run -n mono2sls python -c "import gates,json; print(json.dumps(gates.run_gate('final', r'D:\Emma\MyLab\Mono2SLs\Mono2Sls-artifacts\M2S\runs\todo-oh'), indent=2))"
cat "D:\Emma\MyLab\Mono2SLs\Mono2Sls-artifacts\M2S\runs\todo-oh\output\consistency_report.json"
```

Both should say `"status": "PASS"` with empty `mechanical_failures`/`findings`. If they
disagree with what the orchestrator said in chat, the gate result is the one to
believe.

### Resuming from a specific stage

If S1-S3 already produced a valid `blueprint.json`/`template.yaml` (check with
`gates.run_gate("template", WS)` first), you don't need to redo them — just tell the
orchestrator which stage to start from and that the earlier ones are already verified.
This is much cheaper than a full rerun when only the last stage needs another attempt.

## Where things live (and why it's split across three locations)

OpenHarness only discovers skills and agents at fixed paths, so this isn't all under
one directory:

| What | Where | Why there |
|---|---|---|
| MCP tools, gates, merge logic | `m2s-mcp-server/` (this dir) | Ordinary Python package, run as a stdio MCP server |
| Orchestration + knowledge skills | `Mono2Sls\.openharness\skills\{m2s-migrate,m2s-*-kb}\SKILL.md` | Project-level skill discovery walks up from cwd to git root looking for `.openharness/skills/` |
| Agent definitions (m2s-spec-annotator, m2s-architect, m2s-architect-v1, m2s-verifier, m2s-verifier-v1, m2s-code-developer, m2s-code-developer-v1, m2s-sam-engineer, m2s-sam-engineer-v1, m2s-validator, m2s-perf-triage, m2s-perf-optimizer, m2s-perf-optimizer-v1) | `~/.openharness/agents/*.md` (user-level, fixed path) | OpenHarness only loads agent `.md` files from this one path — no project-level equivalent exists. **Mirrored into `m2s-mcp-server/agents/`** as the version-controlled source of truth; the two copies must currently be kept in sync by hand (see CHANGELOG's "已知缺口" section — a sync script is a good P5 candidate) |
| MCP server registration, tool permissions, hooks | `~/.openharness/settings.json` (user-level, not in this repo — contains a live API key) | User-level settings; back up before editing (`settings.json.bak-pre-m2s` sits next to it from the original P0 edit) |

If you sync a changed agent `.md` from `~/.openharness/agents/` back into
`m2s-mcp-server/agents/` (or vice versa), diff them first — don't assume they're still
identical.

## MCP tools (`mcp__m2s-server__*`)

| Tool | What it does |
|---|---|
| `analyze_project(monolith_root?)` | Runs M2S's static analyzer plus `spec_extract.py` (Express) / `spec_extract_py.py` (Flask, ast-based) (per-endpoint `handler_location`/`auth`/`request`/`responses`/`data_access`, `dynamodb_info.table_schemas`, every item with a `source` citation), writes `storage/analysis_report.json` + `storage/symbol_table.json` |
| `annotate_entry_point(method, path, field, value_json)` | How `m2s-spec-annotator` (S0) writes: replaces one spec field of one endpoint after schema + provenance checks; rejects the whole call on any bad citation (`provenance.py`) |
| `run_validate(functions?, cases?, dry_run?, mode?)` | Verification line: runs `verification/events/<fn>/*.json` against a `sam build` of the output (RIE containers with Docker -- the Node or Python Lambda image by runtime, shared layers copied to /opt -- local Node / Python without) with DynamoDB Local (dynalite without Docker) behind a recording/fault proxy that also rejects requests touching an item of an ongoing transaction, as real DynamoDB does (`verify.py`, `verify-tools/`, `tx-conflicts.js`; reported as `cases_with_conflicts`), judges each case; a full run writes `verification/verdict_A.json`. `dry_run=true` only checks the test assets (used by V1 before code exists) |
| `run_coverage(functions?, mode?, changed_since?)` | Same run with V8 coverage (c8); per-function branch/statement % and every uncovered branch with its line, in `verification/coverage/`. `changed_since="HEAD"` also checks that every changed executable line is executed by a test |
| `run_equivalence(mode, label, functions?, runtime?, assets?, baseline_ref?)` | Fault-injection scenarios (`verification/faults/*.json`): `record` writes `fault_baseline_<label>.json`; `diff` re-runs `baseline_ref` (default auto: `B0P` > `B0` > `v0`) from the workspace git repo, pins the faults it applied to the same operations, and checks H1 on the working tree (same multiset of calls that took effect, same visible outcome, no emulated transaction conflicts the baseline did not have); every test case of the functions also runs without scenario faults |
| `run_proxy_metrics(functions?, benchmarks?, ref?)` | Optimization line (`perf.py`): per benchmark (`perf/benchmarks/<fn>/*.json`) SDK calls, sequential depth, emulated transaction conflicts, warm CPU, request units, cost -- local Node with `verify-tools/perf-shim.js` |
| `run_rie_verdict(benchmark, baseline?, latencies?, guard_benchmarks?)` | Alternating RIE measurement of the working tree vs a git ref and the PERF_OPTIMIZATION_DESIGN §3.2 verdict (kept / kept_inconclusive / pending_human / revert); a change that adds emulated transaction conflicts is reverted outright, and `guard_benchmarks` must not get worse in any dimension (rule R4's hot-key benchmark); saves `perf/verdicts/*.json` |
| `measure_aws(candidate, ref?, baseline_ref?, load_cmd?, repeats?, keep?)` | v3, M4/W4.7: the raw AWS A/B — a baseline stack (rolling `<ws>-b0`), a candidate stack, ABAB load passes under the `aws-load-client` lock, Lambda REPORT/DynamoDB/SQS metrics per pass, CloudWatch invocation coverage, noise threshold, cost record. On by default; `M2S_AWS=0` opts out (and spends nothing) |
| `calibrate_aws_noise(load_cmd?, repeats?)` | B0 against B0 on AWS; writes the observed spread to `perf/aws_noise.json`, which `measure_aws` uses as its relative threshold |
| `run_aws_verdict(benchmark, baseline?, load_cmd?, repeats?, budget_usd?, proxy_better?, seed_cmd?)` | O's default verdict mode (PERF_OPTIMIZATION_DESIGN §2.2; `M2S_AWS=0` disables): the working tree against HEAD on real AWS; Lambda warm Duration and marginal cost per request are the primary dimensions, end-to-end p50/p95 and cold start are guards; a function the load never reached makes it `INCONCLUSIVE`; total cost including API Gateway is reported, not judged; saves `perf/verdicts/*-aws-*.json` |
| `update_ledger()` | Folds `output/perf_report.json` into the cross-app rule ledger `perf-rules/ledger.json` |
| `check_provenance()` | S0 gate: every `{file, line, symbol}` citation must exist and the symbol must appear within 2 lines; every endpoint must have request, responses (incl. a success one), auth and at least one business rule |
| `merge_blueprint_key(key, value_json)` | Merges one top-level key into `storage/blueprint.json` (arrays concatenate, everything else overwrites); rejects any key not in the 10-key blueprint schema; re-validates JSON after every write. This is how `m2s-architect` builds the blueprint — one field at a time, not as one giant document (see CHANGELOG for why that distinction mattered) |
| `validate_sam(template_path)` | Runs `cfn-lint` against a SAM template |
| `run_gate(phase)` | Runs the deterministic consistency checks for `blueprint` / `code` / `template` / `final` (see `gates.py`) |

`gates.py` reimplements M2S's own `tasks.yaml` C1-C12 mechanical checks (plus a B0
blueprint-completeness check) as plain Python instead of an LLM-judged CrewAI task.
C4/C5/C6 stay as "suspects" (mechanical extraction, no verdict) because they require
interpreting arbitrary generated code; everything else is a hard pass/fail gate. See
`gates.py`'s module docstring and the CHANGELOG's "P1" section for the reasoning, and
the "refactor(gates)" commit for why C7b/C8/C9 were promoted from suspects to hard
checks after initial review.

## Hooks

Both wired into `~/.openharness/settings.json` under `hooks`:

- `pre_tool_use` (`hook_guard_mcp_auth.py`, matcher `mcp_auth`): blocks the model's
  self-invoked `mcp_auth` tool calls specifically when targeting `m2s-server` (which
  needs no auth of any kind), while leaving `mcp_auth` fully usable for any other MCP
  server. Exists because the model reliably tries to "configure auth" for any newly
  connected MCP server even when told not to (see CHANGELOG's "P0" section).
- `subagent_stop` (`hook_audit_subagent_stop.py`): pure audit logging, appends one JSON
  line per subagent completion to `Mono2Sls-artifacts\M2S\runs\todo-oh\audit.log`
  (`subagent_type`, `task_id`, `status`, `return_code`, timestamp — no transcript
  content, since the hook payload never includes it). Never blocks anything
  (`block_on_failure: false`); a logging failure is swallowed, not surfaced as a
  pipeline error.

## Known environment gotchas

These aren't bugs in this project's code, but they will silently break it if
regressed:

- **`mcp` package version in `mono2esls`**: must be a **1.x** release. OpenHarness's
  own `src/openharness/mcp/client.py` reads the pre-2.0 `Tool.inputSchema` attribute
  (renamed to `input_schema` in `mcp` 2.x), so `mcp==2.x` in the OpenHarness env makes
  every MCP connection silently fail (`state=failed`, zero tools registered, no
  visible error to the model). If `mcp__m2s-server__*` tools stop showing up, check
  `pip show mcp` in `mono2esls` first. `mono2sls` is unaffected by this (server and
  client speak the same 1.x dialect there).
- **A spawned subagent dies when its parent `oh` process exits.** If you tell the
  orchestrator to "spawn and don't wait," the child gets torn down mid-work as soon as
  the parent's runtime shuts down — there is no independent detached-process survival.
  Any test harness that spawns a subagent must keep the parent process alive
  (poll `task_get` in the same session) until the subagent reaches a terminal state.
- **`conda run python -c "<multi-line script>"`** fails on Windows with
  `NotImplementedError: Support for scripts where arguments contain newlines`. Write a
  throwaway `.py` file and run that instead of inlining multi-line `-c` scripts.
- **Windows console codepage (GBK) crashes on CJK/emoji output** from a long `oh -p`
  run. Set `PYTHONIOENCODING=utf-8` and `PYTHONUTF8=1` before invoking `oh`.

## Optional request-task migration boundary (v3)

For an endpoint that multiplexes several tasks, create
`WS/storage/migration_scope.json` **before analysis (F1)**. Without this file,
the existing full-migration behavior and report/package formats are unchanged.
Example: migrate only the CLIP task family from an ML service:

```json
{
  "version": 1,
  "default_action": "retain",
  "retained_service": "original-ml",
  "routes": [{
    "id": "clip",
    "method": "POST",
    "path": "/predict",
    "selector": {
      "body_field": "entries",
      "encoding": "json",
      "allowed_tasks": [["clip", "visual"], ["clip", "textual"]]
    }
  }]
}
```

The selector reads a JSON string in the decoded request body/form field. Only
non-empty task objects under the allowed paths are selected. Mixed requests,
unknown tasks, absent/empty tasks, invalid JSON and duplicate JSON keys stay
intact at `retained_service`. This is a destination decision, not a replacement
for the original service's request validation. The service name is an identity,
not an automatically configured network destination.

This version accepts fixed literal paths only; parameterized paths and wildcards
are rejected in this opt-in configuration. Unconfigured applications keep their
existing dynamic-route behavior. Recognizing a non-empty task object does not
validate its model name or options: such task-specific errors must still produce
the original validation response in the migrated handler. For example, missing
CLIP input remains a CLIP request whose handler must preserve the original 400.

Analysis preserves every source endpoint and records `migration_scope`.
Work packages still cover the full fact base and carry `migration_routes` for
their selected subsets. Worker prompts carry the complete input boundary.
The architect must copy it to `blueprint.metadata.migration_scope`, and each
selected API function must use `migration_scope_ids: ["clip"]` (its route id)
alongside its original `entry_points`. A route still has exactly one function;
retained endpoints must not be listed as dropped. MS1 checks reject missing,
changed, duplicated or out-of-scope migration claims at every gate phase.
The same rule applies to `adapter_map.dropped_endpoints`, which must stay empty.
For a scoped migration the architect must fill `work_packages.impl_packages`
explicitly: each implementation package has a non-empty set of selected function
names, and each selected function is assigned once. Retained-only fact packages
stay in `packages` but must not create empty implementation/test tasks. Scope
copies and package subsets are checked against the input. Removing the manifest
while an existing report, blueprint or work package still declares a scope is an
error; reanalysis will preserve the existing artifacts rather than erase it.

This support establishes the planning contract and an offline classifier
(`coord.packages.request_destination`); it does **not** install a forwarding
proxy or prove generated handlers obey the boundary. Runtime dispatch,
multipart transport, retained-service reachability and numerical equivalence
need separate implementation and local integration verification before an
end-to-end run. Do not report whole-application migration based on URL coverage
or a passing structural scope check.
Until request-task dispatch verification is implemented, `run_judge` and
`run_judge_self_test` return `ERROR` with code `PARTIAL_MIGRATION_UNSUPPORTED`
before running a scoped target. The lower-level target job and final gate (MS2)
also reject it. This is a deliberate incomplete-capability boundary, not a
successful runtime validation; legacy unconfigured runs use the original judge.

## 本地混合验收（显式选择）

`run_judge(mode="local-hybrid")` 读取 `storage/local_hybrid.json` 和固定哈希的 `judge/local_hybrid_cases.json`，启动本机已有的固定 ID 镜像，在 Docker internal 网络执行请求。输入必须有 `storage/migration_scope.json`；不支持 ref/cases/functions 子集筛选。

每个请求同时送入分流入口及原服务：检查 HTTP 状态、Content-Type、响应正文、实际路由日志；向量保持 JSON 字符串格式，核对维数、有限非零值及固定绝对容差（不超过 1e-6）。每个选中任务必须有成功请求，每个选中路由必须有保留请求。测试契约是事先确定的测试范围，不等于穷尽所有业务路径。

结果为 `verification/verdict_local_hybrid.json`，原始证据保存在 `verification/local-hybrid/<唯一运行目录>/`。code/final 门禁的 MS2L 会重算证据并拒绝缺失、失败、被改动或框架/输入过期的结果。开始新一轮会使旧结果失效；失败不会沿用旧 PASS。测试结束删除本次容器及网络，保留证据和镜像。

这是补充的本地验收：不写 `verdict_judge.json`，不替代冻结裁判、V2、故障注入、覆盖率、SAM 产物检查或 AWS 实测；部分迁移最终门禁 MS2 仍保留。没有显式本地配置及历史本地结果的旧应用不启用此路径，原有阶段顺序不变。

当前执行约定：镜像内有 Python、`/ping` 健康接口、三种启动命令及按示例协议输出的 JSON 路由日志；支持同一个镜像的三种入口。范围/路由规则文件在镜像内的路径由配置提供，必须与当前工作区和框架哈希一致。CLIP 固定基线的准备命令见 `examples/immich-clip-local/README.md`。该接口可承载其他符合此运行约定的应用，不等于已经支持任意应用或任意镜像。

## 自动本地镜像产物（可选）

`build_image_artifacts()` 读取用户准备的 `storage/image_recipe.json`：固定基础镜像 digest、源文件 SHA256/目标路径、非 root 运行设置和本地分流参数。工具生成 `output/images/<run-id>/context/`、`context.json`、`compose.yaml`、`image.json`，使用已经缓存的基础镜像进行本地 OCI 构建，再把产物镜像 ID 绑定到 `storage/local_hybrid.json`。不拉取、安装、执行 RUN 指令或调用云 API。

code/final 的可选 IMG 检查会拒绝缺失、失败、输入变化或产物变化的构建记录；本地裁判同样检查镜像绑定。没有 image_recipe/image_build 的原有应用不启用此路径。源文件路径属于本机输入清单，带模型的构建上下文会占用磁盘；大体积基础 OCI 临时文件构建后自动删除。

配方表达的是已确定的实现决定，不是自动判断任意应用如何拆分。MCP 工具和免费示例链路提供确定性的产物能力；I1 本地镜像工作包接入见下节，I2 的 Lambda 产物模型仍未适配，不能宣称原 Agent DAG 已全程支持这种部分迁移。不会跳过 J6、SAM、MS2、AWS 门槛，也不会生成冒充部署成功的 SAM 模板。


### 原 v3 调度器中的本地镜像工作包（可选）

已有 migration_scope、固定本地用例和 image_recipe 的 workspace，可在 A1 的
`work_packages.impl_packages` 唯一包上声明 `"artifact_type": "local-image"`，保留原 `functions` / `dir`。
当前一个配方构建迁移/保留/入口共用的一个本地镜像 bundle，不支持多镜像包或混合 Zip 包。
未声明类型的原应用继续按原 Lambda Zip 流程运行。

I1 仍等待 A1、D1 和 J6；只把镜像包的代码输出目录改为 `output/image_sources/<dir>/`，
由 `build_image_artifacts` 按配方构建。worker 可改自己的源码和配方，收据、构建产物及派生配置由工具写入。
I1-shared 等待镜像实现完成并保留共享说明任务；包门禁检查 MS1/镜像完整性，未运行云端验收。
固定测试与正式本地验收仍按原 `local-hybrid` / MS2L 入口，不能由实现者篡改。

此接入只解决原 DAG 的镜像工作包与权限；local-image 是 HTTP 容器，不是 Lambda runtime 镜像。
SAM worker 启动前明确阻断这类包；J6、冻结裁判、默认 V2 和最终 MS2 均不放宽。
离线调度测试中的假 worker/假构建器只证明调度契约，不代表真实 Agent 全流水线或 AWS 跑通。

镜像 I1/共享任务使用路径受控文件编辑及少量受管 MCP 工具，禁止 shell、子 Agent 和其他任意执行入口；
这里使用 OpenHarness 的 `default` 权限模式，并只明确授权所需编辑/协调/构建工具；
shell、子 Agent、权限模式切换均明确拒绝，其他未授权的执行工具不能自动运行，不新增流水线阶段。
初始外部文件路径/摘要由调度器固定；新源码限于本包 image_sources，摘要由构建工具计算。
包 ID、函数集或有效目录改变时要求先协调已有任务，不沿用旧权限或依赖继续执行。


### 可选 Lambda 镜像与冻结的本地合同

在 `local-image` 配方上，可由独立操作员使用 `lambda_image.prepare_recipe` 加入已核对的固定 Web Adapter，重建后通过 `build_lambda_template` 生成 `output/lambda/template.yaml`。IAM URL、digest参数和资源配置由编译器校验，不触发AWS。普通Zip应用、已有DAG任务顺序和默认模型配置不变。

`freeze_hybrid_contract` 从通过的本地分流基线冻结声明的用例/边界；之后 `run_judge(mode="local-hybrid")` 自动绑定新运行并验收。`run_lambda_local_judge` 用固定外置RIE验证迁移用例的Lambda事件协议。code/final新增可选HCF/LIMG/LRIE证据检查，未声明这些材料的旧应用不受影响。

这些是原有工具中的显式本地准备/验收入口，不是对J6、业务标注、故障测试和完整Agent整跑的替代。SAM worker对原 `local-image` 包的阻断仍存在；云端签名分流、ECR镜像绑定和AWS实测也尚未验收。独立操作员工具不授权给实现worker。完整免费示例及已知边界见 `examples/immich-clip-local/README.md` 的Lambda段落。
