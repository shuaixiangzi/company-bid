<#
.SYNOPSIS
    Launch the upgraded offline PP-StructureV3 OCR container on 192.168.1.91 by extending the
    existing `company/paddleocr-api:3.5-gpu` image with offline `wheels/` (zero internet required).

.EXAMPLE
    # Step 1: Safe side-by-side trial on port 9001 using RTX 4090 (gpu:0), keeping 9000 untouched
    powershell -ExecutionPolicy Bypass -File .\start-on-91.ps1 -Device gpu:0 -Port 9001

    # Step 2: After A/B verification passes, switch production port 9000 over (gpu:1 = RTX 3060 12GB, or gpu:0 = RTX 4090)
    powershell -ExecutionPolicy Bypass -File .\start-on-91.ps1 -Device gpu:1 -Port 9000 -ReplaceOld
#>
param(
    [int]$Port = 9001,
    [string]$Device = "gpu:1",
    [string]$BaseImage = "company/paddleocr-api:3.5-gpu",
    [string]$Image = "company/paddleocr-api:3.6-v3-gpu",
    [string]$ContainerName = "",
    [switch]$ReplaceOld,
    [switch]$RebuildImage
)

$ErrorActionPreference = "Stop"
$bundleDir = (Resolve-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
$modelsDir = Join-Path $bundleDir "models"
$wheelsDir = Join-Path $bundleDir "wheels"
$dockerfile = Join-Path $bundleDir "Dockerfile.v3"
$appFile = Join-Path $bundleDir "app.py"
$yamlFile = Join-Path $modelsDir "PP-StructureV3.offline.yaml"

if (-not $ContainerName) {
    $ContainerName = if ($Port -eq 9000) { "paddleocr" } else { "paddleocr-v3" }
}

# 1. Verify all offline files exist before touching Docker
$requiredModels = @(
    "PP-DocLayout_plus-L_infer",
    "PP-LCNet_x1_0_doc_ori_infer",
    "PP-LCNet_x1_0_textline_ori_infer",
    "PP-LCNet_x1_0_table_cls_infer",
    "SLANeXt_wired_infer",
    "SLANet_plus_infer",
    "RT-DETR-L_wired_table_cell_det_infer",
    "RT-DETR-L_wireless_table_cell_det_infer",
    "PP-OCRv4_server_seal_det_infer"
)
foreach ($f in @($appFile, $yamlFile, $dockerfile)) {
    if (-not (Test-Path $f)) { throw "缺少必要文件: $f" }
}
foreach ($m in $requiredModels) {
    $p = Join-Path $modelsDir $m
    if (-not (Test-Path (Join-Path $p "inference.pdiparams"))) {
        throw "缺少离线模型或未解压完整: $p"
    }
}
$whlCount = (Get-ChildItem -Path $wheelsDir -Filter "*.whl" -ErrorAction SilentlyContinue | Measure-Object).Count
if ($whlCount -lt 14) {
    throw "缺少离线 Python 依赖包目录或文件不全: $wheelsDir (当前仅 $whlCount 个 .whl)"
}
Write-Host "[1/4] 本地 9 个离线模型 + $whlCount 个离线依赖包校验通过。" -ForegroundColor Green

# 2. Build thin offline derived image with paddlex[ocr] deps (keeps BaseImage untouched)
$hasImg = docker images -q $Image 2>$null
if (-not $hasImg -or $RebuildImage) {
    Write-Host "[2/4] 离线构建增量镜像 $Image (基于 $BaseImage，约 10 秒) ..." -ForegroundColor Cyan
    docker build -f $dockerfile -t $Image $bundleDir
    if ($LASTEXITCODE -ne 0) {
        throw "离线构建增量镜像失败。"
    }
} else {
    Write-Host "[2/4] 复用已有增量镜像 $Image (如需重装依赖请加 -RebuildImage)。" -ForegroundColor DarkCyan
}

# 3. Stop/remove existing container if requested or if same name exists
if ($Port -eq 9000 -and -not $ReplaceOld) {
    throw "安全保护：端口 9000 正被原容器占用。如需正式替换 9000，请显式加参数 -ReplaceOld；建议先默认用 9001 端口对比验证。"
}

$existing = docker ps -a --filter "name=^/$ContainerName$" --format "{{.Names}}"
if ($existing) {
    Write-Host "[3/4] 停止并移除已有容器 $ContainerName ..." -ForegroundColor Yellow
    docker rm -f $ContainerName | Out-Null
}
if ($ReplaceOld -and $Port -eq 9000) {
    $trial = docker ps -a --filter "name=^/paddleocr-v3$" --format "{{.Names}}"
    if ($trial) {
        Write-Host "      同时清理临时测试容器 paddleocr-v3 ..." -ForegroundColor DarkGray
        docker rm -f paddleocr-v3 | Out-Null
    }
}

# 4. Start container strictly offline
Write-Host "[3/4] 启动容器 $ContainerName (端口 $Port -> 9000, 设备 $Device, 镜像 $Image) ..." -ForegroundColor Cyan
docker run -d `
    --name $ContainerName `
    --restart unless-stopped `
    --gpus all `
    -p "${Port}:9000" `
    -e "OCR_DEVICE=$Device" `
    -e "OCR_PIPELINE_CONFIG=/extra_models/PP-StructureV3.offline.yaml" `
    -e "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True" `
    -v "${modelsDir}:/extra_models:ro" `
    -v "${appFile}:/app/app.py:ro" `
    $Image | Out-Null

if ($LASTEXITCODE -ne 0) {
    throw "docker run 启动失败。"
}

Write-Host "[4/4] 等待 PP-StructureV3 加载模型并就绪（首次加载约 15~40 秒）..." -ForegroundColor Cyan
$ready = $false
for ($i = 1; $i -le 45; $i++) {
    Start-Sleep -Seconds 2
    $state = docker inspect $ContainerName --format "{{.State.Status}}" 2>$null
    if ($state -eq "exited" -or $state -eq "dead") {
        Write-Host "`n容器启动失败，最近日志如下：" -ForegroundColor Red
        docker logs --tail 80 $ContainerName
        exit 1
    }
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2
        if ($resp.status -eq "ok") {
            $ready = $true
            Write-Host "`n=== 启动成功 ===" -ForegroundColor Green
            Write-Host ("健康检查返回: " + ($resp | ConvertTo-Json -Compress))
            break
        }
    } catch {
        Write-Host "." -NoNewline
    }
}

if (-not $ready) {
    Write-Host "`n等待超时，请检查日志：" -ForegroundColor Yellow
    docker logs --tail 60 $ContainerName
    exit 1
}
