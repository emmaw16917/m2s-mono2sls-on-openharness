"""Prompts for rsi-mono2esls workers and the exception handler."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    DecompositionPlan,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    UnitRecommendations,
    WorkloadProfile,
)

STAGE_SCHEMAS: dict[str, Any] = {
    "A1": ("WS/storage/monolith_profile.json", MonolithProfile),
    "A2": ("WS/storage/workload_profile.json", WorkloadProfile),
    "A3": ("WS/storage/baseline_spec.json", BaselineSpec),
    "A4": ("WS/storage/calibration_report.json", CalibrationReport),
    "B1": ("WS/storage/b1_units.json", DecompositionPlan),
    "B2": ("WS/storage/b2_recommendations.json", UnitRecommendations),
    "B3": ("WS/storage/b3_entry.json", EntryTopologyPlan),
    "B4": ("WS/storage/migration_plan.json", MigrationPlan),
    "E_INIT": ("WS/eval/variants/<VARIANT>-init.json", DiagnosticEvalReport),
    "D_LOCAL": ("WS/eval/variants/<VARIANT>-round-<N>.json", DiagnosticEvalReport),
}

STAGE_SUMMARIES = {
    "A1": "分析单体代码库（静态分析为主，允许本地轻量探测），产出 WS/storage/monolith_profile.json（严格符合 MonolithProfile schema；若原生已使用 DynamoDB，database.engine_family 填 'dynamodb'）。",
    "A2": "构建或复用功能测试套件（若仓库内 Mono2Sls-artifacts/tests/e2e-test-suite-<app> 存在可直接复制到 WS/tests/functional/ 复用并适配 custom_jwt）、冻结业务请求类别与混合比（权重和=1.0，frozen=true）、定义业务结果单位、准备种子数据脚本（WS/seed_data/）及压测场景配置（WS/loadtest/），产出 WS/storage/workload_profile.json。",
    "A3": "按 S-b 规则选择单体主机规格（默认 m7g.large，严禁 t 族；原生 DynamoDB 单体在 baseline_spec 中设 db_engine='dynamodb', db_instance_class='on-demand'），优先调用 mcp__rsi-server__generate_baseline_cdk_tool 一键生成 WS/baseline_infra/ 参数化 CDK v2 工程（单 AZ LaunchTemplate + 双 AZ ALB + 无 NAT + CPU 70% ASG + 隔离前缀表），调用 check_cdk_compliance(..., output_path='baseline_infra/cdk_compliance.json') 合规自检后真实部署并导入种子数据，验证 HTTP 连通后产出 WS/storage/baseline_spec.json。",
    "A4": "在真实部署的 M-asg 上先跑通 WS/tests/functional/ 验证健康；将 ASG 锁为 1 台（M-ref），优先用 `python -m rsi_mono2esls bench-sweep` 或 mcp__rsi-server__run_in_region_load_point(scenarios_path=...) 施加 3-4 档阶梯开环速率，结合 collect_ec2_asg_cpu_tool(start_utc=..., end_utc=...) 调用 fit_calibration_tool 生成 WS/storage/calibration_report.json；随后恢复 M-asg 测完代表负载点归档至 WS/eval/masg_baseline/，并在归档后立即销毁 baseline_infra 栈（npx cdk destroy --force）释放单体常驻 EC2/ALB 控费！",
    "B1": "执行 4 步定性收敛划出候选服务单位（标注 online-api / async-worker / scheduled-job / internal-service 技术角色）、调用与事务依赖图及内嵌库/横切承载清单；必须用 query_seeds('服务边界') 检索并引用 Seed ID，产出 WS/storage/b1_units.json。",
    "B2": "对每个候选单位先调用 run_hard_gate_unit 执行硬约束过滤，再基于 Seed 库输出定性推荐档位与 Top-k 排序，100% 显式引用 Seed ID，产出 WS/storage/b2_recommendations.json。",
    "B3": "决策工作负载级唯一对外入口、VPC/NAT 网络边界与 H7 认证承载，调用 run_hard_gate_entry 自查并 100% 引用 Seed ID，产出 WS/storage/b3_entry.json。",
    "B4": "执行工作负载级汇总、5 类全局一致性冲突消解与一阶 F_n/v_n 优势区间预判，调用 validate_migration_plan 自查确保 0 硬冲突与 100% Seed ID 溯源，并给出带显式 priority（1 最高，零固定费无悔项优先）、depends_on_variant 与 expected_f_n_delta_hourly_usd 的 d_arch_candidates 供 D-arch 对称验证，产出 WS/storage/migration_plan.json。",
    "C1_SHARED": "仅实现 WS/output/repo/shared/ 跨切基础设施、tools/ 打包脚手架与 tests/conftest.py 公共测试夹具，为后续各服务单位并行实现建立稳定契约。",
    "C1_UNIT": "基于已完成的 output/repo/shared/ 公共契约，仅在自己负责的 output/repo/services/<unit>/ 与对应单测文件内实现该微服务单元代码与单元测试。",
    "C1": "按选定方案（若 VARIANT 为 v1/v2，读取 WS/storage/variants/<VARIANT>_spec.json 并在 output/repo 增量实施架构变体）在 WS/output/repo/ 完成 Monorepo 重构（services/, shared/, infra/, tests/）、按需最小打包、基础工程最佳实践（handler 外初始化、keep-alive、幂等、保持 H3 完全相同的 /api/... 路径与 H7 JWT 认证语义）及 Q3.6 追踪透传。C1 严格使用统一初始默认档位（Arm64 / 512MB / 无预置并发）。",
    "C2": "在 WS/output/repo/infra/ 编写 AWS CDK TypeScript 独立全栈应用（栈名 rsi-<app>-<VARIANT>，打标签 rsi:run=<WS目录名>，创建独立前缀 DynamoDB 表并写入种子数据），运行 npx cdk synth 后调用 check_cdk_compliance(cdk_out_path=..., output_path='storage/variants/<VARIANT>/cdk_compliance.json') 并同步一份至 storage/cdk_compliance.json，随后执行 npx cdk deploy --require-approval never 真实部署到 us-east-1，并调用 verify_live_env_readback_tool 核验线上 Lambda 环境变量无静默丢失，把端点 URL、函数名清单、表名写入 WS/output/repo/infra/stack_outputs_<VARIANT>.json。",
    "C3": "针对当前 VARIANT 的真实 AWS 部署端点（读取 stack_outputs_<VARIANT>.json）运行 WS/tests/functional/ 全量功能契约测试，并直接调用内置工具 mcp__rsi-server__run_c3_probes_tool 完成 API Gateway 路由对齐、H7 鉴权隔离与零错误/零 DLQ 核验，如实写入 WS/storage/c3_functional_gate.json（并备份至 storage/variants/<VARIANT>/c3_functional_gate.json）。",
    "E_INIT": "对当前 VARIANT 的真实 AWS 部署栈使用 run_in_region_load_point(scenarios_path=...) 或 `python -m rsi_mono2esls bench-sweep` 运行关键代表负载点（L1, L4, L6_15x, BURST），调用 collect_lambda_reports_tool(start_utc=..., end_utc=...) 精确按窗口采集真实 CloudWatch REPORT 计费用量，调用 evaluate_categories_against_slo_tool 与 compute_point_cost_tool 计算目标单位业务结果成本与瓶颈类别 p99，写入 WS/eval/variants/<VARIANT>-init.json。",
    "D_LOCAL": "基于最新 WS/eval/variants/<VARIANT>-best.json 的动态最差超标比（max(p99/budget)）与 query_seeds(prefix='SEED-TUNE') 先验，在 WS/output/repo/ 执行【单轮仅 1 个聚焦假设】的改动，完成 1 次部署 + verify_live_env_readback_tool 环境变量回读校验 + 1 次 C3 回归 + 1 次瓶颈点压测（run_in_region_load_point(scenarios_path=...) + collect_lambda_reports_tool(start_utc=..., end_utc=...)），将结果写入 WS/eval/variants/<VARIANT>-round-<当前轮次>.json。调度器会按两阶段约束规则自动校验保留或回滚。",
    "E_FULL": "读取 WS/eval/winner_selection.json 确认最终胜出 VARIANT（若该栈已不在线则切回胜出分支重新 npx cdk deploy），优先用 `python -m rsi_mono2esls bench-sweep` 批跑 L0..L5 / L6_15x / BURST 全负载点，结合 collect_lambda_reports_tool(start_utc=..., end_utc=...)、compute_point_cost_tool、attribute_flow_costs_tool 与 solve_inflection_tool 计算成本与拐点 R*/u*/N*，写入 WS/eval/e_full_metrics_and_cost.json。",
    "E5": "汇总全量评估结果、O7 三层验收（L1/L2/L3，其中 L3 严格基于 tuned vs tuned）与 2x2 四象限消融对照表，生成 WS/eval/evaluation_report.md 并用 record_o6_case_note 写回最终实测台账。",
}


def _feedback_block(feedback: list[dict[str, Any]]) -> str:
    if not feedback:
        return ""
    parts = ["## 回炉 / 上游反馈信息（请严格据此修正）"]
    for index, item in enumerate(feedback, 1):
        parts.append(f"### {index}. 来自 {item.get('source', 'dispatcher')}\n{item.get('text', '').strip()}")
    return "\n\n".join(parts)


def worker_prompt(
    spec: TaskSpec,
    ws: Path,
    monolith: Path,
    attempt: int,
    feedback: list[dict[str, Any]],
    extra: str = "",
    fast_eval: bool = False,
) -> str:
    stage_key = spec.stage or spec.id
    summary = STAGE_SUMMARIES.get(stage_key, f"完成阶段任务 {spec.id}（按你的系统角色说明执行）。")
    if fast_eval and stage_key in ("A4", "E_INIT", "D_LOCAL", "E_FULL"):
        summary += (
            "\n\n【快速真实 AWS 验证模式（--fast-eval 已启用）】：所有基础设施、部署、功能契约测试与 CloudWatch/REPORT 采集必须 100% 在真实 AWS us-east-1 执行，"
            "但为节省实验等待时长，每个稳态压测负载点的持续时间缩短为 `duration_s=45~60` 秒（突发波形峰值段 60 秒 + 回落段 45 秒），无需等待 10-20 分钟长窗口。"
        )
    if stage_key == "D_LOCAL":
        state_file = ws / "coord" / f"d_local_{spec.variant or 'v0'}_state.json"
        next_r = 1
        if state_file.is_file():
            try:
                import json as _json

                next_r = int(_json.loads(state_file.read_text(encoding="utf-8")).get("round", 0)) + 1
            except Exception:
                next_r = 1
        summary += f"\n\n【当前 D_LOCAL 轮次】：第 `{next_r}` 轮，请将本轮调优并重部署实测后的诊断结果写入 `WS/eval/variants/{spec.variant or 'v0'}-round-{next_r}.json`。"
    variant_line = f"\n- VARIANT = {spec.variant}（请在对应架构分支/产物前缀下操作）" if spec.variant else ""
    scope = "、".join(spec.scope) or "（无）"

    sections = [
        f"TASK_ID: {spec.id}" + (f" (STAGE={spec.stage}, VARIANT={spec.variant})" if spec.variant else ""),
        f"这是 rsi-mono2esls 混合架构迁移流水线的任务，第 {attempt} 次尝试。",
        f"## 绝对路径\n- MONOLITH = {monolith}\n- WS = {ws}\n- OFFICIAL_TESTS_DIR = {monolith.parents[1] / 'tests'}{variant_line}",
        "## 任务目标\n" + summary + (f"\n\n{extra.strip()}" if extra.strip() else ""),
    ]
    if stage_key in STAGE_SCHEMAS:
        out_label, model_cls = STAGE_SCHEMAS[stage_key]
        schema_str = json.dumps(model_cls.model_json_schema(), ensure_ascii=False, indent=2)
        sections.append(f"## 产物 `{out_label}` 严格 JSON Schema（所有必填字段与枚举值以此为准）\n```json\n{schema_str}\n```")
    block = _feedback_block(feedback)
    if block:
        sections.append(block)

    sections.append(
        "## 完成与提交方式\n"
        f"1. 写入阶段报告 WS/storage/stage_reports/{spec.id}.json。\n"
        "2. 调用 mcp__rsi-server__submit_task(summary=...) 提交并立即结束会话。\n"
        "3. 若发现上游架构硬阻塞或无法继续，调用 mcp__rsi-server__report_blocked(reason=..., evidence=..., "
        "suspected_module=..., architectural_blocker=...) 并结束会话。\n"
        f"4. 调度器将运行确定性门禁检查：{', '.join(spec.check) or '无'}。"
    )
    sections.append(
        "## 边界纪律与轮次预算（C-OPT-1）\n"
        f"- 仅允许修改写范围内的文件：{scope}；越界修改会被影子快照自动撤销并判本次尝试失败。\n"
        f"- **轮次预算与收尾预警**：本任务最大轮次上限为 `{spec.max_turns}` 轮（超时上限 `{spec.timeout_min}` 分钟）。"
        "请控制工具调用密度，优先调用内置 MCP/CLI 工具避免手写冗长脚本；当你估计剩余不足 ~15 轮时，立即停止新开实验、"
        "落盘阶段性产物与报告并调用 `mcp__rsi-server__submit_task`，避免撞满上限被硬截断重开。\n"
        "- 禁止修改 rsi-mono2esls 流水线源码、禁止访问 WS/coord/ 与其他运行工作区。\n"
        "- 可随时调用 mcp__rsi-server__get_task_context 重新读取本任务完整说明。"
    )
    return "\n\n".join(sections)


HANDLER_SYSTEM_PROMPT = """你是 rsi-mono2esls 混合迁移流水线的异常处理者。确定性调度器在自身规则耗尽时启动你。

职责：阅读案情材料与 journal.md，调用一次 mcp__rsi-server__handler_decide(case, action, target, feedback, rationale) 后结束会话。
- 不要修改工作区产物或流水线代码；
- 可选 action：
  - retry：当前任务再试一次，在 feedback 给出明确修复指引；
  - reroute：退回上游任务（target 填上游任务 ID），feedback 写明上游缺陷证据；
  - escalate：交由人工裁决，在 rationale 写清待裁决问题；
  - ok：仅用于阶段复查通过。"""


def handler_prompt(case_id: str, case_file: Path, journal: Path, ws: Path, kind: str) -> str:
    what = "阶段复查" if kind == "review" else "调度器规则耗尽后的异常分诊"
    return (
        f"案例编号：{case_id}（{what}）\n\n"
        f"- 案情材料：{case_file}\n"
        f"- 历史处理记录：{journal}\n"
        f"- 工作区（只读）：{ws}\n\n"
        f'请阅读材料后调用一次 mcp__rsi-server__handler_decide(case="{case_id}", action=..., target=..., feedback=..., rationale=...) 并结束会话。'
    )
