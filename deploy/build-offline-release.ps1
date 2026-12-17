<#
.SYNOPSIS
    Build the linux/amd64 Docker image on Windows Docker Desktop and assemble
    two self-contained offline deployment packages:
      1) linux-bundle/  (offline docker images tar.gz + compose + scripts + bge-small-zh-v1.5)
      2) wps-node/      (standalone Windows WPS COM refresh service + wps_export.ps1)

.EXAMPLE
    .\deploy\build-offline-release.ps1
    .\deploy\build-offline-release.ps1 -OutDir "E:\company-bid-release" -SkipImageExport
#>
param(
    [string]$OutDir = "",
    [string]$ImageTag = "company-bid:latest",
    [string]$PostgresImage = "postgres:18-bookworm",
    [string]$LegacyUsersDb = "",
    [switch]$SkipBuild,
    [switch]$SkipImageExport
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutDir) {
    $OutDir = Join-Path $RepoRoot ".local\release-bundle"
}

$LinuxOut = Join-Path $OutDir "linux-bundle"
$WpsOut   = Join-Path $OutDir "wps-node"
New-Item -ItemType Directory -Force -Path $LinuxOut, $WpsOut | Out-Null

Push-Location $RepoRoot
try {
    if (-not $SkipBuild) {
        Write-Host "=== [1/4] 构建 Linux amd64 镜像: $ImageTag ===" -ForegroundColor Cyan
        docker build --platform linux/amd64 -t $ImageTag -f Dockerfile .
        if ($LASTEXITCODE -ne 0) { throw "Docker build 失败" }
    }

    if (-not $SkipImageExport) {
        Write-Host "=== [2/4] 拉取 $PostgresImage (linux/amd64) 并导出离线镜像包 ===" -ForegroundColor Cyan
        docker pull --platform linux/amd64 $PostgresImage
        if ($LASTEXITCODE -ne 0) { throw "拉取 $PostgresImage 失败" }

        $tarPath = Join-Path $LinuxOut "company-bid-images.tar"
        $gzPath  = "$tarPath.gz"
        if (Test-Path $tarPath) { Remove-Item -Force $tarPath }
        if (Test-Path $gzPath)  { Remove-Item -Force $gzPath }

        docker save -o $tarPath $ImageTag $PostgresImage
        if ($LASTEXITCODE -ne 0) { throw "docker save 失败" }

        Write-Host "压缩镜像包为 .tar.gz（请稍候）..." -ForegroundColor Yellow
        .\.local\m2-venv\Scripts\python.exe -c "import gzip, shutil, sys; src, dst = sys.argv[1], sys.argv[2]; f_in = open(src, 'rb'); f_out = gzip.open(dst, 'wb', compresslevel=5); shutil.copyfileobj(f_in, f_out, 1024*1024); f_in.close(); f_out.close()" $tarPath $gzPath
        if ($LASTEXITCODE -ne 0) { throw "gzip 压缩失败" }
        Remove-Item -Force $tarPath
        $sizeMb = [math]::Round((Get-Item $gzPath).Length / 1MB, 1)
        Write-Host "[OK] 已生成离线镜像包: $gzPath (${sizeMb} MB)" -ForegroundColor Green
    }

    Write-Host "=== [3/4] 组装 Linux 部署包 ($LinuxOut) ===" -ForegroundColor Cyan
    foreach ($f in @("docker-compose.yml", ".env.example", "init-host.sh", "backup.sh", "README.md")) {
        $srcFile = Join-Path $RepoRoot "deploy\linux\$f"
        $dstFile = Join-Path $LinuxOut $f
        if ($f.EndsWith(".sh")) {
            # Ensure UTF-8 (no BOM) + LF line endings for Linux shell scripts
            $content = (Get-Content -LiteralPath $srcFile -Raw -Encoding UTF8) -replace "`r`n", "`n"
            [System.IO.File]::WriteAllText($dstFile, $content, [System.Text.UTF8Encoding]::new($false))
        } else {
            Copy-Item -Force $srcFile $dstFile
        }
    }

    $bgeSrc = Join-Path $RepoRoot ".local\models\bge-small-zh-v1.5"
    if (Test-Path -LiteralPath $bgeSrc) {
        $bgeDst = Join-Path $LinuxOut "models\bge-small-zh-v1.5"
        New-Item -ItemType Directory -Force -Path $bgeDst | Out-Null
        Copy-Item -Force (Join-Path $bgeSrc "model.onnx") (Join-Path $bgeDst "model.onnx")
        Copy-Item -Force (Join-Path $bgeSrc "tokenizer.json") (Join-Path $bgeDst "tokenizer.json")
        Write-Host "[OK] 已附带本地向量模型 bge-small-zh-v1.5" -ForegroundColor Green
    } else {
        Write-Warning "未在 $bgeSrc 找到本地向量模型，请手动复制到 Linux /home/docker/app/bid-2/models/bge-small-zh-v1.5/"
    }

    if ($LegacyUsersDb -and (Test-Path -LiteralPath $LegacyUsersDb)) {
        $seedDst = Join-Path $LinuxOut "seed"
        New-Item -ItemType Directory -Force -Path $seedDst | Out-Null
        Copy-Item -Force -LiteralPath $LegacyUsersDb (Join-Path $seedDst "tenderparse.db")
        Write-Host "[OK] 已附带旧版账号库 seed\tenderparse.db（首次启动自动同步 6 个账号）" -ForegroundColor Green
    }

    Write-Host "=== [4/4] 组装 Windows WPS 刷域独立包 ($WpsOut) ===" -ForegroundColor Cyan
    foreach ($f in @("wps_refresh_server.py", ".env.example", "start-wps-node.ps1", "install-startup-task.ps1", "README.md")) {
        Copy-Item -Force (Join-Path $RepoRoot "deploy\wps-node\$f") (Join-Path $WpsOut $f)
    }
    Copy-Item -Force (Join-Path $RepoRoot "experiments\deepseek_harness\wps_export.ps1") (Join-Path $WpsOut "wps_export.ps1")

    # Generate SHA-256 release manifest for transfer verification
    $gitCommit = (git rev-parse --short HEAD 2>$null)
    if (-not $gitCommit) { $gitCommit = "unknown" }
    $builtAt = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss zzz")
    $manifestLines = @(
        "Company-Bid Offline Release Manifest",
        "BuiltAt   : $builtAt",
        "GitCommit : $gitCommit",
        "AppImage  : $ImageTag",
        "PgImage   : $PostgresImage",
        "LinuxHost : 192.168.10.97 (/home/docker/app/bid-2, port 8765)",
        "WinWpsHost: 192.168.1.91 (C:\CompanyBidWpsNode, port 18766)",
        "",
        "SHA-256 Checksums:"
    )
    Get-ChildItem -LiteralPath $OutDir -Recurse -File | Where-Object { $_.Name -ne "RELEASE-MANIFEST.txt" } | Sort-Object FullName | ForEach-Object {
        $rel = $_.FullName.Substring($OutDir.Length + 1).Replace('\', '/')
        $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLower()
        $manifestLines += "$hash  $rel  ($($_.Length) bytes)"
    }
    $manifestPath = Join-Path $OutDir "RELEASE-MANIFEST.txt"
    [System.IO.File]::WriteAllText($manifestPath, ($manifestLines -join "`n") + "`n", [System.Text.UTF8Encoding]::new($false))

    Write-Host "`n=== 发布包组装完成 ===" -ForegroundColor Green
    Write-Host "1) Linux 包  : $LinuxOut -> 拷到 192.168.10.97:/home/docker/app/bid-2/"
    Write-Host "2) Windows 包: $WpsOut -> 拷到 192.168.1.91（与内网 OCR 同机）C:\CompanyBidWpsNode\"
    Write-Host "3) 校验清单  : $manifestPath"
} finally {
    Pop-Location
}
