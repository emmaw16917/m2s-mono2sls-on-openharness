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
    "A2": "构建或复用功能测试套件（若仓库内 Mono2Sls-artifacts/tests/e2e-test-suite-<app> 存在可直接复制到 WS/tests/functional/ 复用并适配 custom_jwt；V8-OPT-4：必须抽离薄 `auth_adapter`（支持 `custom_jwt | cognito | api_key | session`）与 `envelope_adapter`（支持 `listLocation` / `objectLocation` 解壳），严禁在 `L-Core` 用例硬编码登录接口或裸 JSON 假定；`run_tests.py` 的 `--json-out` 与 `--coverage-out` 默认值必须指向系统临时目录或 `eval/tmp/`，且相对路径必须按 `cwd`（`os.path.abspath`）解析（严禁 `os.path.join(HERE, ...)` 导致下游传相对路径时误写入 `tests/functional/`！），严禁默认覆写 `WS/tests/functional/report.json` 或 `endpoint_coverage.json`；分层标记为 `L-Core / L-Sec / L-Strict`）、冻结业务请求类别与混合比（权重和=1.0，frozen=true；禁止用静态占位符 refreshToken 制造假 401 流量或让大多数 cart_inspect 命为空查 404；数据集规模需足以拉开 Scan vs Query 差异，避免仅极少量重复 ID）、定义业务结果单位（核对 `outcomes_per_request_mix` 与触发类别权重和量级一致）与 V2-OPT-2 / V6-OPT-1 / V8-OPT-1 / V10.2 单跳异步 Canary 契约（async_canary_specs，如实标注 `requires_external_network`；`full_async` 下至少须有 1 条不依赖外网抓取/Chromium/`.invalid` 占位域名的内部确定性异步副作用探针，C4 合规轮询公开只读 API：优先按提取 ID 点查 `{id}`；若必须轮询有界列表/Top-K，须填写 `bounded_view_capacity` 且同一共享视图合计 `canary_rps <= 0.5` 防探针互挤假超时；一次性/破坏性状态跃迁边须由点前脚本为每条探针生成独立预置夹具填入 `trigger_pool`，且 expect_json_equals / expect_json_contains_id / expect_numeric_delta 三者互斥）、准备种子数据与重置脚本（WS/seed_data/，V8-OPT-3：优先复用 `rsi_mono2esls.aws_ops.snapshot_reset` 的 `batch_delete_dynamodb_table` 25 条批删或 `reset_postgres_via_sql` `TRUNCATE ... CASCADE`，支持 `RSI_TABLE_MAP_JSON` / `RSI_DATABASE_URL` 环境变量契约；V10.3：私网 RDS 0 NAT 下须支持经 SSM/远端执行而非仅本机直连 `psql`，并完整导出测试依赖的租户密钥字段如 `ping_key`）及标准化点前渲染脚本 `WS/loadtest/prepare_point.py`（V6-OPT-4：必须支持 CLI `--base-url --label --target-rps --duration --pool-size --out-dir --skip-reset` 与 `render_for_point(...)`，`--out-dir` 默认写 `WS/loadtest/rendered`；V8-OPT-2 / V10.3：**严禁硬编码小上限**如 `MAX_CANARY_FIXTURES=128` / `MAX_DELETE_FIXTURES=240` / `min(28, ...)`，一次性池按 `ceil(target_rps * weight * duration_s * 1.2)` 动态计算且须**多线程并发预置**避免 WAN 串行超时；若列表接口会全量序列化当前项目/租户实体，一次性夹具池必须隔离到独立辅助项目/租户以防自我 DoS；读/搜工作集覆盖完整种子目录；`L-Sec` 匿名拒绝断言遇到同路径 `301`/`308` 尾斜杠跳转须二次校验规范路径仍拒绝匿名，且须将框架原生公开登录/注册/重置页（如 `/admin/login/`、`/accounts/login/`、`/login`）列入公开白名单），产出 WS/storage/workload_profile.json。",
    "A3": "按 S-b 规则选择单体主机规格（默认 m7g.large，严禁 t 族；原生 DynamoDB 单体设 db_engine='dynamodb', db_instance_class='on-demand'；关系型单体如 PostgreSQL 设 db_engine='rds-postgresql' 并配合 --postgres-mode rds，**对称起手 db.m6g.large** 与 m7g.large 匹配，仅在确实需要大内存时才升至 db.r6g.large；V10.1-STAGE-A：**严禁在可水平扩容的 M-asg (asgMax > 1) 中使用 sqlite-on-host / 本机盘数据库**，避免多机脑裂！），并在 `baseline_spec.json` 如实填写 `background_worker_mode`（V10.2：`full_async` 下若负载含异步类别严禁关闭后台任务；原生本地文件队列优先 `db_leader_lock` 复用托管 DB 单主选主，原生外部队列或单主消费成瓶颈时选 `external_queue`），优先调用 mcp__rsi-server__generate_baseline_cdk_tool 或 CLI `python -m rsi_mono2esls generate-baseline-cdk`（支持 `--postgres-mode rds|aurora --runtime-version 22|3.12|3.13 --use-venv --system-packages ... --pre-start-cmd ...`）一键生成 WS/baseline_infra/ 参数化 CDK v2 工程，调用 check_cdk_compliance(..., output_path='baseline_infra/cdk_compliance.json') 合规自检后真实部署、上传代码包并导入种子数据，运行 scripts/verify_baseline.py 验证 HTTP 与 CWAgent 内存指标连通后产出 WS/storage/baseline_spec.json。",
    "A4": "在真实部署的 M-asg 上先跑通 WS/tests/functional/ 验证健康（运行时务必显式传 `--json-out` 与 `--coverage-out` 指向 `baseline_infra/` 或 `%TEMP%`，严禁覆盖只读冻结的 `tests/functional/report.json` 或 `endpoint_coverage.json` 触发 `write_scope` 回滚！）；将 ASG 锁为 1 台（M-ref），按 V10.1-STAGE-A 流程执行：(1) 先调用 plan_concurrency_sweep_tool 预扫应用服务器并发度参数（workers/threads/连接池，严禁照抄默认 uwsgi 2x2；若 ALB 直连 uwsgi 出现 ELB 502，立即切换官方 nginx->uwsgi --socket keepalive 拓扑）并持久化进 Launch Template；(2) 用 next_rmax_probe_tool 配合 `python -m rsi_mono2esls bench-sweep --reset-cmd ... --asg-name ... --cw-namespace RSI/Baseline --canary-specs storage/workload_profile.json` 做指数扩张 + 二分搜索（每档先 warmup 再采样，同时收集 CPU/内存/DB CPU），收敛真实 SLO-valid R_max（V6-OPT-1：一次性/破坏性异步边须在 `trigger_pool` 预置独立夹具逐次消费）；(3) 调用 compute_monolith_fixed_cost_tool 与 fit_calibration_tool(..., calibration_mode='slo_relative', concurrency_config_json=..., current_db_class=..., use_canonical_prices=True) 生成 WS/storage/calibration_report.json（**严禁手写 ALB/RDS 单价**，须统一使用 `config/prices_us_east_1.json`；V8-OPT-5：所有 `is_async=true` 类别须有非空 `max_allowed_async_s`；若 `early_wall_detected=true` 严禁冻结，须回炉调优并发/连接池并重标；V10.1-STAGE-A：对称主基线 `db.m6g.large` **不要**按 `k*R_max` 循环降档——仅当 `db_rightsize_recommendation.action=='upgrade_and_recalibrate'` 即 1xR_max 就打满 DB 时才升至 `db.r6g.large` 重标，低利用率仅记录为敏感性备注）；随后恢复 M-asg 用 `python -m rsi_mono2esls bench-sweep ...` **完整测完并归档 `L0, L1, L2, L3, L4, L5, L6_15x, BURST` 全 8 个代表点**至 WS/eval/masg_baseline/<point>/point.json（`full_async` 下 `L1..L6_15x` 与 `BURST` 均须保留 `--canary-specs`；评测协议已由外部 CLI 通过 `RSI_EVAL_PROFILE` 锁定并由 `bench-sweep` 默认强制执行，严禁传 `--no-adaptive` 绕过；`BURST` 刻意从 1 台冷扩测滞后，`L6_15x/L6_20x` 自动等待 `>=2` 台健康实例且若 `db_bound` 摸不到 70% CPU 则如实记录 `instances_in_service`）；归档后立即销毁 baseline_infra 栈（npx cdk destroy --force）释放单体常驻 EC2/ALB/RDS 控费！",
    "B1": "执行 4 步定性收敛划出候选服务单位（标注 online-api / async-worker / scheduled-job / internal-service 技术角色，并显式填写 `periodic_jobs` 与 `polling_loops` 列表以捕捉应用内 cron / 高频 DB 轮询任务供 SEED-INTER-07 改造）、调用与事务依赖图及内嵌库/横切承载清单；必须用 query_seeds('服务边界') 检索并引用 Seed ID，产出 WS/storage/b1_units.json。",
    "B2": "优先调用批量工具 run_hard_gate_units_batch 一次性提交全部候选单位与档位执行硬约束过滤（减少单次往返），再调用 query_seeds 检索适用先验（含 `SEED-COMP-21` 等部署凝聚与隔离边界先验）输出定性推荐档位与 Top-k 排序，100% 显式引用 Seed ID。Schema 说明：若多个 `ecs_fargate` / `ecs_express` 单位在评估后决定共享同一容器部署单元，可填入相同的 `service_group` 字符串（成本引擎将按去重后的 `service_group` 计数常驻任务地板，C1 亦按组聚合）；需独立扩缩或隔离则留空或填不同组名。产出 WS/storage/b2_recommendations.json。",
    "B3": "决策工作负载级唯一对外入口、VPC/NAT 网络边界与 H7 认证承载，优先调用批量工具 run_hard_gate_entries_batch 一次性自查所有候选入口方案并 100% 引用 Seed ID，产出 WS/storage/b3_entry.json。",
    "B4": "执行工作负载级汇总、5 类全局一致性冲突消解与一阶 F_n/v_n 优势区间预判（若选了 Fargate，引擎按去重后的 `service_group` 计固定费地板），调用 validate_migration_plan 自查确保 0 硬冲突与 100% Seed ID 溯源，产出 1 份完整主方案 WS/storage/migration_plan.json（`v0` 严格守 `Q1.6/Q1.7` 作 Track A 公平锚点；含带显式 priority/depends_on_variant/expected_f_n_delta_hourly_usd 的 d_arch_candidates），并**必须**同步产出因子化 5 轴组件选项表 WS/storage/design_space.json（`entry`/`compute`/`network`/`data_layer`/`async` 5 个轴每个轴至少含 1 个 `is_baseline_v0=true` 基准项及替代项，每项必填 `option_id`/`axis`/`summary`/`seed_ids`/`applicable_regime`/`expected_f_n_delta_hourly_usd`/`requires`/`conflicts_with`/`overrides`），供 D 阶段结合实测遥测重选并过 B1–B4 硬门组合（V13.1 `check_b4_migration_plan` 会硬校验 `design_space.json`）。",
    "C1_SHARED": "仅实现 WS/output/repo/shared/ 跨切基础设施、tools/ 打包脚手架（优先直接调用 mcp__rsi-server__generate_bundler_scaffold_tool 生成标准化无 BOM/自动排除内置模块/校验 Linux 大小写路径的 Node.js 或 Python 打包校验器，避免手写踩坑）与 tests/conftest.py 公共测试夹具，为后续各服务单位并行实现建立稳定契约。V5-OPT-4 硬规范：(1) 若入口采用 REST API v1 Lambda TOKEN Authorizer 且缓存 TTL>0，Allow IAM Policy 的 Resource 必须放宽至阶段通配 `arn:aws:execute-api:<region>:<acct>:<apiId>/<stage>/*`（严禁绑死单次 methodArn，否则缓存会导致同 JWT 跨路由 403；Deny 保持路由级，路由 RBAC 由单元内鉴权守门）；(2) 公共异步事件幂等工具的幂等键必须强制包含 `event_type`/`detail-type` 命名空间（如 `<consumer>:<event_type>:<business_key>`，严禁裸用 `<entity_id>:<phase>`）。",
    "C1_UNIT": "基于已完成的 output/repo/shared/ 公共契约，仅在自己负责的 output/repo/services/<unit>/ 与对应单测文件内实现该微服务单元代码与单元测试；V11 Copy-and-Adapt 优先：若该单元属于主 Web `service_group`/留守容器且可复用原框架（如 Django/Express/FastAPI/Rails），默认直接拷贝原单体源码 + 薄适配补丁保留原框架的路由/ORM/事务/Auth/CSRF/Session/Admin，严禁无理由 framework-free 手写重写（仅独立 Lambda/轻量异步 worker 切片做最小抽离）；必须将所有框架/SDK/DB 客户端及 `require()`/`import` 提升至模块顶层（严禁在请求 handler 内惰性加载导致冷请求 Duration 暴涨），每个 HTTP Lambda 响应头必须回传 `X-RSI-Cold-Start: 1|0`（V2-OPT-1，模块级布尔标志，首次调用为 '1' 后翻为 '0'），且所有多事件汇聚异步消费者的幂等键必须包含 `event_type`/`detail-type` 命名空间（V5-OPT-4，禁止裸用 `<entity_id>:<phase>`）。V11 测试纪律：单测仅覆盖新增/改动适配层与定向修复，通过即 `submit_task`，严禁在 `C1` 内编写或运行多轮全量变异测试循环（全量等价验证交给 `C3`）。V9-OPT-5：调用 `tools/bundle.py` / `bundle.cjs` 自检时严禁把 `--report` 指向 `output/repo/tools/`（默认已写入系统临时目录），否则触发 `write_scope` 回滚。",
    "C1": "按选定方案（若 VARIANT 为非 v0 变体，读取 WS/storage/variants/<VARIANT>_spec.json 并在 output/repo 增量实施架构变体）在 WS/output/repo/ 完成 Monorepo 重构（services/, shared/, infra/, tests/）；V13.2 `SEED-INTER-07`：严禁把原生进程内 cron / 高频 DB 轮询守护进程原样留进在线服务抢锁，须改造成 EventBridge Scheduler 或事件驱动 SQS；V11 Copy-and-Adapt 绞杀者复用优先：合并进主 Web `service_group` 的在线单元默认拷贝原单体源码并叠加薄适配补丁（保留原框架路由、ORM/事务、Auth、CSRF、Session、模板与管理后台），严禁无理由 framework-free 手写重写（仅真正拆出的独立 Lambda/异步切片最小抽离）。按需最小打包（V12.1：Python Lambda 资产目录禁盲用 `pip install --no-deps`，构建后须运行 `python tools/bundle.py --check --smoke-import` 或 `check_pip_dep_closure` 核验传递依赖闭合）、基础工程最佳实践（所有框架/Express/SDK/DB 客户端与 `require()`/`import` 必须在模块顶层初始化，严禁在 handler 内惰性加载；keep-alive、幂等、保持 H3 完全相同的 /api/... 路径与 H7 JWT 认证语义）、V2-OPT-1 冷启动响应头（每个 HTTP Lambda 响应统一附带 `X-RSI-Cold-Start: 1|0` 响应头，模块级布尔标志零成本打点）、Q3.6 追踪透传与 V5-OPT-4 离线回归校验（若采用 REST API v1 TOKEN Authorizer，单测必须验证同一 JWT 连续访问两个不同 `methodArn` 均允许放行且 `Allow` Resource 为 `<apiId>/<stage>/*`；所有多事件消费者单测必须验证同一实体触发不同 `event_type` 的同名阶段事件均不被误判重复）。V11 测试纪律：单测只验新增/改动适配层与定向回归，绿灯即 `submit_task`，严禁编写或运行多轮全量变异测试循环（端到端全量验证由 `C3` 承担）。C1 严格使用统一初始默认档位（Arm64 / 512MB / 无预置并发）。",
    "C2": "在 WS/output/repo/infra/ 编写 AWS CDK TypeScript 独立全栈应用（栈名 rsi-<app>-<VARIANT>，打标签 rsi:run=<WS目录名>，创建独立前缀 DynamoDB 表并写入种子数据；V5-OPT-1：所有 S3 桶必须显式声明 `removalPolicy: RemovalPolicy.DESTROY, autoDeleteObjects: true` 防止删栈卡死；V12：从零建新栈 `v0` 优先调用 `mcp__rsi-server__generate_migration_cdk_tool` 或 CLI `python -m rsi_mono2esls generate-migration-cdk` 生成合规骨架，严禁手撸上百资源样板代码），严禁触碰其他变体的 `storage/variants/<OTHER>/` 目录；运行 npx cdk synth 后调用 check_cdk_compliance(cdk_out_path=..., output_path='storage/variants/<VARIANT>/cdk_compliance.json') 并同步一份至 storage/cdk_compliance.json，随后执行 npx cdk deploy --require-approval never 真实部署到 us-east-1（V12 禁绕路：若栈进入 `ROLLBACK_COMPLETE` / `CREATE_FAILED`，严禁手写 `execute_changeset.py` 等原始 CloudFormation changeset 绕路脚本，必须先读 CloudWatch/CFN 事件定位根因并做本地容器启动预检，再单次删栈后干净执行 `npx cdk deploy --no-rollback --require-approval never`；所有 build/deploy 日志一律写入 `storage/variants/<VARIANT>/`，严禁写入 `storage/` 根目录），并调用 verify_live_env_readback_tool 核验线上 Lambda 环境变量无静默丢失，把端点 URL、函数名清单、表名写入 WS/output/repo/infra/stack_outputs_<VARIANT>.json。",
    "C3": "针对当前 VARIANT 的真实 AWS 部署端点（读取 stack_outputs_<VARIANT>.json）运行 WS/tests/functional/ 全量功能契约测试（运行时务必传 `--json-out` 与 `--coverage-out` 指向 `storage/variants/<VARIANT>/` 或 `%TEMP%`，严禁写回 `tests/functional/` 触发 `write_scope` 回滚！），并直接调用内置工具 mcp__rsi-server__run_c3_probes_tool 完成 API Gateway 路由对齐、H7 鉴权隔离与零错误/零 DLQ 核验，如实写入 WS/storage/c3_functional_gate.json（并备份至 storage/variants/<VARIANT>/c3_functional_gate.json）。",
    "E_INIT": "对当前 VARIANT 的真实 AWS 部署栈使用 run_in_region_load_point(scenarios_path=..., canary_specs_path='storage/workload_profile.json') 或 `python -m rsi_mono2esls bench-sweep --canary-specs storage/workload_profile.json` 运行关键代表负载点（L1, L4, L6_15x, BURST），跨变体保持对称 `window_hygiene`（统一压测前重置与预热策略，并在报告 `window_hygiene` 字段声明；V5-OPT-1：严禁遗留栈外 VPC Reset Lambda，若确需临时辅助函数必须打标 `rsi:run=<WS目录名>` 并在退出前删除），调用 collect_lambda_reports_tool(start_utc=..., end_utc=...) 精确按窗口采集真实 CloudWatch REPORT 计费用量（含 p50/p99_init_ms），调用 evaluate_categories_against_slo_tool 与 compute_point_cost_tool（将 q2_canary_requests_total 记入 canary_http_requests 走 Q2 排除栏）计算目标单位业务结果成本与瓶颈类别三维 p99（overall/warm/cold + dominant_tail_cause）及真实异步闭合时延，写入 WS/eval/variants/<VARIANT>-init.json（V5-OPT-5：`diagnostic_point` 必须严格填写 `points` 中存在的标准键名如 `'L4'`，严禁加括号说明或自由文本）。",
    "D_LOCAL": "基于最新 WS/eval/variants/<VARIANT>-best.json 的账单大头（若使用 Aurora Sv2 Standard，须纳入存储 I/O $0.20/1M 或切换 I/O-Optimized $0.156/ACU-h 口径；若瓶颈源于未改造的定时轮询/DB 锁抢占，优先按 SEED-INTER-07 改为 EventBridge Scheduler / 事件驱动 SQS）、`fixed_hourly_cost_usd`（F_n）、三维 p99 归因（dominant_tail_cause: cold_start | warm_execution | mixed）及 query_seeds(prefix='SEED-TUNE') 检索到的调优先验与适用边界，在当前变体代码目录（v0 为 WS/output/repo/，并行隔离变体为 WS/output/repo-<VARIANT>/）执行【单轮仅 1 个聚焦假设】的改动，完成 1 次部署 + verify_live_env_readback_tool 环境变量回读校验 + 1 次 C3 回归 + 1 次瓶颈点压测（run_in_region_load_point(scenarios_path=..., canary_specs_path='storage/workload_profile.json') + collect_lambda_reports_tool(start_utc=..., end_utc=...)），所有变体必须执行与 v0 对称的 `window_hygiene` 并在报告 `window_hygiene` 字段声明、且严禁改动其他变体的 `storage/variants/<OTHER>/`；将结果写入 WS/eval/variants/<VARIANT>-round-<当前轮次>.json（V5-OPT-5：`diagnostic_point` 必须严格填写 `points` 中存在的标准键名如 `'L4'`，严禁写自由文本）。调度器将按 `config/defaults.yaml` 中 `stage_d_controls` 的当前保留/回滚策略确定性裁决。",
    "E_FULL": "读取 WS/eval/winner_selection.json 确认最终胜出 VARIANT（若该栈已不在线则切回胜出分支重新 npx cdk deploy），优先用 `python -m rsi_mono2esls bench-sweep --canary-specs storage/workload_profile.json` 批跑 L0..L5 / L6_15x / BURST 全负载点（同步记录 overall/warm/cold 三维 p99 与低频异步 Canary 真实 async_completion_p50/p95/p99_s & 完成率），结合 collect_lambda_reports_tool(start_utc=..., end_utc=...)、compute_point_cost_tool（Canary 请求入 Q2 canary_http_requests 单列排除）、attribute_flow_costs_tool 与 solve_inflection_tool 计算成本与拐点 R*/u*/N*，写入 WS/eval/e_full_metrics_and_cost.json。V12.1（E5-F9）契约硬断言：根级 `all_slo_passed` 必须严格等于 `all(verdict.all_slo_passed_by_point.values())`，根级 `bottleneck_p99_ms` 必须与 `verdict.headline_bottleneck_p99_ms` 一致（若最高 p99 类与最差 SLO 比类不同，另记 `headline_max_category_p99_ms`）。",
    "E5": "汇总全量评估结果、O7 三层验收（L1/L2/L3，其中 L3 严格基于 tuned vs tuned）、2x2 四象限消融对照表、V2-OPT-1 冷热三维 p99（overall/warm/cold，主验收严格守混合 overall p99）以及 V2-OPT-2 逐负载点异步 Canary 闭合时延，生成 WS/eval/evaluation_report.md 并用 record_o6_case_note 写回最终实测台账。",
}


def _feedback_block(feedback: list[dict[str, Any]]) -> str:
    if not feedback:
        return ""
    parts = ["## 回炉 / 上游反馈信息（请严格据此修正）"]
    for index, item in enumerate(feedback, 1):
        parts.append(f"### {index}. 来自 {item.get('source', 'dispatcher')}\n{item.get('text', '').strip()}")
    return "\n\n".join(parts)


def _c1_upstream_summary_block(ws: Path, variant: str) -> str:
    """V3-OPT-1: Inline compact summaries of upstream C1_<variant>_shared and C1_<variant>_u_* reports."""
    reports_dir = ws / "storage" / "stage_reports"
    if not reports_dir.is_dir():
        return ""
    candidates: list[Path] = []
    shared_p = reports_dir / f"C1_{variant}_shared.json"
    if shared_p.is_file():
        candidates.append(shared_p)
    candidates.extend(sorted(reports_dir.glob(f"C1_{variant}_u_*.json")))
    if not candidates:
        return ""

    keep_keys = (
        "task_id",
        "stage",
        "unit_id",
        "status",
        "summary",
        "delivered_files",
        "files",
        "artifacts",
        "handoff",
        "contracts",
        "exports",
        "known_issues",
        "open_issues",
        "todo",
        "notes",
        "tests",
    )
    blocks = ["## 上游并行子任务阶段报告摘要（V3-OPT-1 自动内联，可直接进入集成与打包校验，无需重翻全部上游源码）"]
    for p in candidates:
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            blocks.append(f"### {p.stem}\n（读取失败: {exc}）")
            continue
        if isinstance(raw, dict):
            compact = {k: raw[k] for k in keep_keys if k in raw and raw[k] not in (None, "", [], {})}
            if not compact:
                compact = raw
            text = json.dumps(compact, ensure_ascii=False, indent=2)
        else:
            text = json.dumps(raw, ensure_ascii=False)
        if len(text) > 1400:
            text = text[:1400] + "\n... (truncated; full file at WS/storage/stage_reports/" + p.name + ")"
        blocks.append(f"### {p.stem}\n```json\n{text}\n```")
    return "\n\n".join(blocks)


WINDOWS_ENV_CHEATSHEET = (
    "## 运行环境速查与防超时纪律（V3-OPT-3）\n"
    "- 当前宿主为 **Windows PowerShell 5.1**：严禁使用 POSIX 专属命令（`head` / `tail` / `grep` / `ls -la` / `rm -rf`）、"
    "严禁 `&&` 链式拼接与 `<<EOF` heredoc；请用 PowerShell 语法（`;`、`Get-Content -TotalCount`、`Select-String`）或 `write_file` + `python`。\n"
    "- 本机**未安装 `aws` CLI**：所有 AWS 操作一律通过 `python + boto3` 或内置 `mcp__rsi-server__*` 工具完成，切勿尝试调用 `aws ...`。\n"
    "- **严禁无排除递归扫盘与跨区搜索（V3-OPT-3 / V5-OPT-3）**：所有 `grep` / `glob` / `Get-ChildItem -Recurse` 必须严格限定在当前 `WS` 或 `MONOLITH` 具体子目录内，**严禁对 `rsi-mono2esls/` 外层根目录、`runs/`、`node_modules/`、`.git/` 或 `cdk.out/` 执行 `grep` 或递归遍历**（注意 PowerShell `Get-ChildItem -Recurse | Where-Object` 不会剪枝目录，依然会全盘遍历 `runs/` 触发 35 分钟静默卡死）。\n"
    "- **UTF-8 无 BOM 落盘**：所有 `.json` / `.js` / `.cjs` / `.ts` / `.py` 文件一律使用无 BOM UTF-8 写出（`write_file` 或 Python `encoding='utf-8'`），"
    "切勿使用 PowerShell `Out-File -Encoding utf8`（在 PS 5.1 中会默认写入 BOM 导致 `JSON.parse` 崩溃）。\n"
    "- **防子进程静默挂死（V4-OPT-1）**：所有自写的 Node.js 校验/单测/CLI 脚本结束时**必须**在 `main().then(() => process.exit(0)).catch(...)` 中显式调用 `process.exit(code)`，"
    "且任何本地测试 HTTP Server 必须在 `finally` 中 `server.close()`（严禁依赖事件循环自然退出，否则 HTTP keep-alive 套接字会让 PowerShell 管道卡死至看门狗强杀！）。\n"
    "- **严禁按进程名批量强杀 `python` / `oh`**：父级流水线协调器本身运行在 `python.exe` 上，严禁执行 `Get-Process python | Stop-Process`、`Stop-Process -Name python`、`taskkill /IM python.exe` 等按名称群杀命令；"
    "如需终止自己启动的后台子脚本，必须记录精确 PID 并仅用 `Stop-Process -Id <PID> -Force` 或 `taskkill /PID <PID> /F`。"
)


WINDOWS_GIT_BASH_CHEATSHEET = (
    "## 运行环境速查与防超时纪律（V3-OPT-3 / V11 Git Bash 已启用）\n"
    "- 当前宿主为 Windows（原生含 **Windows PowerShell 5.1**，worker PATH 已自动注入 **Git Bash POSIX 工具链**，`CHERE_INVOKING=1` & `MSYS_NO_PATHCONV=1`）：支持标准 POSIX 工具与语法，若回退到 Windows PowerShell 5.1 请避免 `Out-File -Encoding utf8` 写入 BOM。\n"
    "- 本机**未安装 `aws` CLI**：所有 AWS 操作一律通过 `python + boto3` 或内置 `mcp__rsi-server__*` / `python -m rsi_mono2esls ...` 工具完成，切勿尝试调用 `aws ...`。\n"
    "- **严禁无排除递归扫盘与跨区搜索（V3-OPT-3 / V5-OPT-3）**：所有 `grep` / `glob` / `find` / `Get-ChildItem -Recurse` 必须严格限定在当前 `WS` 或 `MONOLITH` 具体子目录内，**严禁对 `rsi-mono2esls/` 外层根目录、`runs/`、`node_modules/`、`.git/` 或 `cdk.out/` 递归遍历**。\n"
    "- **UTF-8 无 BOM 落盘**：所有 `.json` / `.js` / `.cjs` / `.ts` / `.py` 文件一律使用无 BOM UTF-8 写出（`write_file` 或 Python `encoding='utf-8'`）。\n"
    "- **防子进程静默挂死（V4-OPT-1）**：所有自写的 Node.js 校验/单测/CLI 脚本结束时**必须**在 `main().then(() => process.exit(0)).catch(...)` 中显式调用 `process.exit(code)`，且本地测试 HTTP Server 必须在 `finally` 中 `server.close()`。\n"
    "- **严禁按进程名批量强杀 `python` / `oh`**：父级流水线协调器运行在 `python.exe` 上，严禁执行 `taskkill /IM python.exe` / `pkill python` 等群杀命令；如需终止后台子进程仅允许按精确 PID 终止。"
)


def _active_env_cheatsheet() -> str:
    try:
        from rsi_mono2esls.coord.workers import detect_windows_git_bash

        if detect_windows_git_bash() is not None:
            return WINDOWS_GIT_BASH_CHEATSHEET
    except Exception:
        pass
    return WINDOWS_ENV_CHEATSHEET


def worker_prompt(
    spec: TaskSpec,
    ws: Path,
    monolith: Path,
    attempt: int,
    feedback: list[dict[str, Any]],
    extra: str = "",
    fast_eval: bool = False,
    eval_profile: str = "adaptive",
    no_official_tests: bool = False,
) -> str:
    stage_key = spec.stage or spec.id
    summary = STAGE_SUMMARIES.get(stage_key, f"完成阶段任务 {spec.id}（按你的系统角色说明执行）。")
    if no_official_tests and stage_key == "A2":
        summary = (
            "【独立自生成功能测试模式（--no-official-tests / Track B 已启用）】：外部参考测试套件目录已被物理屏蔽，严禁访问或依赖任何外部预设测试套件！\n"
            "1. 直接基于 `MONOLITH` 源码与 `WS/storage/monolith_profile.json`，独立在 `WS/tests/functional/` 编写 100% 端点覆盖的黑盒 E2E 契约测试套件（须覆盖全部公开/鉴权路由、H7 JWT 401/403 vs 200 隔离、400/404/409 错误语义、数据 CRUD 与状态流转、以及 C4 合规的异步效果公开只读 API 轮询断言；按 `L-Core` 核心业务 / `L-Sec` 认证与水平越权 / `L-Strict` 源码细粒度契约三档输出，抽离薄 `auth` / `envelope` 适配层并支持 `BASE_URL` 环境变量与零外部测试框架重依赖一键执行；**`run_tests.py` 的 `--json-out` 与 `--coverage-out` 默认值必须指向 `tempfile.gettempdir()` 或 `eval/tmp/`，且相对路径必须按 `cwd`（`os.path.abspath`）解析（严禁 `os.path.join(HERE, ...)`），严禁默认覆盖 `WS/tests/functional/report.json` 或 `endpoint_coverage.json` 导致下游 `A4`/`C3` 触发 `write_scope` 越界回滚！**）。\n"
            "2. 在 `WS/storage/workload_profile.json` 中将 `mix_source` 设为 `synthesized_core_flow`，冻结全量业务请求类别与权重（权重和=1.0，`frozen=true`；禁止静态占位符 `refreshToken` 假 401 与大比例 `404` 空查流量；种子目录规模需有代表性并覆盖多关键词/长尾分布，避免仅极少量重复 ID 偏袒缓存），定义业务结果单位与 `async_canary_specs`（V2-OPT-2 / V6-OPT-1 / V10.2 单跳异步 Canary 探针契约，如实标注 `requires_external_network`；`full_async` 下至少须有 1 条不依赖外网/Chromium/.invalid 域名的确定性内部异步副作用探针，轮询公开只读 API：自建实体的边用 `extract_id_path` + `poll_path_template` 含 `{id}`；一次性/破坏性状态跃迁边如 complete/fail/start/PUT/DELETE 严禁复用单个静态 ID 反复重放，须在点前准备脚本中为每条探针预置独立夹具列表填入 `trigger_pool` 逐次消费；且 `expect_json_equals` / `expect_json_contains_id` / `expect_numeric_delta` 三者互斥，`expect_json_contains_id=true` 时 `extract_id_path` 不可为空）。\n"
            "3. 准备可复现种子数据与重置脚本（`WS/seed_data/`，V8-OPT-3 / V10.3：优先复用 `rsi_mono2esls.aws_ops.snapshot_reset` 内置的 DynamoDB 25 条批删或 PostgreSQL `TRUNCATE ... CASCADE`，支持 `RSI_TABLE_MAP_JSON` / `RSI_DATABASE_URL`；私网 RDS 0 NAT 下须支持经 SSM/远端执行，并导出测试依赖的租户密钥字段如 `ping_key`）及**标准化点前渲染脚本 `WS/loadtest/prepare_point.py`**（V6-OPT-4 / V8-OPT-2 / V10.3：必须实现 CLI `--base-url --label --target-rps --duration --pool-size --out-dir --skip-reset` 与可导入 `render_for_point(...)`，`--out-dir` 默认指向 `WS/loadtest/rendered`；严禁硬编码小上限如 128/240/28，须按 `ceil(target_rps * weight * duration_s * 1.2)` 动态扩池并**多线程并发预置**避免 WAN 串行超时；若列表接口会全量序列化当前项目/租户实体，一次性夹具池须隔离到独立辅助项目/租户防自我 DoS；读/搜工作集覆盖完整种子目录；`L-Sec` 匿名拒绝断言遇到同路径 `301`/`308` 尾斜杠规范化跳转须二次校验规范路径仍拒绝匿名，且须将框架原生公开登录/注册/重置页（如 `/admin/login/`、`/accounts/login/`、`/login`）列入公开白名单；每点刷新 JWT、`scenarios_<label>.json` 与含独立 `trigger_pool` 的 `canary_specs_<label>.json`）。该自生成测试套件将在 A4 针对真实部署的单体基线 `M-asg` 作为黄金 Oracle 跑通 100% PASS 后彻底冻结，作为 C3 与所有变体的唯一功能等价门禁。"
        )
    elif no_official_tests and stage_key == "A4":
        summary += (
            "\n\n【Track B Monolith-as-Oracle 黄金核验】：本次运行采用 A2 独立生成的 `WS/tests/functional/`，在开始标定压测前务必在真实 `M-asg` 上 100% 跑通所有用例以核验测试套件本身的正确性（确认零误报/零漏测），再锁 ASG=1 标定。"
        )
    if stage_key == "A1":
        summary += (
            "\n\n【V11 极速预扫】：请第一步直接调用 `mcp__rsi-server__scan_monolith_ast_tool`（或 `python -m rsi_mono2esls stage-a1-scan --monolith ...`）"
            "在 2 秒内自动提取路由表、依赖清单、数据库引擎/表名与后台任务线索，再针对性复核关键源码产出 `monolith_profile.json`，避免几十次零碎目录枚举！"
        )
    elif stage_key == "A3":
        summary += (
            "\n\n【V11 一键验证】：部署后可直接调用 `mcp__rsi-server__verify_a3_baseline_all_tool`（或 `python -m rsi_mono2esls verify-a3-all --ws ...`）"
            "一次性完成 CDK 静态合规、ALB HTTP 连通性、TargetGroup Healthy、CloudWatch EC2/内存指标与功能冒烟核验（测试报告自动写临时目录不越界）！"
        )
    elif stage_key == "A4":
        summary += (
            "\n\n【V11 确定性一键标定与扫频】：优先直接运行 `python -m rsi_mono2esls stage-a4-auto --ws ... --reset-cmd ...`（或 `mcp__rsi-server__run_stage_a4_auto_tool`），"
            "由内置确定性引擎自动串联：黄金功能核验 → 并发短窗预扫 → R_max 快探与确认 → 8 点自适应扫频（L6 自动预置 >=2 台并二次净库 reset，BURST 自动从 1 台冷扩并以 L2 起跳 + 真实 ASG 探针）→ 校准拟合与全点 SLO 同步重评 → 栈销毁！"
        )
    if stage_key in ("A4", "E_INIT", "D_LOCAL", "E_FULL"):
        if eval_profile in ("adaptive", "paper"):
            summary += (
                f"\n\n【已锁定评测协议（--eval-profile {eval_profile} / RSI_EVAL_PROFILE={eval_profile}）】：`bench-sweep` 会自动强制执行自适应 p99 收敛停机、`skip_warmup_slices>=1` 与 `L6_15x/L6_20x >=2` 台健康实例等待（严禁传 `--no-adaptive` 绕过；确定性门禁 `check_a4_calibration` 会校验归档协议元数据）。"
            )
        elif fast_eval:
            summary += (
                "\n\n【快速真实 AWS 验证模式（--eval-profile fast / --fast-eval）】：所有基础设施、部署、功能契约测试与 CloudWatch/REPORT 采集必须 100% 在真实 AWS us-east-1 执行，"
                "每个稳态压测负载点的持续时间缩短为 `duration_s=45~60` 秒（突发波形峰值段 60 秒 + 回落段 45 秒）。"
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
    variant_line = (
        f"\n- VARIANT = {spec.variant}（请在对应架构分支/产物前缀下操作；若并行变体隔离目录生效，请将代码与 CDK 写入 `WS/output/repo-{spec.variant}/` 严禁修改其他变体目录）"
        if spec.variant
        else ""
    )
    official_tests_line = (
        "\n- OFFICIAL_TESTS_DIR = （已屏蔽，--no-official-tests 生效：禁止读取任何外部测试套件，须独立从单体源码构建 WS/tests/functional/）"
        if no_official_tests
        else f"\n- OFFICIAL_TESTS_DIR = {monolith.parents[1] / 'tests'}"
    )
    scope = "、".join(spec.scope) or "（无）"

    sections = [
        f"TASK_ID: {spec.id}" + (f" (STAGE={spec.stage}, VARIANT={spec.variant})" if spec.variant else ""),
        f"这是 rsi-mono2esls 混合架构迁移流水线的任务，第 {attempt} 次尝试。",
        f"## 绝对路径\n- MONOLITH = {monolith}\n- WS = {ws}{official_tests_line}{variant_line}",
        "## 任务目标\n" + summary + (f"\n\n{extra.strip()}" if extra.strip() else ""),
    ]
    if stage_key == "C1":
        c1_up = _c1_upstream_summary_block(ws, spec.variant or "v0")
        if c1_up:
            sections.append(c1_up)
    if stage_key in STAGE_SCHEMAS:
        out_label, model_cls = STAGE_SCHEMAS[stage_key]
        schema_str = json.dumps(model_cls.model_json_schema(), ensure_ascii=False, indent=2)
        sections.append(f"## 产物 `{out_label}` 严格 JSON Schema（所有必填字段与枚举值以此为准）\n```json\n{schema_str}\n```")
    block = _feedback_block(feedback)
    if block:
        sections.append(block)
    sections.append(_active_env_cheatsheet())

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
