# Isolated OpenHarness launcher for agent-perf-ecommerce
# Runs inside D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce with ZERO custom MCP servers, stripped PYTHONPATH/RSI_* vars, and strict path isolation.
$ErrorActionPreference = "Stop"
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Get-ChildItem Env:RSI_* -ErrorAction SilentlyContinue | ForEach-Object { Remove-Item "Env:$($_.Name)" -ErrorAction SilentlyContinue }
$env:PYTHONUTF8 = "1"
$prompt = Get-Content -Raw -Encoding UTF8 "D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\.harness\prompt.md"
$settings = "D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\.harness\settings.json"
$streamLog = "D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\.harness\stream.jsonl"
$errLog = "D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\.harness\stderr.log"

Write-Host "Launching isolated baseline in D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce ..."
& "C:\Users\36029\miniconda3\envs\mono2esls\Scripts\oh.exe" `
  -p $prompt `
  --settings $settings `
  --permission-mode full_auto `
  --max-turns 250 `
  --output-format stream-json `
  --cwd "D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce" `
  1> $streamLog 2> $errLog
Write-Host "Exited with code $LASTEXITCODE. Logs: $streamLog"
