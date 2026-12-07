param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$VcpArguments = @('demo')
)
$ErrorActionPreference = 'Stop'
$bundledPython = 'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe'
$pythonCommand = Get-Command python -ErrorAction SilentlyContinue
$candidates = @($bundledPython)
if ($pythonCommand) { $candidates += $pythonCommand.Source }
$selectedPython = $null
foreach ($candidate in $candidates) {
    if (Test-Path -LiteralPath $candidate) {
        try {
            & $candidate -c 'import sys; assert sys.version_info >= (3, 10)' 2>$null
            if ($LASTEXITCODE -eq 0) { $selectedPython = $candidate; break }
        } catch { }
    }
}
if (-not $selectedPython) { throw '需要 Python 3.10+。安装后可运行 python -m vcp demo。' }
Push-Location -LiteralPath $PSScriptRoot
try {
    if ($VcpArguments.Count -eq 1 -and $VcpArguments[0] -eq 'install-data') {
        & $selectedPython -X utf8 -m pip install --target (Join-Path $PSScriptRoot '.deps') -r requirements-data.txt
    } elseif ($VcpArguments.Count -eq 1 -and $VcpArguments[0] -eq 'test') {
        & $selectedPython -X utf8 -m unittest discover -s tests -v
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'audit-c1-volume') {
        $volumeAuditArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c1_volume_audit @volumeAuditArguments
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'compare-c2-volume') {
        $basisArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c2_volume_basis @basisArguments
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'review-c2') {
        $reviewArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c2_daily_review @reviewArguments
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'update-c2') {
        $updateArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c2_update @updateArguments
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'compare-c2-days') {
        $changesArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c2_changes @changesArguments
    } elseif ($VcpArguments.Count -gt 0 -and $VcpArguments[0] -eq 'c2-rules') {
        $ruleArguments = @($VcpArguments | Select-Object -Skip 1)
        & $selectedPython -X utf8 -m experiments.c2_rule_lock @ruleArguments
    } else {
        & $selectedPython -X utf8 -m vcp @VcpArguments
    }
    $resultCode = $LASTEXITCODE
} finally { Pop-Location }
exit $resultCode
