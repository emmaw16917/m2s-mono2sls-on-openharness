# Airline-booking · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

**A1–A3 通过，A4 未通过，尚未冻结。** A3 回归 9/9。A2 用例依据单体生成，未使用官方 E2E。A4 在准备模拟支付数据时收到 HTTP 400，尚未执行功能复核和 8 个压测点。

[A3 验收](baseline_infra/a3_verify_all.json) · [部署说明](baseline_infra/HANDOFF.md) · [A4 结果](eval/masg_baseline/review.json) · [日志](coord/run/A4/sweep.log) · [执行轨迹](coord/run/A4/trace.jsonl) · [异常](coord/run/A4/errors.log)

## A4 复核重点

**模拟支付读写不一致。** A3 首次因超时通过 8/9，同栈复核通过 9/9。A4 在 `warm_payments` 写入后查询时，预期 200，实际返回 400。一次[只读检查](eval/masg_baseline/payments-consistency.json)连续成功 14 次，换一笔记录[并发读取](eval/masg_baseline/payments-reads.json)得到 200、200、400。原单体用进程内字典保存模拟支付，两个 Gunicorn 进程不共享内存，与观察一致。未逐请求追踪进程，仍需验证。

建议先与各基线统一模拟支付的共享方式，检查跨进程、跨实例的读写，再开始性能标定。保留支付场景。

## 离线复核

使用仓库 README 所列依赖。在仓库根目录运行以下 PowerShell 命令，使用单独副本，输出写入临时目录。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'rsi-mono2esls/src'
$ws = Join-Path (Get-Location).Path 'rsi-mono2esls/runs/airline-booking-20270101-225337-a'
$env:AIRLINE_BENCH_ADMIN_SUB = [guid]::NewGuid().ToString('N')
$env:AIRLINE_BENCH_ADMIN_EMAIL = $env:AIRLINE_BENCH_ADMIN_SUB + '@example.invalid'
$env:AIRLINE_BENCH_ADMIN_PASSWORD = [guid]::NewGuid().ToString('N')
$env:AIRLINE_BENCH_PROTECTED_SUB = [guid]::NewGuid().ToString('N')
$env:AIRLINE_BENCH_FIXTURE_PREFIX = [guid]::NewGuid().ToString('N')
python -B "$ws/loadtest/check_contract.py"
```

以上随机值仅供离线检查。真实评测应在专用环境中统一设置测试管理员的用户标识、邮箱、口令，另一个应保留的测试用户标识和合成用户口令前缀。重置与测试必须使用同一组配置。不得将这些值或运行生成的 keys 文件提交到仓库。
