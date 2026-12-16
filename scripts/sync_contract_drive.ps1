param(
    [Parameter(Mandatory = $true)]
    [string]$Source,
    [string]$Ledger = "",
    [int]$HotSince = 2023,
    [switch]$HotOnly,
    [switch]$Apply,
    [string]$ActorId = "",
    [string]$Reports = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "待同步目录不存在或不是文件夹：$Source"
}

if (-not $Reports) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $Reports = Join-Path $RepoRoot ".local\drive-sync-reports\sync-$stamp"
}

$m2Py = Join-Path $RepoRoot ".local\m2-venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $m2Py)) {
    throw "未找到本机平台 Python 环境：$m2Py"
}

$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:PYTHONNOUSERSITE = "1"
$env:PYTHONIOENCODING = "utf-8"

$cliArgs = @(
    "-m", "company_bid.platform.contract_drive_sync",
    "--source", $Source,
    "--hot-since", "$HotSince",
    "--reports", $Reports
)
if ($Ledger) { $cliArgs += @("--ledger", $Ledger) }
if ($HotOnly) { $cliArgs += "--hot-only" }
if ($Apply) {
    if (-not $ActorId) { throw "执行 -Apply 写入模式须提供 -ActorId（超管 user_id）。" }
    $cliArgs += @("--apply", "--actor-id", $ActorId)
}

Write-Host "[合同目录智能分拣] 源目录：$Source（严格只读）"
Write-Host "[合同目录智能分拣] 报告区：$Reports"

Push-Location $RepoRoot
try {
    & $m2Py @cliArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}
