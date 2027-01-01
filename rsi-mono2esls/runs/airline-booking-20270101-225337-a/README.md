# Airline-booking · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

A1、A2 已通过，仅做过离线验证。A2 用例由模型依据单体生成，未使用官方 E2E。A4 尚未运行。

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
