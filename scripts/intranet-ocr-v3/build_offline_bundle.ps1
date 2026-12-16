<#
.SYNOPSIS
    Download the 9 incremental PP-StructureV3 offline models on an internet-connected PC
    and assemble a self-contained folder ready to copy to 192.168.1.91 (offline).

.EXAMPLE
    .\scripts\intranet-ocr-v3\build_offline_bundle.ps1
    .\scripts\intranet-ocr-v3\build_offline_bundle.ps1 -OutDir "D:\ocr-v3-bundle"
#>
param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $OutDir) {
    $repoRoot = (Resolve-Path (Join-Path $scriptDir "..\..")).Path
    $OutDir = Join-Path $repoRoot ".local\intranet-ocr-v3-bundle"
}

$modelsDir = Join-Path $OutDir "models"
$tarsDir = Join-Path $OutDir "tars"
New-Item -ItemType Directory -Force -Path $modelsDir, $tarsDir | Out-Null

$baseUrl = "https://paddle-model-ecology.bj.bcebos.com/paddlex/official_inference_model/paddle3.0.0"

$models = @(
    @{ Name = "PP-DocLayout_plus-L_infer";                 Desc = "版面检测（标题/正文/表格/印章）" },
    @{ Name = "PP-LCNet_x1_0_doc_ori_infer";               Desc = "整页方向自动转正（横扫/倒扫）" },
    @{ Name = "PP-LCNet_x1_0_textline_ori_infer";          Desc = "文本行方向分类" },
    @{ Name = "PP-LCNet_x1_0_table_cls_infer";             Desc = "有线/无线表格分类" },
    @{ Name = "SLANeXt_wired_infer";                       Desc = "有线表格结构还原" },
    @{ Name = "SLANet_plus_infer";                         Desc = "无线表格结构还原" },
    @{ Name = "RT-DETR-L_wired_table_cell_det_infer";      Desc = "有线表格单元格检测" },
    @{ Name = "RT-DETR-L_wireless_table_cell_det_infer";   Desc = "无线表格单元格检测" },
    @{ Name = "PP-OCRv4_server_seal_det_infer";            Desc = "红章检测与印章文字分离" }
)

Write-Host "=== 构建 192.168.1.91 PP-StructureV3 离线升级包 ===" -ForegroundColor Cyan
Write-Host "输出目录: $OutDir"
Write-Host "说明: PP-OCRv5_server_det / PP-OCRv5_server_rec 已在 91 镜像 /models 内，无需重复下载。`n"

$idx = 0
foreach ($m in $models) {
    $idx += 1
    $name = $m.Name
    $desc = $m.Desc
    $url = "$baseUrl/$name.tar"
    $tarPath = Join-Path $tarsDir "$name.tar"
    $extractDir = Join-Path $modelsDir $name

    $hasWeights = (Test-Path (Join-Path $extractDir "inference.pdiparams")) -and (
        (Test-Path (Join-Path $extractDir "inference.json")) -or
        (Test-Path (Join-Path $extractDir "inference.pdmodel"))
    )

    if ($hasWeights) {
        Write-Host "[$idx/$($models.Count)] [已就绪] $name ($desc)" -ForegroundColor Green
        continue
    }

    if (-not (Test-Path $tarPath) -or (Get-Item $tarPath).Length -lt 10240) {
        Write-Host "[$idx/$($models.Count)] 下载 $name ($desc) ..." -ForegroundColor Yellow
        $tmpTar = "$tarPath.part"
        if (Test-Path $tmpTar) { Remove-Item -Force $tmpTar }
        curl.exe -fL --retry 3 --retry-delay 2 --progress-bar -o $tmpTar $url
        if ($LASTEXITCODE -ne 0) {
            throw "下载失败: $url (curl exit $LASTEXITCODE)"
        }
        Move-Item -Force $tmpTar $tarPath
    } else {
        Write-Host "[$idx/$($models.Count)] 复用已下载压缩包 $name.tar" -ForegroundColor DarkCyan
    }

    Write-Host "  解压 $name.tar -> $modelsDir ..."
    tar.exe -xf $tarPath -C $modelsDir
    if ($LASTEXITCODE -ne 0) {
        throw "解压失败: $tarPath"
    }

    # Verify extracted directory structure
    $ok = (Test-Path (Join-Path $extractDir "inference.pdiparams")) -and (
        (Test-Path (Join-Path $extractDir "inference.json")) -or
        (Test-Path (Join-Path $extractDir "inference.pdmodel"))
    )
    if (-not $ok) {
        throw "解压后未在 $extractDir 找到 inference.pdiparams + inference.json/pdmodel，请检查压缩包结构。"
    }
    Write-Host "  [校验通过] $name" -ForegroundColor Green
}

# Copy runtime files into the self-contained bundle
Copy-Item -Force (Join-Path $scriptDir "app.py") (Join-Path $OutDir "app.py")
Copy-Item -Force (Join-Path $scriptDir "PP-StructureV3.offline.yaml") (Join-Path $modelsDir "PP-StructureV3.offline.yaml")
Copy-Item -Force (Join-Path $scriptDir "start-on-91.ps1") (Join-Path $OutDir "start-on-91.ps1")

# Remove tar cache notice (keep tars optional; user only needs OutDir minus tars if space is tight)
$modelsSizeMb = [math]::Round(((Get-ChildItem -Path $modelsDir -Recurse -File | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host "`n=== 离线升级包构建完成 ===" -ForegroundColor Green
Write-Host "已就绪目录: $OutDir"
Write-Host "增量模型解压总大小: ${modelsSizeMb} MB（9 个模型全部校验通过）"
Write-Host "`n下一步操作：" -ForegroundColor Cyan
Write-Host "1. 将 $OutDir 文件夹（tars 子目录可不拷，只拷 app.py + start-on-91.ps1 + models 文件夹）复制到 192.168.1.91，例如 D:\ocr-v3"
Write-Host "2. 在 192.168.1.91 的 PowerShell 执行："
Write-Host "   cd D:\ocr-v3; .\start-on-91.ps1"
Write-Host "   （默认在 9001 端口旁路启动，使用 GPU 1 [RTX 3060 12GB]，不影响原 9000 服务和 4090 画图）"
