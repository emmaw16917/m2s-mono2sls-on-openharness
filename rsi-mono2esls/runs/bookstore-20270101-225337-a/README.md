# Bookstore · Stage A

[三应用进度与评测口径](../echo-stage-a-20270101.md) · [负载配置](storage/workload_profile.json) · [阶段报告](storage/stage_reports/) · [用时和用量](coord/usage.json) · [日志与 Trace](coord/run/)

A1、A2 和 A3 已通过。A2 用例由模型依据单体生成，未使用官方 E2E。A4 尚未运行。

## 离线复核

使用仓库 README 所列依赖。在仓库根目录运行以下 PowerShell 命令，使用单独副本，输出写入临时目录。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'rsi-mono2esls/src'
$ws = Join-Path (Get-Location).Path 'rsi-mono2esls/runs/bookstore-20270101-225337-a'
python -B "$ws/loadtest/verify_offline.py"
```

这里只运行本机回环检查。[真实冒烟结果](baseline_infra/smoke_functional.json) 与 [接口覆盖明细](baseline_infra/smoke_coverage.json) 单独存放。后续 A4 需要独立部署和重新导入数据。部署说明见 [HANDOFF](baseline_infra/HANDOFF.md)。发布版用 `BOOKSTORE_A3_CLIENT_IPV4` 接收授权客户端的 IPv4 地址，多个地址用逗号分隔。云模板修改仅限运行标识和测试访问配置。
