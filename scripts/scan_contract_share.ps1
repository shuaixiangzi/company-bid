param(
    [Parameter(Mandatory = $true)]
    [string]$Source,
    [string]$Out = "",
    [int]$HotYears = 4,
    [switch]$NoRedSeal,
    [switch]$RedactPaths,
    [switch]$OpenHtml
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "待扫描目录不存在或不是文件夹：$Source"
}

if (-not $Out) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $Out = Join-Path $RepoRoot ".local\share-scans\scan-$stamp"
}

$m2Py = Join-Path $RepoRoot ".local\m2-venv\Scripts\python.exe"
$venvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$m2Site = Join-Path $RepoRoot ".local\m2-venv\Lib\site-packages"

if (Test-Path -LiteralPath $m2Py) {
    $Python = $m2Py
    $env:PYTHONPATH = (Join-Path $RepoRoot "src")
} elseif (Test-Path -LiteralPath $venvPy) {
    $Python = $venvPy
    $parts = @((Join-Path $RepoRoot "src"))
    if (Test-Path -LiteralPath $m2Site) { $parts += $m2Site }
    $env:PYTHONPATH = ($parts -join ";")
} else {
    throw "未找到本机 Python 环境（.local\m2-venv 或 .venv）。"
}

$env:PYTHONNOUSERSITE = "1"
$env:PYTHONIOENCODING = "utf-8"

$cliArgs = @(
    "-m", "company_bid.archive_share_scanner",
    "--source", $Source,
    "--out", $Out,
    "--hot-years", "$HotYears"
)
if ($NoRedSeal) { $cliArgs += "--no-red-seal" }
if ($RedactPaths) { $cliArgs += "--redact-paths" }

Write-Host "[L0 只读体检] 开始扫描：$Source"
Write-Host "[L0 只读体检] 输出目录：$Out（严格只读，零外网调用）"

Push-Location $RepoRoot
try {
    & $Python @cliArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

$htmlReport = Join-Path $Out "inventory-report.html"
if ($OpenHtml -and (Test-Path -LiteralPath $htmlReport)) {
    Start-Process $htmlReport
}
