# Shopping-cart · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

**A1–A3 通过，A4 未通过，尚未冻结。** A3 回归 7/7。A2 用例依据单体生成，未使用官方 E2E。A4 跑完 8 个点，前 7 个点的汇总标记通过。突发时 10 类请求均未达到服务目标，最高单类错误率 14.29%，未扩容。

[A3 验收](baseline_infra/a3_verify_all.json) · [部署说明](baseline_infra/HANDOFF.md) · [A4 结果](eval/masg_baseline/review.json) · [日志](coord/run/A4/sweep.log) · [执行轨迹](coord/run/A4/trace.jsonl) · [异常](coord/run/A4/errors.log) · [原始门禁结论](eval/masg_baseline/_a4_auto_result.json) · [逐点数据](eval/masg_baseline/sweep_summary.json)

## A4 复核重点

**过载期间只替换了实例。** 本机首次功能复核 [5/7](eval/masg_baseline/first_attempt/functional_golden_report.json)，有两项连接错误，另一次准备超时。改由同区执行后，同一套件 [7/7](eval/masg_baseline/functional_golden_report.json)。[突发点](eval/masg_baseline/BURST/point.json)目标 59.806 RPS，最高一分钟平均 CPU 59.33%。[伸缩记录](eval/masg_baseline/scaling-summary.json)显示健康检查失败后替换了实例，突发容量始终为 1。CPU 没有连续 3 分钟超过 70%。

建议检查同步进程排队、下游等待和健康检查延迟，再确认瓶颈归类。具体瓶颈尚未实证。

## 离线复核

使用仓库 README 所列依赖。在仓库根目录运行以下 PowerShell 命令，使用单独副本，输出写入临时目录。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'rsi-mono2esls/src'
$ws = Join-Path (Get-Location).Path 'rsi-mono2esls/runs/shopping-cart-20270101-225337-a'
$out = Join-Path ([IO.Path]::GetTempPath()) ('cart-offline-' + [guid]::NewGuid().ToString('N'))
python -B "$ws/loadtest/verify_a2_offline.py" --monolith-dir "Mono2Sls-artifacts/mono_benchmark/shopping-cart" --out-dir "$out"
```

该命令使用模拟响应核验路由、负载和异步探测。输出目录是本次离线检查的临时数据。
