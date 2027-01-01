# Echo · 三应用 Stage A 阶段记录

2027-01-01 至 01-02（UTC+8），基于 [8b4fde84](https://github.com/emmaw16917/m2s-mono2sls-on-openharness/tree/8b4fde84b69d5b6cb2b55e9244c24da61d8213a7/rsi-mono2esls)。三个应用并行完成 A1、A2，Bookstore 单独续跑 A3。**三套均未完成 A4 校准，暂不用于论文性能排名。**

| 应用 | 已通过 | A1 业务接口 | A2 负载类别 | 业务流程 | 异步检查规格 | 运行记录 |
|---|---|---:|---:|---:|---:|---|
| [Bookstore](bookstore-20270101-225337-a/) | A1–A3 | 15 | 14 | 4 | 1 | [报告](bookstore-20270101-225337-a/coord/report.md) · [Trace](bookstore-20270101-225337-a/coord/run/) |
| [Airline-booking](airline-booking-20270101-225337-a/) | A1、A2 | 18 | 14 | 5 | 2 | [报告](airline-booking-20270101-225337-a/coord/report.md) · [Trace](airline-booking-20270101-225337-a/coord/run/) |
| [Shopping-cart](shopping-cart-20270101-225337-a/) | A1、A2 | 10 | 10 | 8 | 1 | [报告](shopping-cart-20270101-225337-a/coord/report.md) · [Trace](shopping-cart-20270101-225337-a/coord/run/) |

三套均使用 GPT-6.2 Sol xhigh、`benchmark`、`adaptive`、`full_async`、`--no-official-tests`。本轮只向工作进程提供各自单体源码。每个阶段保留了原始验收规则，均首次提交通过。报告中的 `stopped` 表示按指定阶段停止。运行中有工具调用报错，错误标记保留在事件流中。

## Bookstore 实测范围

[验收记录](bookstore-20270101-225337-a/baseline_infra/a3_verify_all.json) · [场景结果](bookstore-20270101-225337-a/baseline_infra/smoke_functional.json) · [覆盖明细](bookstore-20270101-225337-a/baseline_infra/smoke_coverage.json)

原单体没有公开健康检查路由。A3 生成的部署入口加载原始服务后增加 `/health`，业务路由未改。模型负责生成配置和处理回执，隔离环境外的受信任调度端执行 CDK 部署、上传、导入与实测。真实 AWS 单体基线读回核实 384 本书，9 个 A2 冒烟场景均通过，覆盖 A1 登记的 15 个业务接口。另验证健康接口和 CPU、内存指标可采集。此次包含本机部署适配，尚未验证原命令在其他电脑上全自动跑通。

这里的 `tests/functional` 由 Stage A 基于单体源码生成，仅用于本轮回归与冒烟。论文功能等价性仍使用 Mono2SLS 的独立 E2E 套件。接口覆盖率以各自 A1 清单为分母。工作负载中 `frozen` 表示请求配比固定，正式套件仍待 A4 及组内复核。

## 建议优先复核

- Bookstore 两次本地渲染均为 3,699 行，冷探测不同输入数分别为 12 和 11。建议核对跨基线采样的一致性，记录每档实际不同输入数。
- Airline-booking 的一次性订座数据应按窗口分配。建议检查 BURST 多窗口是否会复用同一条数据。
- 三套都应在 A4 比对各档实际请求配比、业务成功数、异步检查完成数，再确定跨基线使用的统一口径。上述风险尚未在 A4 验证。

## 目录与脱敏范围

- `storage/` 保存单体画像、负载配置和阶段报告，`seed_data/`、`loadtest/`、`tests/functional/` 分别保存数据准备、负载生成与回归用例。Bookstore 另有 `baseline_infra/`。
- `coord/events.jsonl` 记录阶段事件，`coord/usage.json` 汇总阶段用时与 API 用量。输入含缓存命中，输出含推理 token。只统计各应用阶段，不含连通性预检。用时包括等待和验证。
- `coord/run/<阶段>-a1/` 含脱敏后的调度日志、MCP 日志和 `stream.jsonl`。7 个阶段共 974 条事件，保留顺序、工具类型、错误标记、可识别的操作类别和每次模型调用的统计。操作类别按命令关键词归纳，时间与用量按调用顺序关联到本地账本。模型文本、命令正文、原始工具输出、会话标识、账号、网络地址和密钥未发布。
- 发布副本采用统一目录名，数据准备脚本按仓库路径查找单体。Bookstore 的部署副本保留了本次使用的访问限制，需自行设置测试客户端地址。Airline-booking 的固定测试身份改为从环境读取。三份 `workload_profile.json` 均与原产物逐字节一致。发布副本已离线复核，未另做云端复测。
- 这些目录用于审阅，未包含可直接恢复的本机任务数据库、工作进程配置或实时部署输出。不要将新运行写入归档目录。
