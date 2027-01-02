# Bookstore · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

**A1–A3 通过，A4 未通过，尚未冻结。** A3 回归 9/9。A2 用例依据单体生成，未使用官方 E2E。A4 中断后复用 7 个点并补跑突发点。突发时请求错误率为零，但 14 类中有 8 类未达到服务目标，未扩容。

[A3 验收](baseline_infra/a3_verify_all.json) · [部署说明](baseline_infra/HANDOFF.md) · [A4 结果](eval/masg_baseline/review.json) · [日志](coord/run/A4/sweep.log) · [执行轨迹](coord/run/A4/trace.jsonl) · [异常](coord/run/A4/errors.log) · [原始门禁结论](eval/masg_baseline/_a4_auto_result.json) · [逐点数据](eval/masg_baseline/sweep_summary.json)

## A4 复核重点

**突发压力可能偏低。** [探测记录](eval/masg_baseline/_rmax_probes.json)中 320 和 480 RPS 两个快速筛选通过的点缺少 CPU 样本。90 秒确认实际吞吐为 479.488 RPS，最终[标定值](storage/calibration_report.json)为 159.957 RPS，生成的[突发目标](eval/masg_baseline/BURST/point.json)为 239.935 RPS。[最高一分钟平均 CPU](eval/masg_baseline/scaling-summary.json)为 51.50%。建议核对缺失采样、延迟约束和两套容量选取规则，避免直接把确认吞吐当作标定值。

**续跑限制。** 11,816 个场景对应的原始请求体达 6,770,495 字节，超过 6,291,456 字节的同步调用限制。使用无损压缩，计时前解压并校验，复用[七点记录](eval/masg_baseline/pre-burst/sweep_checkpoint.json)。中断前完整拟合向量未落盘，[重拟合](eval/masg_baseline/resume-fit.json)为 63.981 RPS，偏离原标定超过 5%。保留原标定，按实测点重新计算服务目标和可变成本。建议统一大事件传输和断点恢复后复核。

## 离线复核

使用仓库 README 所列依赖。在仓库根目录运行以下 PowerShell 命令，使用单独副本，输出写入临时目录。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'rsi-mono2esls/src'
$ws = Join-Path (Get-Location).Path 'rsi-mono2esls/runs/bookstore-20270101-225337-a'
python -B "$ws/loadtest/verify_offline.py"
```

这里只运行本机回环检查。[真实冒烟结果](baseline_infra/smoke_functional.json) 与 [接口覆盖明细](baseline_infra/smoke_coverage.json) 单独存放。本轮 A4 已独立部署并重新导入数据。部署说明见 [HANDOFF](baseline_infra/HANDOFF.md)。发布版用 `BOOKSTORE_A3_CLIENT_IPV4` 接收授权客户端的 IPv4 地址，多个地址用逗号分隔。云模板修改仅限运行标识和测试访问配置。
