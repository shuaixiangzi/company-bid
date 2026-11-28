import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_word_pdf.ps1"


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_office_and_pdf_identity_rules_without_activating_office(tmp_path):
    (tmp_path / "wps.exe").touch()
    env = dict(os.environ, COMPANY_BID_OFFICE_SCRIPT=str(SCRIPT), COMPANY_BID_OFFICE_TEST_PATH=str(tmp_path))
    probe = r"""
    $ErrorActionPreference = 'Stop'
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($env:COMPANY_BID_OFFICE_SCRIPT, [ref]$null, [ref]$null)
    foreach ($node in $ast.FindAll({param($item) $item -is [System.Management.Automation.Language.FunctionDefinitionAst]}, $false)) {
        . ([ScriptBlock]::Create($node.Extent.Text))
    }
    $word = [IO.Path]::Combine($env:COMPANY_BID_OFFICE_TEST_PATH, 'WINWORD.EXE')
    $wps = [IO.Path]::Combine($env:COMPANY_BID_OFFICE_TEST_PATH, 'wps.exe')
    $results = [ordered]@{
        genuine_word = Get-OfficeExecutableEngine $word 'Microsoft Corporation' 'Microsoft Office 365'
        genuine_wps = Get-OfficeExecutableEngine $wps 'Zhuhai Kingsoft Office Software Co.,Ltd' 'WPS Office'
        filename_only = Get-OfficeExecutableEngine $word '' ''
        fake_word = Get-OfficeExecutableEngine $word 'Other Corporation' 'Microsoft Word'
        relative_executable = Get-OfficeExecutableEngine 'wps.exe' 'Kingsoft' 'WPS Office'
        wps_pdf = Get-PdfMetadataEngine ('WPS ' + [char]0x6587 + [char]0x5B57) ''
        word_pdf = Get-PdfMetadataEngine ('Microsoft' + [char]0x00ae + ' Word for Microsoft 365') ''
        conflict_pdf = Get-PdfMetadataEngine 'WPS Office' 'Microsoft Word'
        unknown_pdf = Get-PdfMetadataEngine '' 'Microsoft Print to PDF'
    }
    function Get-OfficeExecutableIdentity([string]$path) {
        return [ordered]@{ engine = 'WPS'; path = $path; company = 'Kingsoft'; product = 'WPS Office' }
    }
    $instance = [PSCustomObject]@{ Name = 'Microsoft Word'; Path = $env:COMPANY_BID_OFFICE_TEST_PATH; Hwnd = $null }
    $results.misleading_rot = (Get-OfficeApplicationIdentity $instance).engine
    $results.name_only = (Get-OfficeApplicationIdentity ([PSCustomObject]@{ Name = 'Microsoft Word' })).engine
    $results | ConvertTo-Json -Compress
    """
    completed = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", probe],
        env=env, capture_output=True, text=True, check=True, timeout=15,
    )
    assert json.loads(completed.stdout) == {
        "genuine_word": "Word", "genuine_wps": "WPS", "filename_only": "unknown",
        "fake_word": "unknown", "relative_executable": "unknown", "wps_pdf": "WPS",
        "word_pdf": "Word", "conflict_pdf": "conflict", "unknown_pdf": "unknown",
        "misleading_rot": "WPS", "name_only": "unknown",
    }
