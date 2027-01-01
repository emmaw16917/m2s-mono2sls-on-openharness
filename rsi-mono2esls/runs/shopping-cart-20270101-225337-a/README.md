# Shopping-cart · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

A1、A2 已通过，仅做过离线验证。A2 用例由模型依据单体生成，未使用官方 E2E。A4 尚未运行。

## 离线复核

使用仓库 README 所列依赖。在仓库根目录运行以下 PowerShell 命令，使用单独副本，输出写入临时目录。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'rsi-mono2esls/src'
$ws = Join-Path (Get-Location).Path 'rsi-mono2esls/runs/shopping-cart-20270101-225337-a'
$out = Join-Path ([IO.Path]::GetTempPath()) ('cart-offline-' + [guid]::NewGuid().ToString('N'))
python -B "$ws/loadtest/verify_a2_offline.py" --monolith-dir "Mono2Sls-artifacts/mono_benchmark/shopping-cart" --out-dir "$out"
```

该命令使用模拟响应核验路由、负载和异步探测。输出目录是本次离线检查的临时数据。
