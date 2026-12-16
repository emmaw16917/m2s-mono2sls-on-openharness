"""Prompts for workers and the exception handler.

Worker prompts carry the elements of v1 SKILL §2 (stage id, absolute paths,
what to produce, rework information, the network-retry reminder) and replace
"print STAGE_COMPLETE" with the submit_task / report_blocked tools. The role
itself comes from the agent definition, passed as the system prompt.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from coord.checks import REPO
from coord.template import TaskSpec

MERGE = REPO / "m2s-mcp-server" / "m2s_merge.py"

TASK_SUMMARIES = {
    "S0": "补全每个端点的请求、响应、业务规则，每条注明出处。规格字段只能经 mcp__m2s-server__annotate_entry_point "
          "和 annotate_global_middleware 写进 storage/analysis_report.json；写完自己用 check_provenance 自查。",
    "F2": "补全每个端点的请求、响应、业务规则，每条注明出处（同 S0）。规格字段只能经 mcp__m2s-server__annotate_entry_point "
          "和 annotate_global_middleware 写进 storage/analysis_report.json；写完自己用 check_provenance 自查"
          "（按包拆分时只查本包的端点：check_provenance(endpoint=\"METHOD /path\")，别的包的端点还没写完，也不要去改）。"
          "回炉信息来自规格对账（J3）时，按你的角色说明里的\"修正模式\"只改点到的事实。",
    "S1": "按规格设计 serverless 架构：用 mcp__m2s-server__merge_blueprint_key 逐个顶层字段写 storage/blueprint.json，"
          "设计决定记进 storage/DECISIONS.md；写完自己跑 run_gate(phase=\"blueprint\") 自查并修正。",
    "V1": "STAGE_ID=V1：只看规格写测试计划、测试事件和故障场景（verification/test_plan.json、"
          "verification/events/<function>/<case>.json、verification/faults/*.json）；预期写不出来的写进 test_plan.json 的 "
          "spec_issues。写完用 run_validate(dry_run=true) 自查格式。",
    "S2": "按 blueprint 写 output/lambdas/<domain>/<name>/（handler 和依赖声明），需要时写 output/layers/shared/；"
          "写完自己跑 run_gate(phase=\"code\") 自查并修正。",
    "S3a": "STAGE_ID=S3a：写 output/template.part1.yaml（AWSTemplateFormatVersion 到 Globals、Parameters、共享资源，"
           "以第一次出现的 \"# --- END METADATA ---\" 结束）。",
    "S3b": "STAGE_ID=S3b：写 output/template.part2.yaml（Function 资源、FUNCTIONS_METADATA 块、Outputs）。",
    "S3c": "STAGE_ID=S3c：用 MERGE 合并 part1 和 part2 生成 output/template.yaml（python \"{merge}\" template \"{ws}\"），"
           "然后自己跑 run_gate(phase=\"template\") 和 validate_sam 自查并修正合并后的模板。",
    "S4": "做一致性检查，写 output/consistency_report.json。",
    "V2": "STAGE_ID=V2：执行测试、失败分诊、白盒补测、记录故障行为基准（按你的角色说明里 V2 的部分）。"
          "判定以 verification/verdict_A.json 为准；FAIL 时在工作报告的 routing 里写清退回对象。",
    "S5": "STAGE_ID=S5：在 v0 上做语义保持的性能改动（按你的角色说明）。每个保留的改动单独提交到 WS 的 git；"
          "写 output/perf_report.json。",
    # v2 (PIPELINE_V2_PLAN.md appendix A); the role docs use the v2 ids (A1/I1/I2a...).
    "A1": "按规格设计 serverless 架构：用 mcp__m2s-server__merge_blueprint_key 逐个顶层字段写 storage/blueprint.json，"
          "设计决定记进 storage/DECISIONS.md。还有三项：storage/adapter_map.json（\"适配映射\"一节）、storage/gap_inventory.json 的每条决定"
          "（\"缺口决定\"一节）、迁移带来的对外变化写成裁定（\"迁移带来的对外变化\"一节）。写完跑 run_gate(phase=\"blueprint\") 自查并修正。",
    "I1": "按 blueprint 写 output/lambdas/<domain>/<name>/：handler 和依赖声明，需要时写 output/layers/shared/；"
          "写完跑 run_gate(phase=\"code\") 自查并修正，再按\"用裁判自测\"一节用 mcp__m2s-server__run_judge_self_test 对自己的函数跑裁判用例。",
    "I2a": "这一步是角色说明里的 STAGE_ID=I2a：写 output/template.part1.yaml（AWSTemplateFormatVersion 到 Globals、Parameters、共享资源，"
           "以第一次出现的 \"# --- END METADATA ---\" 结束）。",
    "I2b": "这一步是角色说明里的 STAGE_ID=I2b：写 output/template.part2.yaml（Function 资源、FUNCTIONS_METADATA 块、Outputs）。",
    "I2c": "这一步是角色说明里的 STAGE_ID=I2c：用 MERGE 合并 part1 和 part2 生成 output/template.yaml（python \"{merge}\" template \"{ws}\"），"
           "然后自己跑 run_gate(phase=\"template\") 和 validate_sam 自查并修正合并后的模板。",
    "I3": "这一步是角色说明里的 S4：做一致性检查，写 output/consistency_report.json。",
    "O": "在 B0 上做语义保持的性能改动（按你的角色说明）。每个保留的改动单独提交到 WS 的 git；"
         "写 output/perf_report.json，最后写 storage/stage_reports/O.json。",
    "O1": "O1/P 方式 B：写 perf/benchmarks/** 并提交，测基线，写 perf/candidates.json 候选计划"
          "（A1/D1/I1/I2 各一个 owner，最多 5 个）和 storage/stage_reports/O1.json。"
          "不写 output/**、blueprint、模板、delta tests 或 judge。",
    "O2": "在 B0P 上做局部、语义保持的性能改动（按你的角色说明）。每个保留的改动单独提交；"
          "写 output/perf_report.json 和 storage/stage_reports/O2.json。",
}

# v2 role modes (PIPELINE_V2_PLAN.md): the role doc has a section per mode.
MODE_SUMMARIES = {
    "J1": "MODE: J1。只看事实库（用 mcp__m2s-server__judge_facts 读，不要整个打印 analysis_report.json，"
          "也不要读工具源码），写裁判用例：judge/cases/<接口 slug>/<用例>.json、"
          "judge/fixtures/、judge/faults/、judge/identities.json（需要时 judge/uncovered.json）。按你的角色说明里"
          "\"J1\"一节写；写完用 mcp__m2s-server__check_judge_assets 自查，直到 PASS。单体源码对你是关闭的。",
    "J3": "MODE: J3。给 judge/reconcile.json 里的每一条差异（J1 按事实库写的 predicted 和单体实际输出对不上的地方）分类，"
          "写进 judge/reconcile_classes.json：fact_error / needs_ruling / case_error / mask_gap，每条写 reason（证据）。"
          "mask_gap 要同时在 judge/mask_rules.json 里补屏蔽规则。按你的角色说明里\"J3\"一节做。",
    "ruling": "MODE: ruling。规格对账发现单体的某些行为需要裁定，差异清单在下面的回炉信息里。按你的角色说明里"
              "\"ruling\"一节，逐条用 mcp__m2s-server__record_ruling 裁定。",
    "J4": "MODE: J4。白盒补测：可以读单体源码。按 judge/coverage_monolith/summary.json 里还没走到的行（第二轮起还有"
          "回炉信息里的 gap 变异体）补用例 judge/cases/<接口 slug>/wb-*.json；代码里有、事实库没有的规则写进 "
          "judge/spec_issues.json。按你的角色说明里\"J4\"一节做，用 mcp__m2s-server__check_judge_assets 自查到 PASS。",
    "J5": "MODE: J5。给 judge/judge_validation.json 里没被抓住的变异体分类（equivalent / gap），写进 "
          "judge/mutant_classes.json。按你的角色说明里\"J5\"一节做，用 mcp__m2s-server__check_mutant_classes 自查到 PASS。",
    "G2": "MODE: G2。storage/gap_inventory.json 已由 gap_scan 按机械信号写好。按你的角色说明里\"MODE: G2\"一节：核对这些条目，"
          "读单体代码补上信号认不出来的缺口。不写决定，不改事实库。用 mcp__m2s-server__check_gap_inventory 自查到 PASS。",
    "gaps": "MODE: gaps。按你的角色说明里\"缺口决定\"和\"MODE: gaps\"两节，对 storage/gap_inventory.json 的每一条写决定，"
            "并写进 storage/DECISIONS.md。不改 blueprint，不读 output/lambdas/ 下的代码，不改 judge/。"
            "用 mcp__m2s-server__check_gap_inventory(require_decided=true) 自查到 PASS。",
    "D1": "MODE: D1。在写代码之前，按缺口决定和规则手册的必须规则写增量测试：verification/delta/events/<函数>/<用例>.json、"
          "verification/delta/faults/*.json。按你的角色说明里\"D1\"一节写；实现代码和单体源码对你都是关闭的。"
          "用 mcp__m2s-server__run_validate(dry_run=true, assets=\"verification/delta\") 自查到 PASS。",
    "V3": "MODE: V3。实现已经有了。在增量测试上跑 run_validate、run_coverage、run_equivalence(record, label=B0)，都带 "
          "assets=\"verification/delta\"。按你的角色说明里\"V3\"一节做；失败要分诊，写进工作报告的 routing。不改测试、不改代码。",
    "fix": "MODE: fix。实现已经有了（output/）。按下面的回炉信息只改点到的地方，不要重写。其余按你的角色说明，写完照常用 "
           "run_gate 自查。工作报告的 fixes 列出每一条回炉信息改了什么。",
    "adapter": "MODE: adapter。迁移已经完成（blueprint 和 output/ 都在），只缺适配映射：按你的角色说明里"
               "\"适配映射\"和\"MODE: adapter\"两节，写 storage/adapter_map.json，用 "
               "mcp__m2s-server__check_adapter_map 自查到 PASS。不改 blueprint，不读 output/lambdas/ 下的代码，不改 judge/。",
    "candidate": "MODE: candidate（性能候选实现）。按下面的候选 JSON 只实现这一个候选，完成并提交后调用 submit_task；"
                 "不要测量判决，不要实现别的候选。",
    "O1M": "MODE: O1M（性能候选测量）。只测下面这一个候选：四项正确性检查 + RIE/AWS 判决，"
           "写 perf/verdicts/<候选 id>.json 和你的工作报告；不改代码、测试、blueprint 或模板。",
    "V3P": "MODE: V3P（B0P 全量复验）。对 B0P 候选重跑全量 delta 验证、覆盖率和等价性，并记录 "
           "verification/fault_baseline_B0P.json；写 verification/verdict_delta.json 和 storage/stage_reports/V3P.json。",
}

IMPL_NOTE = ("需要知道\"要保持哪些行为\"时，只引用规格本身：analysis_report.json 的出处、blueprint.json 的字段"
             "（包括 metadata.spec_resolutions）。")


def _feedback_block(feedback: list[dict[str, Any]]) -> str:
    if not feedback:
        return ""
    parts = ["## 回炉信息（调度器转来的，请据此修正）"]
    for index, item in enumerate(feedback, 1):
        parts.append(f"### {index}. 来自 {item.get('source', 'dispatcher')}\n{item.get('text', '').strip()}")
    return "\n\n".join(parts)


def _o_measurement_note() -> str:
    """O's measurement section: AWS is the default; M2S_AWS=0 opts out."""
    from coord import aws as aws_mod

    if not aws_mod.enabled():
        return (
            "## 性能判决（AWS 实测已关闭）\n"
            "M2S_AWS=0：不要部署到 AWS，也不要调用 measure_aws / run_aws_verdict。"
            "用 run_rie_verdict（本地 Docker RIE，5 轮：每轮 1 冷 + 30 热）判决；Docker 也不可用时用 "
            "run_proxy_metrics，并在 perf_report.json 里把它标成低置信度。"
        )
    load_cmd = os.environ.get("M2S_AWS_LOAD_CMD", "").strip()
    budget = os.environ.get("M2S_AWS_BUDGET_USD", "").strip()
    lines = [
        "## 性能判决（AWS 实测已开启）",
        "AWS 实测默认开启：O1M 候选或 O2 改动用真 AWS 实测判决（PERF_OPTIMIZATION_DESIGN.md §2.2）；"
        "不想花钱时由发起运行的人设置 M2S_AWS=0。",
        "- 只有性能判决走 AWS。语义保持的检查照旧先在本地做完，并且用 `mode=\"local\"`（不需要 Docker、不花钱）："
        "run_judge(mode=\"local\")、run_validate(mode=\"local\")、run_coverage(mode=\"local\")、run_equivalence(mode=\"diff\")。",
        "- 噪声阈值默认 0.10（没有 perf/aws_noise.json 时工具用它）。只有环境变量 M2S_AWS_CALIBRATE=1 时，"
        "才先跑 calibrate_aws_noise（它会多部署一个 B0 栈并多跑几轮负载；省钱/冒烟时跳过）。",
        "- 每个改动单独测：提交前在工作树上调用 run_aws_verdict(benchmark=..., baseline=\"HEAD\")；一个改动一条基准，"
        "互相有影响的改动分开测。",
        "- 判据：Lambda 热调用 Duration 和每请求边际成本（Lambda 时长 + 请求 + DynamoDB + SQS，不含 API Gateway）为主；"
        "端到端 p50、p95 和冷启动是 guard，明显变差就 pending_human；负载没走到的函数判 INCONCLUSIVE，先修负载再判。"
        "总成本（含 API Gateway）只写报告，不参与判决；不再做 0/5/15ms 的模拟时延扫描。",
        "- 调用 run_aws_verdict 之前可以先跑 run_proxy_metrics（快、免费）；代理指标更好时传 proxy_better=true，"
        "AWS 无显著差异才会判 kept_inconclusive。",
        "- 只有 kept / kept_inconclusive 才提交这个改动；revert 就退回；pending_human 和 INCONCLUSIVE 原样写进 "
        "perf_report.json 的 evidence 和 stage report，交给人。",
        "- 把 run_aws_verdict 返回的 verdict、dimensions、guards、cost、saved_to 记进 output/perf_report.json 对应改动的 "
        "evidence.aws；报告顶层写 \"judged_with\": \"aws\"。",
        "- 不要自己改 M2S_AWS 或绕过预算；AWS 费用由发起运行的人承担。",
    ]
    if load_cmd:
        lines.append(f"- 负载命令（直接传给 run_aws_verdict 的 load_cmd）：`{load_cmd}`")
    else:
        lines.append("- 环境里没有 M2S_AWS_LOAD_CMD：先用 report_blocked 说明缺少负载命令，不要自己编一个去压测。")
    if os.environ.get("M2S_AWS_SEED_CMD", "").strip():
        lines.append("- 环境里有 M2S_AWS_SEED_CMD：run_aws_verdict 会在每个栈部署后、测量开始前自动运行一次"
                     "（灌 benchmark 的 fixtures/generate 数据），不需要你手动传参。")
    if budget:
        lines.append(f"- 预算（run_aws_verdict 的 budget_usd）：{budget}；估计超过它就判 pending_human。")
    return "\n".join(lines)


def worker_prompt(spec: TaskSpec, ws: Path, monolith: Path, attempt: int,
                  feedback: list[dict[str, Any]], extra: str = "") -> str:
    summary = (MODE_SUMMARIES.get(spec.mode or "") or TASK_SUMMARIES.get(spec.id)
               or f"STAGE_ID={spec.id}：按你的角色说明完成这一阶段。").format(merge=MERGE, ws=ws)
    if spec.mode == "local-image":
        summary = ("这是显式 local-image 工作包，优先于角色说明中的 Zip Lambda 目录约定。"
                   "只编辑 scope 内的 output/image_sources 源文件和 storage/image_recipe.json；"
                   "保留固定用例、模型、原服务及迁移边界；本包源码 sha256 由受管构建工具计算，外部输入必须保持固定摘要。"
                   "此任务禁用 shell、子 Agent 和其他执行工具；用路径受控的 file_write/file_edit 编辑，不要切换权限模式。"
                   "调用 build_image_artifacts 构建并检查返回状态，再写工作报告并 submit_task。"
                   "产物目录、构建收据和派生配置只由工具写入，不要手工改。"
                   "调度器在提交后检查 MS1 和镜像完整性；这是本地 HTTP 镜像，尚不支持 Lambda/SAM/V2 部署验收。")
    elif spec.mode == "local-image-shared":
        summary = ("本地镜像工作包已包含共享文件；核对配方和共享约定，只写 DECISIONS/工作报告。"
                   "不创建 Zip layers、不重新构建镜像、不改裁判，完成后 submit_task；不宣称 Lambda/SAM 通过。")
    # A task the monolith is closed to (deny_read: monolith) is not told where it is.
    paths = ([] if "monolith" in spec.deny_read else [f"- MONOLITH = {monolith}"]) + [f"- WS = {ws}"]
    if spec.id in ("S3c", "I2c") or spec.extra.get("candidate_kind") == "I2":
        paths.append(f"- MERGE = {MERGE}")
    scope = "、".join(spec.scope) or "（无）"
    sections = [
        f"STAGE_ID: {spec.id}" + (f"\nMODE: {spec.mode}" if spec.mode else ""),
        "这是 m2s 迁移流水线的一个任务，由 v3 调度器派发；你的角色说明已经在系统提示词里。"
        f"这是这个任务第 {attempt} 次尝试。",
        "## 绝对路径\n" + "\n".join(paths),
        "## 任务\n" + summary + (f"\n\n{extra.strip()}" if extra.strip() else ""),
    ]
    from coord.packages import load_migration_scope
    migration_scope = load_migration_scope(ws)
    if migration_scope is not None:
        sections.append(
            "## 本次显式迁移边界（优先于角色说明中的全量迁移要求）\n"
            "storage/migration_scope.json 是用户输入，不要修改。完整源规格仍需标注，不能删除保留端点来凑覆盖率。"
            "只迁移下列 routes 的 selector 允许的非空任务组合；其他路由、混合任务、未知或无法解析的请求"
            "整次保留在 retained_service，不拆请求、不丢字段、不改业务报错。\n"
            "A1 将这份配置原样写入 blueprint.metadata.migration_scope；每个选中路由仍恰好一个 API 函数，"
            "函数用 migration_scope_ids 列出对应 route id，entry_points 保留原 HTTP 路由。"
            "保留功能不得写入 dropped_functions 或 adapter_map.dropped_endpoints。"
            "A1 必须填写 work_packages.impl_packages，每个实现包包含非空函数集合，恰好覆盖选中函数一次；"
            "不要给只保留的事实包建空实现包，也不要修改 migration_scope/migration_routes。"
            "显式范围目前只支持固定路径。I1 只实现选中的任务，保持原调用契约；"
            "测试需要分别覆盖选中请求和保留/混合请求，不能把 URL 覆盖当作全部任务已迁移。"
            "已识别任务内部的模型参数等业务错误仍应由 handler 保留原响应。"
            "默认 run_judge/run_judge_self_test 仍不支持部分迁移的部署验收，最终门禁 MS2 保留。"
            "若已由用户准备 storage/local_hybrid.json，可显式 run_judge(mode=\"local-hybrid\") 执行本地请求分流/向量对照；"
            "证据写 verification/verdict_local_hybrid.json，由 code/final 门禁 MS2L 检查。"
            "这是补充本地验收，不是 V2/AWS/完整迁移通过；不得修改固定用例或配置凑绿灯。"
            "部署验收尚不支持时，按既有 report_blocked 流程报告。\n"
            "```json\n" + json.dumps(migration_scope, ensure_ascii=False, indent=2) + "\n```"
        )
    if spec.role == "m2s-architect" and (ws / "storage/image_recipe.json").is_file():
        sections.append("## 已准备的本地镜像配方\n"
                        "若本次实现使用 storage/image_recipe.json，在唯一的 impl_packages 包中显式写 "
                        "artifact_type=local-image，保留非空 functions 和迁移范围；当前不支持多个镜像包或混合 Zip 包。"
                        "这是本地镜像工作包声明，不代表 Lambda Image/SAM 兼容；原 J6 和最终验收要求仍保留。")
    if spec.role == "m2s-validator":
        import gates

        # The validator role expects this input; final still runs independently
        # after submission, including the newly written consistency report.
        report = gates.run_gate("template", str(ws))
        sections.append("## 一致性检查输入（当前 gate(template)）\n```json\n"
                        + json.dumps(report, ensure_ascii=False, indent=1) + "\n```")
        sections.append(
            "## 调度器下的一致性校验\n"
            "本阶段只写报告，不要尝试修改代码或模板。角色说明中的直接修复只适用于获准写入的文件；"
            "当前 scope 是报告文件。核对上述机械失败与 suspects，按角色说明运行 validate_sam 并写报告。"
            "若发现需要修改代码或模板的真实问题，写 FAIL 报告（UNABLE_TO_FIX），然后调用 "
            "report_blocked(reason, evidence, suspected_module) 并结束；"
            "suspected_module 用 code 或 template，证据包含受影响的函数/共享层、路径和检查项，"
            "由现有返工流程交回负责人。若怀疑检查工具误报，报告证据并结束，不要修改工具或反复探查运行环境。"
            "没有问题时写 PASS 报告并 submit_task，不要因没有修复而跳过报告。"
        )
    if spec.id in ("O", "O2") or spec.mode in ("O1", "O1M"):
        sections.append(_o_measurement_note())
    if spec.mode in ("candidate", "O1M"):
        candidate = spec.extra.get("candidate") or {}
        cid = spec.extra.get("candidate_id")
        if spec.mode == "candidate":
            sections.append(
                "## 性能候选\n"
                f"只实现候选 `{cid}`（owner：{spec.extra.get('candidate_owner')}），JSON：\n"
                f"```json\n{json.dumps(candidate, ensure_ascii=False, indent=1)[:6000]}\n```\n"
                "写完后用 `git -C WS add <你的 scope> && git -C WS commit -m \"perf(cand-"
                f"{cid}): <一句话>\"` 提交，报告里的 `commit` 写这个 sha。"
                "不要自己跑性能判决，也不要实现候选以外的改动。"
            )
        else:
            sections.append(
                "## 性能候选测量\n"
                f"测候选 `{cid}`，JSON：\n```json\n{json.dumps(candidate, ensure_ascii=False, indent=1)[:6000]}\n```\n"
                f"判决写到 `WS/perf/verdicts/{cid}.json`；候选 owner 的 commit 从 "
                f"`storage/stage_reports/{str(spec.id)[:-len('-measure')]}-owner.json` 的 `commit` 取。"
            )
    if spec.line == "impl":
        sections.append(IMPL_NOTE)
    if spec.extra.get("package") == "shared" and spec.mode != "local-image-shared":
        sections.append(
            "## 共享任务\n"
            "这是按工作包展开后的共享任务：不负责某个包的接口，而是处理被多个包共用的部分。"
            "先看 `WS/storage/work_packages.json` 的 `shared_code`（被 2 个以上包用到的函数）和 "
            "`analysis_report.json` 的 `global_middleware`，按角色说明里的「共享代码」一节处理；"
            "每个共享条目只写一次，包任务会引用它。"
        )
    if spec.extra.get("room_id"):
        from coord import rooms as rooms_mod

        room_id = str(spec.extra["room_id"])
        kind = str(spec.extra.get("room_kind") or "spec")
        role = str(spec.extra.get("room_role") or spec.role or "")
        state = rooms_mod.load(ws / "coord", room_id) or {}
        history = rooms_mod.messages(ws, room_id)
        sections.append(
            "## 讨论室\n"
            f"这是 {kind} 讨论室 `{room_id}`，主题：{state.get('theme', '')}。你这一轮以 `{role}` 身份发言。\n"
            "规则：只在你这一轮发言；用 `mcp__m2s-server__room_post(room_id, kind, body)` 提交一条意见，"
            "然后用 `submit_task` 结束。不要修改工作区文件（这是讨论，不是实现）。\n"
            "讨论室和公告板里给实现线看的内容只能有：失败的函数、出处、期望和实际结果；"
            "不能出现 verification/ 下的路径或原文，否则会被拒绝。\n"
            "spec 讨论室：architect 的发言里用 `record_ruling` 写出结论；triage 讨论室："
            "每个嫌疑模块用 JSON 归因 {\"module\": \"code|template|spec|任务 id\", \"reason\": \"...\", \"confidence\": \"high|medium|low\"}。\n"
            "当前讨论：\n" + json.dumps(history[-12:], ensure_ascii=False, indent=1)
        )
    block = _feedback_block(feedback)
    if block:
        sections.append(block)
    sections.append(
        "## 完成方式\n"
        f"1. 写工作报告 WS/storage/stage_reports/{spec.id}.json（格式按你的角色说明）。\n"
        "2. 调用 mcp__m2s-server__submit_task(summary=...) 提交，然后结束会话。不需要再输出 STAGE_COMPLETE。\n"
        "3. 做不下去时，调用 mcp__m2s-server__report_blocked(reason, evidence, suspected_module)，然后结束会话；"
        "认为是更早阶段的问题时，在 suspected_module 写那个阶段（例如 S2），并在 evidence 里给出证据。\n"
        f"4. 调度器会自己运行这个任务的检查（{', '.join(spec.check) or '无'}），你的自述不作为判定依据。"
    )
    sections.append(
        "## 注意\n"
        "- 如果调用工具或等待过程中遇到网络错误（例如 'Network error: Connection error'），重试 1-2 次再继续，"
        "不要因为一次网络错误就直接放弃或提前结束。\n"
        f"- 只改这个任务范围内的文件：{scope}。范围之外的改动会被撤销，这次尝试判为失败。\n"
        "- 不要修改流水线自己的工具：m2s-mcp-server/、.openharness/、~/.openharness/ 下的文件。\n"
        "- 不要读写 WS/coord/（调度器的内部状态）。不要调用 mcp_auth。\n"
        "- 不要读别的工作区（WS 所在 runs/ 目录下的其他目录、runs-prev-*），也不要参照它们的产物。\n"
        "- 这份说明可以随时用 mcp__m2s-server__get_task_context 重新取回。"
    )
    return "\n\n".join(sections)


HANDLER_SYSTEM_PROMPT = """你是 m2s 迁移流水线 v3 的异常处理者。调度器是确定性的程序，遇到它的规则判断不了的情况时，才会启动你。

你的职责：读案情材料和本次运行的处理记录，做一个决定，然后结束会话。
- 只能通过 mcp__m2s-server__handler_decide 输出决定，调用一次；
- 不要修改工作区里的任何产物，不要修改流水线的工具；
- 判断不了就选择 escalate（交给人），不要猜。
- 处理记录里标题为「人的决定」的条目是人已经做过的决定：同一件事没有新证据时，照它办，不要再交给人。

可选的决定：
- retry：让同一个任务再试一次，在 feedback 里写清这次要怎么改；
- reroute：退回更早的任务（target 写任务编号，例如 S2），feedback 写清问题；
- escalate：交给人，在 rationale 里写清要人判断什么；
- ok：只用于阶段复查，表示没有发现需要处理的问题。

给实现线任务（S1、S2、S3a、S3b、S3c、S4）的 feedback 只能用规格的语言：接口、字段、状态码、表状态、业务规则、gate 的检查项。
不能写测试用例、fixture、断言写法或 verification/ 下的路径。
v2 流水线（任务 A1、I1、I2）里裁判用例对实现线可见，可以引用 judge/ 下的用例；增量测试 verification/delta/ 仍然不能写给实现线。
裁判冻结之后谁都不能改 judge/，分诊也不能。

v2 里裁判判失败时，先看差异是不是迁移带来的：
- 规则手册默认做法的必然结果（例如未登录由网关应答 401，响应体和头和单体不同）：用 mcp__m2s-server__record_ruling 记一条 category 为 migration-change 的裁定，
  affected_cases 精确到步骤（写 用例#步骤，不要写整个用例，否则同一个用例里其他步骤的差异也被放过了），basis 写规则手册的哪一条，然后 retry；
- 这是有人选择不照搬单体（例如修掉单体的 500）：不要自己裁定，escalate 交给人；
- 其他：是代码或设计的问题，reroute。"""


def handler_prompt(case_id: str, case_file: Path, journal: Path, ws: Path, kind: str) -> str:
    what = "阶段复查：检查到目前为止的运行有没有需要处理的问题" if kind == "review" else "一个调度器处理不了的异常"
    return (
        f"案例编号：{case_id}（{what}）\n\n"
        f"- 案情材料：{case_file}\n"
        f"- 本次运行之前的处理记录：{journal}（可能为空）\n"
        f"- 工作区：{ws}（只读）\n\n"
        "先读案情材料和处理记录，需要时再读工作区里的相关文件；然后调用一次 "
        f"mcp__m2s-server__handler_decide(case=\"{case_id}\", action=..., target=..., feedback=..., rationale=...)，结束会话。\n"
        "遇到网络错误时重试 1-2 次。"
    )
