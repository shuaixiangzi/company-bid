param(
    [Parameter(Mandatory=$true, ParameterSetName='Export')][string]$Folder,
    [Parameter(Mandatory=$true, ParameterSetName='Probe')][switch]$Probe
)
$ErrorActionPreference = 'Stop'

if ($Probe) {
    $beforeProbeIds = @(Get-Process -Name wps -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $probeApp = $null
    $probeOwns = $false
    try {
        $probeApp = New-Object -ComObject KWPS.Application
        $afterProbeIds = @(Get-Process -Name wps -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
        $newProbeIds = @($afterProbeIds | Where-Object { $_ -notin $beforeProbeIds })
        $probeOwns = $newProbeIds.Count -gt 0 -and $probeApp.Documents.Count -eq 0
        if ([string]$probeApp.Path -notmatch 'wps') { throw 'Unexpected Writer COM application' }
    } finally {
        # Only quit the WPS instance that this probe itself spawned (never touch user documents/instances).
        if ($probeApp) {
            if ($probeOwns) {
                try {
                    if ($probeApp.Documents.Count -eq 0) { $probeApp.Quit() }
                } catch {}
            }
            try { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($probeApp) | Out-Null } catch {}
        }
    }
    return
}

function Emit-Stage {
    param([string]$Name)
    $script:stage = $Name
    try {
        [Console]::Out.WriteLine("WPS_STAGE=$Name")
        [Console]::Out.Flush()
    } catch {}
}

$scratch = $null
$doc = $null
$app = $null
$ownsProcess = $false
$documentClosed = $false
$locked = $false
$prevDisplayAlerts = $null
$hasPrevDisplayAlerts = $false
$prevScreenUpdating = $null
$hasPrevScreenUpdating = $false
$prevAutoSecurity = $null
$hasPrevAutoSecurity = $false
$prevUpdateLinks = $null
$hasPrevUpdateLinks = $false
$mutex = [Threading.Mutex]::new($false, 'Local\CompanyBidDeepSeekWpsPreview')
$script:stage = 'wait_for_preview_slot'
try {
    Emit-Stage 'wait_for_preview_slot'
    try { $locked = $mutex.WaitOne([TimeSpan]::FromSeconds(30)) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Another automated WPS preview is running' }

    Emit-Stage 'prepare_short_paths'
    # Some WPS builds return E_FAIL for PDF export to long or non-ASCII paths.
    $tempRoot = [IO.Path]::GetTempPath()
    if ($env:DSH_WPS_STAGE) { $tempRoot = $env:DSH_WPS_STAGE }
    $scratch = Join-Path $tempRoot ('dshwps' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
    [IO.Directory]::CreateDirectory($scratch) | Out-Null
    $original = Join-Path $Folder 'source.docx'
    $inputPath = Join-Path $scratch 'source.docx'
    [string]$pdfPath = Join-Path $scratch 'pages.pdf'
    [string]$copyPath = Join-Path $scratch 'refreshed.docx'
    [IO.File]::Copy($original, $inputPath)
    $sourceHash = (Get-FileHash -LiteralPath $inputPath).Hash.ToLowerInvariant()

    Emit-Stage 'connect_to_wps'
    $existingProcessIds = @(Get-Process -Name wps -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $app = New-Object -ComObject KWPS.Application
    $afterConnectIds = @(Get-Process -Name wps -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $newConnectIds = @($afterConnectIds | Where-Object { $_ -notin $existingProcessIds })
    $ownsProcess = $newConnectIds.Count -gt 0 -and $app.Documents.Count -eq 0

    # Suppress modal dialogs, macro prompts, external-link popups and repainting during headless COM refresh.
    try { $prevDisplayAlerts = $app.DisplayAlerts; $hasPrevDisplayAlerts = $true; $app.DisplayAlerts = 0 } catch {}
    try { $prevScreenUpdating = $app.ScreenUpdating; $hasPrevScreenUpdating = $true; $app.ScreenUpdating = $false } catch {}
    try { $prevAutoSecurity = $app.AutomationSecurity; $hasPrevAutoSecurity = $true; $app.AutomationSecurity = 3 } catch {}
    try { $prevUpdateLinks = $app.Options.UpdateLinksAtOpen; $hasPrevUpdateLinks = $true; $app.Options.UpdateLinksAtOpen = $false } catch {}

    try {
        Emit-Stage 'open_read_only'
        $missing = [Type]::Missing
        try {
            # ConfirmConversions=$false, ReadOnly=$true, AddToRecentFiles=$false, Visible=$false, OpenAndRepair=$false, NoEncodingDialog=$true
            $doc = $app.Documents.Open($inputPath, $false, $true, $false, $missing, $missing,
                                       $missing, $missing, $missing, $missing, $missing, $false,
                                       $false, $missing, $true)
        } catch {
            if ($null -ne $doc) { throw }
            try {
                $doc = $app.Documents.Open($inputPath, $false, $true, $false, $missing, $missing,
                                           $missing, $missing, $missing, $missing, $missing, $false)
            } catch {
                if ($null -ne $doc) { throw }
                $doc = $app.Documents.Open($inputPath, $false, $true, $false)
            }
        }
        if (-not $doc.ReadOnly) { throw 'WPS did not open the source read-only' }

        Emit-Stage 'update_toc'
        foreach ($toc in $doc.TablesOfContents) { $toc.Update() }
        Emit-Stage 'repaginate_1'
        $doc.Repaginate()

        Emit-Stage 'update_fields'
        # Temporarily lock interactive/external-link fields (ASK=38, FILLIN=39, LINK=56, EMBED=58, INCLUDEPICTURE=67, INCLUDETEXT=68)
        # so Fields.Update() cannot stall COM waiting on external OLE apps or user input dialogs.
        $riskyFieldTypes = @(38, 39, 56, 58, 67, 68)
        $tempLockedFields = New-Object System.Collections.Generic.List[object]
        try {
            $fieldCount = 0
            try { $fieldCount = [int]$doc.Fields.Count } catch { $fieldCount = 0 }
            if ($fieldCount -gt 0 -and $fieldCount -le 3000) {
                foreach ($fld in $doc.Fields) {
                    try {
                        $ft = [int]$fld.Type
                        if ($riskyFieldTypes -contains $ft -and -not $fld.Locked) {
                            $fld.Locked = $true
                            $tempLockedFields.Add($fld) | Out-Null
                        }
                    } catch {}
                }
            }
            $doc.Fields.Update() | Out-Null
        } finally {
            foreach ($fld in $tempLockedFields) {
                try { $fld.Locked = $false } catch {}
            }
        }

        Emit-Stage 'repaginate_2'
        $doc.Repaginate()
        $pages = $doc.ComputeStatistics(2)

        Emit-Stage 'export_pdf'
        [int]$pdfFormat = 17
        $method = 'ExportAsFixedFormat'
        try { $doc.ExportAsFixedFormat([ref]$pdfPath, [ref]$pdfFormat) }
        catch { $fixedFormatError = $_.Exception.Message }
        if (-not [IO.File]::Exists($pdfPath) -or ([IO.FileInfo]$pdfPath).Length -eq 0) {
            $method = 'SaveAs2 PDF'
            try { $doc.SaveAs2([ref]$pdfPath, [ref]$pdfFormat) }
            catch { throw "Native PDF export failed. ExportAsFixedFormat: $fixedFormatError. SaveAs2: $($_.Exception.Message)" }
        }
        if (-not [IO.File]::Exists($pdfPath) -or ([IO.FileInfo]$pdfPath).Length -eq 0) { throw 'WPS did not write a PDF' }

        Emit-Stage 'save_refreshed_copy'
        [int]$docxFormat = 12
        try { $doc.SaveAs2([ref]$copyPath, [ref]$docxFormat) }
        catch { $doc.SaveAs2([ref]$copyPath) }
        Emit-Stage 'close_without_saving'
    } finally {
        if ($doc) {
            $doc.Close(0)
            $documentClosed = $true
            $doc = $null
        }
    }

    if ((Get-FileHash -LiteralPath $inputPath).Hash.ToLowerInvariant() -ne $sourceHash) {
        throw 'WPS source changed during export'
    }

    Emit-Stage 'copy_proof'
    [IO.File]::Copy($pdfPath, (Join-Path $Folder 'pages.pdf'))
    [IO.File]::Copy($copyPath, (Join-Path $Folder 'refreshed.docx'))
    [ordered]@{
        engine = 'WPS'
        enginePath = [string]$app.Path
        pageCount = $pages
        method = $method
        source_sha256 = $sourceHash
        document_closed_without_saving = $documentClosed
        refresh_order = 'toc-repaginate-fields-repaginate'
    } | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $Folder 'engine.json')
    Emit-Stage 'done'
} catch {
    throw "WPS stage ${script:stage}: $($_.Exception.Message)"
} finally {
    if ($doc) { try { $doc.Close(0) } catch {} }
    if ($app -and -not $ownsProcess) {
        if ($hasPrevUpdateLinks) { try { $app.Options.UpdateLinksAtOpen = $prevUpdateLinks } catch {} }
        if ($hasPrevAutoSecurity) { try { $app.AutomationSecurity = $prevAutoSecurity } catch {} }
        if ($hasPrevScreenUpdating) { try { $app.ScreenUpdating = $prevScreenUpdating } catch {} }
        if ($hasPrevDisplayAlerts) { try { $app.DisplayAlerts = $prevDisplayAlerts } catch {} }
    }
    if ($ownsProcess -and $app) {
        try {
            if ($app.Documents.Count -eq 0) {
                $app.Quit()
            }
        } catch {}
    }
    if ($app) {
        try { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($app) | Out-Null } catch {}
    }
    try {
        if ($scratch -and [IO.Directory]::Exists($scratch)) {
            foreach ($file in @('source.docx', 'pages.pdf', 'refreshed.docx')) {
                $fp = Join-Path $scratch $file
                if ([IO.File]::Exists($fp)) { [IO.File]::Delete($fp) }
            }
            if (-not [IO.Directory]::EnumerateFileSystemEntries($scratch).GetEnumerator().MoveNext()) {
                [IO.Directory]::Delete($scratch)
            }
        }
    } finally {
        if ($locked) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}
