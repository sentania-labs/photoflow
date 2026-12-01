[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9a-fA-F]{40}$')]
    [string]$ExpectedSha,

    [string]$Repository = $env:GITHUB_REPOSITORY,
    [string]$RunId = $env:GITHUB_RUN_ID,
    [string]$RunAttempt = $env:GITHUB_RUN_ATTEMPT,

    [ValidateSet('Check', 'Release')]
    [string]$Mode = 'Check'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Invoke-CheckedNative {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Program,
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments
    )

    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program failed with exit code $LASTEXITCODE"
    }
}

function Assert-PathExists {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath,
        [Parameter(Mandatory = $true)]
        [string]$Description,
        [switch]$Container
    )

    $PathType = if ($Container) { 'Container' } else { 'Leaf' }
    if (-not (Test-Path -LiteralPath $LiteralPath -PathType $PathType)) {
        throw "$Description is missing: $LiteralPath"
    }
}

$ActualSha = (& git rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "git rev-parse HEAD failed with exit code $LASTEXITCODE"
}
if ($ActualSha -cne $ExpectedSha.ToLowerInvariant()) {
    throw "Source SHA mismatch. Expected $ExpectedSha, checked out $ActualSha"
}

Invoke-CheckedNative -Program 'python' -Arguments @('-m', 'pip', 'install', '.[gui,build,faces]')
Invoke-CheckedNative -Program 'python' -Arguments @('-m', 'PyInstaller', 'photoflow.spec')

$DistRoot = Join-Path (Get-Location) 'dist'
$ExePath = Join-Path $DistRoot 'PhotoFlow.exe'
$OnedirPath = Join-Path $DistRoot 'PhotoFlow'
Assert-PathExists -LiteralPath $ExePath -Description 'PhotoFlow executable'
if (Test-Path -LiteralPath $OnedirPath -PathType Container) {
    throw "Onefile build unexpectedly produced an onedir directory: $OnedirPath"
}

$UnexpectedOutputs = @(Get-ChildItem -LiteralPath $DistRoot -Force | Where-Object {
    -not ($_.Name -ceq 'PhotoFlow.exe' -and -not $_.PSIsContainer)
})
if ($UnexpectedOutputs.Count -ne 0) {
    throw "Expected PhotoFlow.exe to be the single dist output; found: $($UnexpectedOutputs.Name -join ', ')"
}

$ReportPath = [IO.Path]::GetFullPath((Join-Path (Get-Location) 'self-test-report.json'))
if (Test-Path -LiteralPath $ReportPath) {
    Remove-Item -LiteralPath $ReportPath -Force
}

$ProcessInfo = New-Object System.Diagnostics.ProcessStartInfo
$ProcessInfo.FileName = $ExePath
$ProcessInfo.Arguments = "--self-test `"$ReportPath`""
$ProcessInfo.RedirectStandardError = $true
$ProcessInfo.RedirectStandardOutput = $true
$ProcessInfo.UseShellExecute = $false
$ProcessInfo.CreateNoWindow = $true

$Process = New-Object System.Diagnostics.Process
$Process.StartInfo = $ProcessInfo
$Stopwatch = [Diagnostics.Stopwatch]::StartNew()
$Process.Start() | Out-Null

# Begin draining both redirected streams before waiting so a full pipe cannot
# deadlock a healthy child process.
$StdoutTask = $Process.StandardOutput.ReadToEndAsync()
$StderrTask = $Process.StandardError.ReadToEndAsync()
$TimedOut = -not $Process.WaitForExit(120000)
if ($TimedOut) {
    $Process.Kill()
    $Process.WaitForExit()
}
$Stdout = $StdoutTask.Result
$Stderr = $StderrTask.Result
$Stopwatch.Stop()
$DurationMs = $Stopwatch.ElapsedMilliseconds

if ($TimedOut) {
    throw "Self-test timed out after 120 seconds ($DurationMs ms). stdout: $Stdout stderr: $Stderr"
}
if ($Process.ExitCode -ne 0) {
    Write-Host "Self-test stdout:"
    Write-Host $Stdout
    Write-Host "Self-test stderr:"
    Write-Host $Stderr
    if (Test-Path -LiteralPath $ReportPath -PathType Leaf) {
        Write-Host "Self-test report:"
        Get-Content -LiteralPath $ReportPath -Raw | Write-Host
    } else {
        Write-Host "Self-test report was not written: $ReportPath"
    }
    throw "Self-test failed with exit code $($Process.ExitCode) after $DurationMs ms. stdout: $Stdout stderr: $Stderr"
}
Assert-PathExists -LiteralPath $ReportPath -Description 'Self-test JSON report'

$Report = Get-Content -LiteralPath $ReportPath -Raw | ConvertFrom-Json
if ($Report.schema -ne 2) {
    throw "Unexpected self-test schema version: $($Report.schema)"
}
if (-not $Report.ok) {
    throw "Self-test report indicates failure: $($Report.failed -join ', ')"
}
if ($Report.platform_name -cne 'windows') {
    throw "Expected self-test platform_name 'windows', got '$($Report.platform_name)'"
}
$ExpectedChecks = @(
    'qt_import',
    'core_imports',
    'vendored_closure',
    'vendor_root_contained',
    'onefile_layout',
    'licenses_present',
    'config_path_resolved',
    'qapplication',
    'platform_plugin',
    'window_construct',
    'window_render',
    'dashboard_render',
    'needs_review_view',
    'browser_render',
    'browser_preview',
    'browser_filter',
    'browser_inspector',
    'dashboard_variants',
    'browser_correction',
    'dashboard_classify',
    'browser_batch',
    'browser_consolidate',
    'browser_albums',
    'providers_page',
    'people_page',
    'face_runtime',
    'suggestions_page',
    'compare_page'
)
$ActualChecks = @($Report.checks | ForEach-Object { $_.name })
$MissingChecks = @($ExpectedChecks | Where-Object { $_ -notin $ActualChecks })
if ($MissingChecks.Count -ne 0) {
    throw "Self-test report omitted required checks: $($MissingChecks -join ', ')"
}

$ExeSha256 = (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($Mode -ceq 'Release' -and $env:GITHUB_OUTPUT) {
    Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value "exe_sha256=$ExeSha256"
    Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value "self_test_duration_ms=$DurationMs"
}

Write-Output "PhotoFlow.exe SHA-256: $ExeSha256"
Write-Output "Self-test duration: $DurationMs ms"
Write-Output "PhotoFlow onefile artifact built from $ActualSha at $ExePath ($Mode mode)"
