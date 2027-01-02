# Echo · 三应用 Stage A 阶段记录

2027-01-01 至 01-02（UTC+8），基于 [8b4fde84](https://github.com/emmaw16917/m2s-mono2sls-on-openharness/tree/8b4fde84b69d5b6cb2b55e9244c24da61d8213a7/rsi-mono2esls)。三个应用均通过 A3，**A4 全部未通过，套件尚未冻结，暂不用于论文性能排名。** 本次追加 Airline Booking、Shopping Cart 的 A3，以及三个应用的 A4 记录。

| 应用 | A3 回归 | 有成功断言的接口 | A4 实测点 | 点级通过 | 进度与记录 |
|---|---:|---:|---:|---:|---|
| [Bookstore](bookstore-20270101-225337-a/) | 9/9 | 15/15 | 8/8 | 7/8 | [A3](bookstore-20270101-225337-a/storage/stage_reports/A3.json) · [A4](bookstore-20270101-225337-a/eval/masg_baseline/review.json) · [日志与轨迹](bookstore-20270101-225337-a/coord/run/) |
| [Airline Booking](airline-booking-20270101-225337-a/) | 9/9 | 18/18 | 0/8 | 未执行 | [A3](airline-booking-20270101-225337-a/storage/stage_reports/A3.json) · [A4](airline-booking-20270101-225337-a/eval/masg_baseline/review.json) · [日志与轨迹](airline-booking-20270101-225337-a/coord/run/) |
| [Shopping Cart](shopping-cart-20270101-225337-a/) | 7/7 | 10/10 | 8/8 | 7/8 | [A3](shopping-cart-20270101-225337-a/storage/stage_reports/A3.json) · [A4](shopping-cart-20270101-225337-a/eval/masg_baseline/review.json) · [日志与轨迹](shopping-cart-20270101-225337-a/coord/run/) |

A1、A2 并行，A4 错峰。配置为 GPT-6.2 Sol xhigh、`benchmark`、`adaptive`、`full_async`、`--no-official-tests`。三个应用的 A2 回归用例均由 Stage A 基于单体源码生成，接口覆盖以各自 A1 清单为分母。论文功能等价性仍使用独立的 Mono2SLS E2E。负载配置的 `frozen` 仅指请求配比固定。

## 为什么 A4 没通过

- **Bookstore** 的突发目标约 240 RPS，最高一分钟平均 CPU 51.50%，未扩容。确认吞吐和标定值差距较大，需核查 CPU 缺样和容量选取。大事件超限后采用无损压缩，复用前七点，仅补跑突发点。拟合恢复限制见 [Bookstore 说明](bookstore-20270101-225337-a/README.md)。
- **Airline Booking** 在模拟支付准备阶段中止。写入后查询偶发找不到，疑与多进程内存不共享有关。建议统一模拟支付状态共享方案，再验证跨进程、跨实例读取。
- **Shopping Cart** 突发时最高单类错误率 14.29%，最高一分钟平均 CPU 59.33%。健康检查失败后只发生实例替换，未扩容。建议检查排队和下游等待后再确定瓶颈。

两套完成八点的应用均触发 `V11.2-BURST-NOSCALE`。建议分开诊断“压力可能不足”和“已经过载但未扩容”。两套都按 240 秒准备突发数据，实际有 9 个 60 秒峰值窗口，还需核对一次性数据是否跨窗口复用。尚无证据将本轮错误归因于数据耗尽。

## 如何读归档

- 先看各目录的 `README.md` 和 `eval/masg_baseline/review.json`。后者是从本轮记录整理的审阅摘要。原始点级标记来自 `all_slo_passed`，部分通过点仍含类别级 `inconclusive`。逐类结果保留在各点的 `point.json`。
- 两套完成测量的应用保留探测、标定、逐点汇总和验收文件。`storage/stage_reports/A4.json` 的 `COMPLETE` 只表示测量完成，最终以 `_a4_auto_result.json` 的 `ok: false` 为准。Airline Booking 没有产生 A4 标定报告或负载点，只归档准备失败和只读抽查证据。
- `coord/report.md`、`events.jsonl` 与 `usage.json` 记录调度器至 A3 的结果。A4 独立执行，未调用模型，不计入模型用量。A3 阶段材料中关于尚未开始 A4 的文字只描述当时的交接状态。
- `coord/run/A3-a1/` 保留脱敏调度、MCP 和模型工具事件。新增 263 条事件，65 次模型调用逐次核对用量。保留顺序、工具类型、错误标记和用量，操作类别由关键词归纳。未包含模型原文、命令和原始输出。
- `coord/run/A4/` 的 `sweep.log` 保留原始行号，`trace.jsonl` 从同一日志提取 160 条执行事件，`errors.log` 仅保留异常类型与类别。各目录的 `usage.jsonl` 是读写采样，`regional.jsonl` 是同区准备与功能检查用时。A4 没有 Agent 对话轨迹。
- `baseline_infra/` 归档单体部署模板和实测验收。应用目录保留既有 `seed_data/`、`loadtest/` 和 `tests/functional/`，负载配置未改。部署、访问控制和恢复包含本机适配，未验证其他环境下自动复现。审阅副本省略本机路径、测试身份、真实地址、资源标识、连接参数、原始请求和私有工作区，不可用作直接续跑目录。

## Bookstore 实测范围

[验收记录](bookstore-20270101-225337-a/baseline_infra/a3_verify_all.json) · [场景结果](bookstore-20270101-225337-a/baseline_infra/smoke_functional.json) · [覆盖明细](bookstore-20270101-225337-a/baseline_infra/smoke_coverage.json)

原单体没有公开健康检查路由。A3 生成的部署入口加载原始服务后增加 `/health`，业务路由未改。模型负责生成配置和处理回执，隔离环境外的受信任调度端执行 CDK 部署、上传、导入与实测。真实 AWS 单体基线读回核实 384 本书，9 个 A2 冒烟场景均通过，覆盖 A1 登记的 15 个业务接口。另验证健康接口和 CPU、内存指标可采集。此次包含本机部署适配，尚未验证原命令在其他电脑上全自动跑通。
