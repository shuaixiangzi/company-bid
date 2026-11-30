param(
    [Parameter(Mandatory = $true)][string]$InputPath,
    [Parameter(Mandatory = $true)][string]$OutputPath,
    [ValidateSet('Word', 'WPS')][string]$Engine = 'Word',
    [string]$RefreshCopyPath
)
$ErrorActionPreference = 'Stop'
$sourcePath = (Resolve-Path -LiteralPath $InputPath).Path
$targetPath = [IO.Path]::GetFullPath($OutputPath)
$refreshCopyPath = if ($RefreshCopyPath) { [IO.Path]::GetFullPath($RefreshCopyPath) } else { $null }
if ($refreshCopyPath -and [IO.File]::Exists($refreshCopyPath)) { throw 'Refresh copy already exists' }
if ([IO.File]::Exists($targetPath)) { throw 'QA output already exists' }
if ([IO.File]::Exists($targetPath + '.com-safety.json')) { throw 'QA safety evidence already exists' }
if ([IO.Path]::GetExtension($sourcePath) -ne '.docx') { throw 'DOCX input required' }
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($targetPath)) | Out-Null
$wordInstance = $null
$openedDocument = $null
$documents = $null
$falseValue = $false
$trueValue = $true
$noSave = 0
$pdfFormat = 17
$missingValue = [Type]::Missing
$startedAt = [DateTime]::UtcNow
# CoCreateInstance is allowed to return a shared WPS instance. Process and ROT
# observations are deliberately conservative: an existing office process always
# forbids Quit, even when it is not registered in the running object table.
$existingOfficeProcesses = @(Get-Process -Name 'wps', 'winword' -ErrorAction SilentlyContinue)
$existingOfficeProcessIds = @($existingOfficeProcesses | ForEach-Object { $_.Id })
$attachedToRunningObject = $false
$ownedApplicationProcess = $null
$initialDocumentCount = $null
$openedByThisCall = $false
$documentOpenVerified = $false
$documentClosedWithoutSaving = $false
$applicationQuit = $false
$exportCompleted = $false
$remainingDocumentCount = $null
$initialDocumentsStillOpen = $null
$applicationIdentity = $null
$pdfIdentity = $null
$failure = $null
$stage = 'activate_application'

function Get-QaFileHash([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '').ToLowerInvariant()
    } finally {
        $algorithm.Dispose()
        $stream.Dispose()
    }
}
$inputHashBefore = Get-QaFileHash $sourcePath

function Get-DocumentIdentities($collection) {
    $identities = @()
    for ($index = 1; $index -le $collection.Count; $index++) {
        $item = $null
        try {
            $item = $collection.Item($index)
            # Do not publish user document names. The paths are used only to
            # reject a document that was already open before this invocation.
            $identities += [string]$item.FullName
        } finally {
            if ($null -ne $item) {
                [Runtime.InteropServices.Marshal]::ReleaseComObject($item) | Out-Null
            }
        }
    }
    return $identities
}

function Get-ComIdentity($value) {
    $pointer = [Runtime.InteropServices.Marshal]::GetIUnknownForObject($value)
    try { return $pointer.ToInt64().ToString('X') }
    finally { [Runtime.InteropServices.Marshal]::Release($pointer) | Out-Null }
}

function Get-DocumentObjectIdentities($collection) {
    $identities = @()
    for ($index = 1; $index -le $collection.Count; $index++) {
        $item = $null
        try {
            $item = $collection.Item($index)
            $identities += Get-ComIdentity $item
        } finally {
            if ($null -ne $item) { [Runtime.InteropServices.Marshal]::ReleaseComObject($item) | Out-Null }
        }
    }
    return $identities
}

function Get-OfficeExecutableEngine([string]$path, [string]$company, [string]$product) {
    if (-not [IO.Path]::IsPathRooted($path)) { return 'unknown' }
    $executable = [IO.Path]::GetFileName($path)
    if ($executable -ieq 'WINWORD.EXE' -and $company -match '^Microsoft\b' -and
            $product -match '^Microsoft(?:[\u00ae\u2122]|\s)+(?:Office|Word|365)\b') {
        return 'Word'
    }
    if ($executable -ieq 'wps.exe' -and $company -match 'Kingsoft|WPS' -and $product -match 'Kingsoft|WPS') {
        return 'WPS'
    }
    return 'unknown'
}

function Get-OfficeExecutableIdentity([string]$path) {
    $file = Get-Item -LiteralPath $path -ErrorAction Stop
    $version = $file.VersionInfo
    return [ordered]@{
        engine = Get-OfficeExecutableEngine $file.FullName $version.CompanyName $version.ProductName
        path = $file.FullName
        company = $version.CompanyName
        product = $version.ProductName
    }
}

function Get-OfficeApplicationIdentity($application) {
    $name = $null
    $directory = $null
    $window = 0
    try { $name = [string]$application.Name } catch {}
    try { $directory = [string]$application.Path } catch {}
    try { $window = [IntPtr]$application.Hwnd } catch {}
    $identity = [ordered]@{
        engine = 'unknown'
        application_name = $name
        application_path = $directory
        evidence = 'no_verified_executable'
        window_process_id = $null
        executable = $null
    }
    if ($window -ne 0) {
        try {
            if (-not ('QaOfficeProcess' -as [type])) {
                Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class QaOfficeProcess {
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
}
'@
            }
            [uint32]$windowProcessId = 0
            [QaOfficeProcess]::GetWindowThreadProcessId($window, [ref]$windowProcessId) | Out-Null
            if ($windowProcessId -ne 0) {
                $process = Get-Process -Id $windowProcessId -ErrorAction Stop
                if ($process.Path) {
                    $identity.window_process_id = $windowProcessId
                    $identity.executable = Get-OfficeExecutableIdentity $process.Path
                    $identity.engine = $identity.executable.engine
                    $identity.evidence = 'com_window_process'
                    return $identity
                }
            }
        } catch {
            # Some COM servers expose no usable application window when hidden.
        }
    }
    if ($directory -and [IO.Path]::IsPathRooted($directory)) {
        $candidates = @('WINWORD.EXE', 'wps.exe' | ForEach-Object {
            $exe = Join-Path $directory $_
            if ([IO.File]::Exists($exe)) { Get-OfficeExecutableIdentity $exe }
        })
        if ($candidates.Count -eq 1) {
            $identity.executable = $candidates[0]
            $identity.engine = $identity.executable.engine
            $identity.evidence = 'com_application_path'
        } elseif ($candidates.Count -gt 1) {
            $identity.evidence = 'ambiguous_application_path'
        }
    }
    return $identity
}

function Get-PdfMetadataEngine([string]$creator, [string]$producer) {
    $engines = @(@($creator, $producer) | ForEach-Object {
        if ($_ -match '^\s*(?:WPS(?:\b|_)|Kingsoft\b)') { 'WPS' }
        elseif ($_ -match '^\s*Microsoft(?:[\u00ae\u2122]|\s)+(?:Office(?:[\u00ae\u2122]|\s)+)?Word\b') { 'Word' }
    } | Sort-Object -Unique)
    if ($engines.Count -gt 1) { return 'conflict' }
    if ($engines.Count -eq 1) { return $engines[0] }
    return 'unknown'
}

function Get-PdfEngineIdentity([string]$path) {
    $identity = [ordered]@{ engine = 'unknown'; creator = $null; producer = $null; evidence = 'pdfinfo_unavailable' }
    $pdfInfo = Get-Command -Name pdfinfo.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $pdfInfo) { return $identity }
    $process = [Diagnostics.Process]::new()
    $process.StartInfo.FileName = $pdfInfo.Source
    $process.StartInfo.Arguments = '-enc UTF-8 "' + $path + '"'
    $process.StartInfo.UseShellExecute = $false
    $process.StartInfo.CreateNoWindow = $true
    $process.StartInfo.RedirectStandardOutput = $true
    $process.StartInfo.StandardOutputEncoding = [Text.Encoding]::UTF8
    $identity.evidence = 'pdfinfo_error'
    try {
        if ($process.Start()) {
            $metadata = $process.StandardOutput.ReadToEnd()
            $process.WaitForExit()
            if ($process.ExitCode -eq 0) {
                $identity.evidence = 'pdf_info_dictionary'
                $creators = [regex]::Matches($metadata, '(?m)^Creator:[ \t]*([^\r\n]*)')
                $producers = [regex]::Matches($metadata, '(?m)^Producer:[ \t]*([^\r\n]*)')
                if ($creators.Count -gt 1 -or $producers.Count -gt 1) {
                    $identity.evidence = 'ambiguous_pdf_info_dictionary'
                } else {
                    if ($creators.Count -eq 1) { $identity.creator = $creators[0].Groups[1].Value.Trim() }
                    if ($producers.Count -eq 1) { $identity.producer = $producers[0].Groups[1].Value.Trim() }
                    $identity.engine = Get-PdfMetadataEngine $identity.creator $identity.producer
                }
            }
        }
    } catch {
        $identity.evidence = 'pdfinfo_error'
    } finally {
        $process.Dispose()
    }
    return $identity
}

try {
    $programId = if ($Engine -eq 'WPS') { 'KWPS.Application' } else { 'Word.Application' }
    try {
        $wordInstance = [Runtime.InteropServices.Marshal]::GetActiveObject($programId)
        $attachedToRunningObject = $true
    } catch [Runtime.InteropServices.COMException] {
        if ($_.Exception.HResult -ne -2147221021) { throw }
        $wordInstance = New-Object -ComObject $programId
    }
    $stage = 'verify_application_engine'
    $applicationIdentity = Get-OfficeApplicationIdentity $wordInstance
    if ($applicationIdentity.engine -eq 'unknown') { throw 'QA_APPLICATION_ENGINE_UNVERIFIED' }
    if ($applicationIdentity.engine -ne $Engine) { throw 'QA_APPLICATION_ENGINE_MISMATCH' }

    # Never change Application.Visible, DisplayAlerts or AutomationSecurity.
    $stage = 'inspect_documents'
    $documents = $wordInstance.Documents
    $initialDocumentCount = [int]$documents.Count
    $initialDocumentIdentities = @(Get-DocumentIdentities $documents)
    $initialDocumentObjectIdentities = @(Get-DocumentObjectIdentities $documents)
    if (@($initialDocumentIdentities | Where-Object { $_ -ieq $sourcePath }).Count) {
        throw 'QA input is already open; refusing to operate on an existing document'
    }

    # A new process must be positively identified before this helper may Quit.
    # If Hwnd/process ownership cannot be proved, releasing COM is the only
    # application-level cleanup; a possibly shared application stays running.
    if (-not $attachedToRunningObject -and $existingOfficeProcessIds.Count -eq 0 -and $initialDocumentCount -eq 0) {
        try {
            $candidateProcessId = $applicationIdentity.window_process_id
            if ($null -ne $candidateProcessId) {
                $candidateProcess = Get-Process -Id $candidateProcessId
                if ($candidateProcess.ProcessName -in @('wps', 'winword') -and $candidateProcess.StartTime.ToUniversalTime() -ge $startedAt) {
                    $ownedApplicationProcess = $candidateProcessId
                }
            }
        } catch {
            $ownedApplicationProcess = $null
        }
    }

    # Open's twelfth parameter is document-local Visible (confirmed against the
    # installed WPS type library). Do not open visibly then hide the application.
    $stage = 'open_readonly_document'
    $openedDocument = $documents.Open(
        [ref]$sourcePath, [ref]$falseValue, [ref]$trueValue, [ref]$falseValue,
        [ref]$missingValue, [ref]$missingValue, [ref]$missingValue, [ref]$missingValue,
        [ref]$missingValue, [ref]$missingValue, [ref]$missingValue, [ref]$falseValue,
        [ref]$falseValue, [ref]$missingValue, [ref]$trueValue, [ref]$missingValue)
    # Path aliases must not allow Open to return a pre-existing document and
    # accidentally make it eligible for Close. Check actual COM identity too.
    if ((Get-ComIdentity $openedDocument) -in $initialDocumentObjectIdentities) {
        throw 'Office returned an existing document; refusing to change or close it'
    }
    $openedByThisCall = $true
    if (-not $openedDocument.ReadOnly -or [string]$openedDocument.FullName -ine $sourcePath) {
        throw 'Office did not honor the read-only QA open contract'
    }
    $qaWindows = $null
    try {
        $qaWindows = $openedDocument.Windows
        for ($windowIndex = 1; $windowIndex -le $qaWindows.Count; $windowIndex++) {
            $qaWindow = $null
            try {
                $qaWindow = $qaWindows.Item($windowIndex)
                if ($qaWindow.Visible) { throw 'Office did not honor hidden document opening' }
            } finally {
                if ($null -ne $qaWindow) { [Runtime.InteropServices.Marshal]::ReleaseComObject($qaWindow) | Out-Null }
            }
        }
    } finally {
        if ($null -ne $qaWindows) { [Runtime.InteropServices.Marshal]::ReleaseComObject($qaWindows) | Out-Null }
    }
    $documentOpenVerified = $true
    $stage = 'export_pdf'
    $openedDocument.Fields.Update() | Out-Null
    $openedDocument.Repaginate()
    foreach ($tocItem in $openedDocument.TablesOfContents) { $tocItem.Update() }
    if ($refreshCopyPath) {
        $stage = 'save_refreshed_copy'
        try { $openedDocument.SaveAs2([ref]$refreshCopyPath) }
        catch { $openedDocument.SaveAs([ref]$refreshCopyPath) }
        if (-not [IO.File]::Exists($refreshCopyPath)) { throw 'QA_REFRESH_COPY_NOT_CREATED' }
        $openedDocument.Fields.Update() | Out-Null
        $openedDocument.Repaginate()
        foreach ($tocItem in $openedDocument.TablesOfContents) { $tocItem.Update() }
    }
    $stage = 'export_pdf'
    $openedDocument.ExportAsFixedFormat([ref]$targetPath, [ref]$pdfFormat)
    if (-not [IO.File]::Exists($targetPath)) { throw 'QA_PDF_NOT_CREATED' }
    $exportCompleted = $true
    $stage = 'verify_pdf_engine'
    $pdfIdentity = Get-PdfEngineIdentity $targetPath
    if ($pdfIdentity.engine -ne 'unknown' -and $pdfIdentity.engine -ne $Engine) { throw 'QA_PDF_ENGINE_MISMATCH' }
} catch {
    $originalError = $_.Exception.GetBaseException()
    $failure = [ordered]@{
        stage = $stage
        code = if ($_.Exception.Message -match '^QA_[A-Z_]+$') { $_.Exception.Message } else { $originalError.GetType().Name }
        hresult = '{0:X8}' -f $originalError.HResult
    }
    throw
} finally {
    try {
        if ($openedByThisCall -and $null -ne $openedDocument) {
            $openedDocument.Close([ref]$noSave)
            $documentClosedWithoutSaving = $true
        }
    } finally {
        if ($null -ne $openedDocument) {
            [Runtime.InteropServices.Marshal]::ReleaseComObject($openedDocument) | Out-Null
        }
        if ($null -ne $documents) {
            $remainingDocumentCount = [int]$documents.Count
            $remainingIdentities = @(Get-DocumentIdentities $documents)
            $initialDocumentsStillOpen = @($initialDocumentIdentities | Where-Object { $_ -notin $remainingIdentities }).Count -eq 0
            # There is intentionally no ActiveDocument.Close or process kill.
            # Only an owned, newly started application with no other documents
            # can be shut down. Existing office processes categorically forbid it.
            if ($null -ne $ownedApplicationProcess -and $existingOfficeProcessIds.Count -eq 0 -and
                    $documentClosedWithoutSaving -and $documents.Count -eq 0) {
                $wordInstance.Quit([ref]$noSave)
                $applicationQuit = $true
            }
            [Runtime.InteropServices.Marshal]::ReleaseComObject($documents) | Out-Null
        }
        if ($null -ne $wordInstance) {
            [Runtime.InteropServices.Marshal]::ReleaseComObject($wordInstance) | Out-Null
        }
    }
    $inputHashAfter = Get-QaFileHash $sourcePath
    $identityVerification = 'unverified'
    if ($null -ne $failure -and $failure.code -in @('QA_APPLICATION_ENGINE_MISMATCH', 'QA_PDF_ENGINE_MISMATCH')) {
        $identityVerification = 'mismatch'
    } elseif ($null -eq $failure -and $pdfIdentity.engine -eq $Engine) {
        $identityVerification = 'verified'
    }
    [ordered]@{
        engine = if ($null -ne $applicationIdentity) { $applicationIdentity.engine } else { 'unknown' }
        requested_engine = $Engine
        application_identity = $applicationIdentity
        pdf_identity = $pdfIdentity
        engine_verification = $identityVerification
        failure = $failure
        export_completed = $exportCompleted
        existing_office_process_ids = $existingOfficeProcessIds
        attached_to_running_object = $attachedToRunningObject
        initial_document_count = $initialDocumentCount
        remaining_document_count = $remainingDocumentCount
        initial_documents_still_open = $initialDocumentsStillOpen
        initial_office_processes_still_running = @($existingOfficeProcessIds | Where-Object { $null -eq (Get-Process -Id $_ -ErrorAction SilentlyContinue) }).Count -eq 0
        document_opened_readonly_hidden_without_mru = $documentOpenVerified
        document_closed_without_saving = $documentClosedWithoutSaving
        application_global_settings_written = $false
        application_quit = $applicationQuit
        input_sha256_before = $inputHashBefore
        input_sha256_after = $inputHashAfter
        input_unchanged = $inputHashBefore -eq $inputHashAfter
        pdf_sha256 = if ($exportCompleted) { Get-QaFileHash $targetPath } else { $null }
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath ($targetPath + '.com-safety.json') -Encoding UTF8
}
