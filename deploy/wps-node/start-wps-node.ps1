<#
.SYNOPSIS
    Start the standalone Windows WPS COM refresh HTTP service in a normal user desktop session.
#>
param(
    [string]$EnvFile = "",
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $EnvFile) {
    $EnvFile = Join-Path $ScriptDir ".env"
}

if (Test-Path -LiteralPath $EnvFile) {
    Get-Content -LiteralPath $EnvFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $idx = $line.IndexOf("=")
        if ($idx -gt 0) {
            $k = $line.Substring(0, $idx).Trim()
            $v = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
            [System.Environment]::SetEnvironmentVariable($k, $v, "Process")
        }
    }
}

# Check elevation warning (HKCU WPS COM breaks under elevated PowerShell)
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Warning "当前终端为管理员权限！如果 WPS 仅为当前用户安装，请改用普通权限 PowerShell 运行本脚本。"
}

if (-not $PythonExe -and $env:WPS_NODE_PYTHON) {
    $PythonExe = $env:WPS_NODE_PYTHON
}
if (-not $PythonExe) {
    $repoVenv = Join-Path $ScriptDir "..\..\.venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $repoVenv) {
        $PythonExe = (Resolve-Path -LiteralPath $repoVenv).Path
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        $PythonExe = (Get-Command python).Source
    } elseif (Get-Command py -ErrorAction SilentlyContinue) {
        $PythonExe = (Get-Command py).Source
    } else {
        throw "未找到 Python 3.10+，请安装 Python 或传入 -PythonExe 参数。"
    }
}

$serverPy = Join-Path $ScriptDir "wps_refresh_server.py"
$argsList = @($serverPy)
if ($env:WPS_NODE_WORK_ROOT) {
    $argsList += @("--work-root", $env:WPS_NODE_WORK_ROOT)
}

Write-Host "Starting WPS refresh node via $PythonExe ..." -ForegroundColor Cyan
& $PythonExe @argsList
