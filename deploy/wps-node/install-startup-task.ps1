<#
.SYNOPSIS
    Register an interactive-logon Scheduled Task (non-elevated) and Windows Firewall rule
    for the Windows WPS refresh node.
.EXAMPLE
    .\install-startup-task.ps1 -LinuxServerIp 192.168.10.97 -Port 18766
#>
param(
    [string]$TaskName = "CompanyBid-WPS-Refresh-Node",
    [string]$LinuxServerIp = "192.168.10.97",
    [int]$Port = 18766,
    [switch]$SkipFirewall
)

$ErrorActionPreference = "Stop"
$ScriptDir = (Resolve-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
$StartScript = Join-Path $ScriptDir "start-wps-node.ps1"
if (-not (Test-Path -LiteralPath (Join-Path $ScriptDir ".env"))) {
    throw "请先复制 .env.example 为 .env 并填入 WPS_NODE_TOKEN。"
}

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$StartScript`"" `
    -WorkingDirectory $ScriptDir

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

# CRITICAL: RunLevel Limited (non-elevated) in Interactive session so WPS HKCU COM works!
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

Write-Host "[OK] 已注册普通用户桌面自启任务: $TaskName（用户 $env:USERNAME）" -ForegroundColor Green

if (-not $SkipFirewall) {
    $isAdmin = (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
    if ($isAdmin) {
        $ruleName = "CompanyBid-WPS-Node-TCP-$Port"
        if (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue) {
            Remove-NetFirewallRule -DisplayName $ruleName
        }
        $fwParams = @{
            DisplayName = $ruleName
            Direction   = "Inbound"
            Action      = "Allow"
            Protocol    = "TCP"
            LocalPort   = $Port
        }
        if ($LinuxServerIp) {
            $fwParams["RemoteAddress"] = $LinuxServerIp
        }
        New-NetFirewallRule @fwParams | Out-Null
        Write-Host "[OK] 已放行防火墙入站 TCP $Port（仅允许来源: $LinuxServerIp）" -ForegroundColor Green
    } else {
        Write-Warning "当前为普通权限，未自动添加防火墙规则。请用管理员 PowerShell 运行："
        Write-Host "  New-NetFirewallRule -DisplayName 'CompanyBid-WPS-Node-TCP-$Port' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -RemoteAddress $LinuxServerIp"
    }
}

Write-Host "`n提示：请确保该 Windows 服务器已开启该账号的自动登录（不锁死在无桌面会话），或保持桌面会话在线。" -ForegroundColor Cyan
