Param(
    [int]$Repeats = 3,
    [switch]$NoWarmup
)
$ErrorActionPreference = "Stop"
$demo = Join-Path $PSScriptRoot "..\run_demo.py"
$args = @($demo, "all", "--repeats", $Repeats)
if ($NoWarmup) { $args += "--no-warmup" }
python @args
