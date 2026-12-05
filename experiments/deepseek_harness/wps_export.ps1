param(
    [Parameter(Mandatory=$true, ParameterSetName='Export')][string]$Folder,
    [Parameter(Mandatory=$true, ParameterSetName='Probe')][switch]$Probe
)
$ErrorActionPreference = 'Stop'

if ($Probe) {
    $probeApp = $null
    try {
        $probeApp = New-Object -ComObject KWPS.Application
        if ([string]$probeApp.Path -notmatch 'wps') { throw 'Unexpected Writer COM application' }
    } finally {
        # COM may hand back a user's existing instance. Do not call Quit or touch documents.
        if ($probeApp) { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($probeApp) | Out-Null }
    }
    return
}

$scratch = $null
$doc = $null
$app = $null
$ownsProcess = $false
$documentClosed = $false
$locked = $false
$mutex = [Threading.Mutex]::new($false, 'Local\CompanyBidDeepSeekWpsPreview')
$stage = 'wait_for_preview_slot'
try {
    try { $locked = $mutex.WaitOne([TimeSpan]::FromSeconds(30)) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Another automated WPS preview is running' }

    $stage = 'prepare_short_paths'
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

    $stage = 'connect_to_wps'
    $existingProcessIds = @(Get-Process -Name wps -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $app = New-Object -ComObject KWPS.Application
    $canOwnProcess = $existingProcessIds.Count -eq 0 -and $app.Documents.Count -eq 0

    try {
        $stage = 'open_read_only'
        $missing = [Type]::Missing
        try {
            # Visible is the twelfth Open argument. Do not change application-wide settings.
            $doc = $app.Documents.Open($inputPath, $false, $true, $false, $missing, $missing,
                                       $missing, $missing, $missing, $missing, $missing, $false)
        } catch {
            if ($null -ne $doc) { throw }
            $doc = $app.Documents.Open($inputPath, $false, $true, $false)
        }
        if (-not $doc.ReadOnly) { throw 'WPS did not open the source read-only' }
        if ($canOwnProcess) {
            try {
                if (-not ('BidPreviewWindow' -as [type])) {
                    Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class BidPreviewWindow {
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
}
'@
                }
                [uint32]$windowProcessId = 0
                $handle = [IntPtr]::new([long]$doc.ActiveWindow.Hwnd)
                [BidPreviewWindow]::GetWindowThreadProcessId($handle, [ref]$windowProcessId) | Out-Null
                $owner = Get-Process -Id $windowProcessId -ErrorAction SilentlyContinue
                $ownsProcess = $owner.ProcessName -eq 'wps' -and $windowProcessId -notin $existingProcessIds
            } catch {}
        }
        $stage = 'update_fields'
        foreach ($toc in $doc.TablesOfContents) { $toc.Update() }
        $doc.Repaginate()
        $doc.Fields.Update() | Out-Null
        $doc.Repaginate()
        $pages = $doc.ComputeStatistics(2)

        $stage = 'export_pdf'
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

        $stage = 'save_refreshed_copy'
        $doc.SaveAs2([ref]$copyPath)
        $stage = 'close_without_saving'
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

    $stage = 'copy_proof'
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
} catch {
    throw "WPS stage ${stage}: $($_.Exception.Message)"
} finally {
    if ($doc) { try { $doc.Close(0) } catch {} }
    if ($ownsProcess) {
        try {
            if ($app.Documents.Count -eq 0 -and $app.Windows.Count -eq 0) {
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
                [IO.File]::Delete((Join-Path $scratch $file))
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
