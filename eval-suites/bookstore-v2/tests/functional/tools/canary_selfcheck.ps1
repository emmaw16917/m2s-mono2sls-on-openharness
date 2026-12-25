# A2 self-verification: run the pipeline's own async canary engine against a live local monolith.
# Starts the real MONOLITH with disposable RSI-A2-Verify-Bookstore-* tables, renders one point
# (fresh JWTs + real trigger_pool) via loadtest/prepare_point.py, probes it with
# rsi_mono2esls.aws_ops.async_canary.run_async_canary_probe, then kills the server BY PID.
$ErrorActionPreference = "Continue"
$ws = "D:\Emma\MyLab\Mono2SLs\rsi-mono2esls\runs\bookstore-bench-v2"
$mono = "D:\Emma\MyLab\Mono2SLs\Mono2Sls-artifacts\mono_benchmark\bookstore"
$prefix = "RSI-A2-Verify-Bookstore-"

$env:PORT = "3199"
$env:NODE_ENV = "production"
$env:AUTH_DEV_MODE = "false"
$env:AWS_REGION = "us-east-1"
$env:BOOKS_TABLE = "$prefix" + "Books"
$env:CART_TABLE = "$prefix" + "Cart"
$env:ORDERS_TABLE = "$prefix" + "Orders"
$env:USERS_TABLE = "$prefix" + "Users"
$env:BESTSELLERS_TABLE = "$prefix" + "Bestsellers"
$env:BOOKSTORE_TABLE_PREFIX = $prefix

Set-Location $mono
$p = Start-Process -FilePath "node" -ArgumentList "server.js" -WorkingDirectory $mono -PassThru -WindowStyle Hidden
$pid2 = $p.Id
Write-Output "monolith pid=$pid2"
Start-Sleep -Seconds 8
Set-Location $ws
try {
    if (-not $env:SELFCHK_POOL) { $env:SELFCHK_POOL = "4" }
    if (-not $env:SELFCHK_DUR) { $env:SELFCHK_DUR = "6" }
    if (-not $env:SELFCHK_LABEL) { $env:SELFCHK_LABEL = "selfcheck3" }
    python tests\functional\tools\verify_canary_contract.py --base-url http://127.0.0.1:3199 --duration $env:SELFCHK_DUR --pool-size $env:SELFCHK_POOL --label $env:SELFCHK_LABEL
    Write-Output "canary exit=$LASTEXITCODE"
} finally {
    taskkill /PID $pid2 /F /T | Out-Null
    Write-Output "server killed"
}
