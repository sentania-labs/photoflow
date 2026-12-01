# Installs, launches, upgrades and uninstalls the built PhotoFlow installer on
# a CI runner, and proves the upgrade and uninstall leave app data alone.
#
# Every process this script starts is bounded: it is waited on with a timeout,
# and a process (with its whole tree) that outlives the timeout is killed and
# fails the step with a message that names it. A `finally` also reaps anything
# still running from the install tree, so a failure never leaves an orphan for
# the runner to wait on. Start-Process -Wait is deliberately not used: it waits
# without limit for the process and everything it spawned.
#
# CI only. The installer itself is unchanged; /NOCLOSEAPPLICATIONS and
# /NORESTARTAPPLICATIONS only skip the Restart Manager "close the apps holding
# my files" pass, which has nothing to do on a fresh runner (nothing is
# running) and which coincided with the runner receiving a shutdown signal
# about 13 seconds after the silent install started.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$SetupPath,

    # Per-process bound. A normal install, launch, upgrade or uninstall takes
    # well under 30 seconds on a hosted runner.
    [int]$TimeoutSeconds = 120,

    [string]$LogDirectory = $(if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP })
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$InstallDir = Join-Path $env:LOCALAPPDATA 'Programs\PhotoFlow'
$Installed = Join-Path $InstallDir 'PhotoFlow.exe'
$DataDir = Join-Path $env:LOCALAPPDATA 'PhotoFlow'
$Sentinel = Join-Path $DataDir 'installer-test.txt'
$SetupName = [System.IO.Path]::GetFileNameWithoutExtension($SetupPath)

function Stop-ProcessTree {
    param([int]$ProcessId)
    # taskkill /T walks the child tree; Process.Kill() alone leaves children.
    # A process that already exited makes taskkill complain on stderr, which
    # must not turn into a terminating error here.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & taskkill.exe /PID $ProcessId /T /F 2>&1 | Out-Host } finally { $ErrorActionPreference = $previous }
}

function Show-Log {
    param([string]$LogPath)
    if ($LogPath -and (Test-Path -LiteralPath $LogPath)) {
        Write-Host "---- $LogPath ----"
        Get-Content -LiteralPath $LogPath -Tail 80 | Write-Host
        Write-Host '---- end log ----'
    }
}

function Invoke-Bounded {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string]$Arguments = '',
        [string]$LogPath = ''
    )

    Write-Host "[$(Get-Date -Format 'HH:mm:ss')] $Label"
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FilePath
    $info.Arguments = $Arguments
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $info
    $proc.Start() | Out-Null
    if (-not $proc.WaitForExit($TimeoutSeconds * 1000)) {
        Write-Host "::error::$Label did not finish within $TimeoutSeconds seconds (pid $($proc.Id)); killing its process tree"
        Stop-ProcessTree -ProcessId $proc.Id
        Show-Log -LogPath $LogPath
        throw "$Label timed out after $TimeoutSeconds seconds"
    }
    # The no-argument overload waits for the process's output handling to
    # finish, which also makes ExitCode reliable on Windows PowerShell 5.1.
    $proc.WaitForExit()
    if ($proc.ExitCode -ne 0) {
        Show-Log -LogPath $LogPath
        throw "$Label failed with exit code $($proc.ExitCode)"
    }
}

$silent = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCLOSEAPPLICATIONS /NORESTARTAPPLICATIONS'
$installLog = Join-Path $LogDirectory 'photoflow-install.log'
$upgradeLog = Join-Path $LogDirectory 'photoflow-upgrade.log'
$uninstallLog = Join-Path $LogDirectory 'photoflow-uninstall.log'

try {
    Invoke-Bounded -Label 'Silent install' -FilePath $SetupPath `
        -Arguments "$silent /LOG=`"$installLog`"" -LogPath $installLog
    if (-not (Test-Path -LiteralPath $Installed)) { throw 'Installed executable missing' }

    # The Start menu shortcut must carry the AppUserModelID the running app
    # sets, or the taskbar button is not tied to the shortcut's icon. A .lnk
    # stores that property as UTF-16 text, so a byte search proves it is there.
    $shortcut = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\PhotoFlow\PhotoFlow.lnk'
    if (-not (Test-Path -LiteralPath $shortcut)) { throw "Start menu shortcut missing: $shortcut" }
    $expectedId = ((Select-String -Path (Join-Path $PSScriptRoot 'installer.iss') -Pattern 'AppUserModelID:\s*"([^"]+)"').Matches[0].Groups[1].Value)
    $lnkBytes = [System.IO.File]::ReadAllBytes($shortcut)
    $needle = [System.Text.Encoding]::Unicode.GetBytes($expectedId)
    $found = $false
    for ($i = 0; $i -le $lnkBytes.Length - $needle.Length -and -not $found; $i++) {
        $match = $true
        for ($j = 0; $j -lt $needle.Length; $j++) { if ($lnkBytes[$i + $j] -ne $needle[$j]) { $match = $false; break } }
        $found = $match
    }
    if (-not $found) { throw "Start menu shortcut does not carry AppUserModelID $expectedId" }
    Write-Host "Start menu shortcut carries AppUserModelID $expectedId"

    Invoke-Bounded -Label 'Installed executable --version' -FilePath $Installed -Arguments '--version'

    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    Set-Content -Path $Sentinel -Value 'preserve app data'

    Invoke-Bounded -Label 'Silent upgrade over the existing install' -FilePath $SetupPath `
        -Arguments "$silent /LOG=`"$upgradeLog`"" -LogPath $upgradeLog
    if (-not (Test-Path -LiteralPath $Sentinel)) { throw 'Upgrade removed app data' }

    $uninstaller = Join-Path $InstallDir 'unins000.exe'
    Invoke-Bounded -Label 'Silent uninstall' -FilePath $uninstaller `
        -Arguments "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=`"$uninstallLog`"" -LogPath $uninstallLog
    if (Test-Path -LiteralPath $Installed) { throw 'Uninstall left the executable behind' }
    if (-not (Test-Path -LiteralPath $Sentinel)) { throw 'Uninstall removed app data' }

    Write-Host 'Installer exercise passed: install, launch, upgrade and uninstall.'
}
finally {
    # Reap anything still alive from the setup, the install tree or the
    # uninstaller, so the runner never has an orphan to wait on at job end.
    $leftover = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
            $_.ProcessName -like "$SetupName*" -or $_.ProcessName -like 'unins0*' -or
            $_.ProcessName -eq 'PhotoFlow'
        })
    foreach ($p in $leftover) {
        Write-Host "Reaping leftover process $($p.ProcessName) (pid $($p.Id))"
        Stop-ProcessTree -ProcessId $p.Id
    }
}
