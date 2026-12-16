param(
    [Parameter(Mandatory = $true)]
    [string]$ActorId,
    [int]$HotSince = 2023,
    [int]$Limit = 10,
    [ValidateSet("auto", "intranet_paddle", "deepseek", "offline")]
    [string]$OcrEngine = "auto",
    [switch]$NoRedact,
    [switch]$IncludeAiExtracted,
    [switch]$Apply
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $RepoRoot ".local\m2-venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $Python)) {
    throw "未找到本机平台 Python 环境：$Python"
}

$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:PYTHONNOUSERSITE = "1"
$env:PYTHONIOENCODING = "utf-8"

$cliArgs = @(
    "-m", "company_bid.platform.archive_batch_enricher",
    "--actor-id", $ActorId,
    "--hot-since", "$HotSince",
    "--limit", "$Limit",
    "--ocr-engine", $OcrEngine
)
if ($NoRedact) { $cliArgs += "--no-redact" }
if ($IncludeAiExtracted) { $cliArgs += "--include-ai-extracted" }
if ($Apply) { $cliArgs += "--apply" }

Write-Host "[热区批量 OCR 与自动建卡] 上限：$Limit 份 | 热区 >= $HotSince | OCR引擎：$OcrEngine | 模式：$(if ($Apply) { '执行写入' } else { '零费用预估' })"

Push-Location $RepoRoot
try {
    & $Python @cliArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}
