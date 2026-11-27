# scheduled_harvest.ps1: Nightly automated leads harvesting daemon for KedaiWeb
# Default behavior runs --hiredly only unless -Fixture or -Apollo is supplied.
# -Apollo is strictly explicit opt-in so unattended nightly runs never scrape an interactive Chrome CDP session by accident.
param (
    [string]$Root = "$PSScriptRoot\..\..\data",
    [switch]$Hiredly,
    [switch]$Apollo,
    [int]$ApolloPort = 9222,
    [int]$ApolloMax = 25,
    [switch]$LiveEnrich,
    [string]$Fixture = "",
    [string]$Pages = "",
    [string]$SignOff = "KedaiWeb",
    [int]$MinBattery = 20,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# Resolve relative paths against PowerShell $PWD before calling .NET [System.IO.File] APIs
$Root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Root)
if ($Fixture) {
    $Fixture = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Fixture)
}
if ($Pages) {
    $Pages = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Pages)
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoDir = Split-Path -Parent $scriptDir
$buildDir = Join-Path $repoDir "lead_pipeline"
$leadsRunPy = Join-Path $buildDir "leads_run.py"

$logsDir = Join-Path $Root "logs"
if (-not (Test-Path $logsDir)) {
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
}

$dateStamp = Get-Date -Format "yyyyMMdd"
$logFile = Join-Path $logsDir "harvest-$dateStamp.log"

function Write-HarvestLog {
    param ([string]$Message)
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $line = "[$ts] $Message"
    Write-Host $line
    [System.IO.File]::AppendAllText($logFile, "$line`r`n", [System.Text.Encoding]::UTF8)
}

Write-HarvestLog "Starting scheduled leads harvesting daemon"

# 1. Battery and Power Safety Check
try {
    $battery = Get-CimInstance -ClassName Win32_Battery -ErrorAction SilentlyContinue
    $wmiPower = Get-CimInstance -ClassName BatteryStatus -Namespace root\wmi -ErrorAction SilentlyContinue
    if ($battery) {
        $percent = $battery.EstimatedChargeRemaining
        $powerOnline = if ($wmiPower) { $wmiPower.PowerOnline } else { $true }
        Write-HarvestLog "Power status: Battery at $percent%, AC power online: $powerOnline"
        if ((-not $powerOnline) -and ($percent -lt $MinBattery)) {
            Write-HarvestLog "ABORT: Battery level below $MinBattery% on DC power. Halting run to preserve machine."
            exit 0
        }
    }
} catch {
    Write-HarvestLog "Battery status query skipped: $($_.Exception.Message)"
}

# 2. File Lock Acquisition
$lockFile = Join-Path $Root ".harvest.lock"
$lockStream = $null
try {
    $lockStream = [System.IO.File]::Open($lockFile, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
} catch {
    Write-HarvestLog "ABORT: Another harvest daemon process holds the lock ($lockFile). Exiting."
    exit 2
}

try {
    # 3. Construct and Execute leads_run.py
    $pyArgs = @($leadsRunPy, "--root", $Root, "--sign-off", $SignOff)
    if ($Fixture) {
        $pyArgs += @("--fixture", $Fixture)
    }
    if ($Hiredly -or ((-not $Fixture) -and (-not $Apollo))) {
        $pyArgs += "--hiredly"
    }
    if ($Apollo) {
        $pyArgs += @(
            "--apollo",
            "--apollo-port", [string]$ApolloPort,
            "--apollo-max", [string]$ApolloMax
        )
    }
    if ($Pages) {
        $pyArgs += @("--pages", $Pages)
    } elseif ($LiveEnrich) {
        $pyArgs += "--live-enrich"
    }

    function Format-Win32Arg {
        param ([AllowEmptyString()][string]$Value)
        if ($null -eq $Value -or $Value.Length -eq 0) {
            return '""'
        }
        if ($Value -notmatch '[\s"]') {
            return $Value
        }
        $escaped = [System.Text.RegularExpressions.Regex]::Replace($Value, '(\\*)"', '$1$1\"')
        $escaped = [System.Text.RegularExpressions.Regex]::Replace($escaped, '(\\*)$', '$1$1')
        return '"' + $escaped + '"'
    }

    $argLine = ($pyArgs | ForEach-Object { Format-Win32Arg $_ }) -join ' '
    if ($DryRun) {
        Write-HarvestLog "DRY RUN python arguments: $argLine"
        exit 0
    }

    $pythonExe = (Get-Command "python" -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    Write-HarvestLog "Executing python command: $pythonExe $argLine"

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $pythonExe
    $psi.Arguments = $argLine
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    $proc.WaitForExit()
    $stdoutText = $stdoutTask.GetAwaiter().GetResult()
    $stderrText = $stderrTask.GetAwaiter().GetResult()
    $exitCode = $proc.ExitCode
    $proc.Dispose()

    foreach ($outLine in ($stdoutText -split "`r?`n")) {
        $trimmed = $outLine.Trim()
        if ($trimmed) {
            Write-HarvestLog "STDOUT: $trimmed"
        }
    }
    foreach ($errLine in ($stderrText -split "`r?`n")) {
        $trimmed = $errLine.Trim()
        if ($trimmed) {
            Write-HarvestLog "STDERR: $trimmed"
        }
    }

    Write-HarvestLog "Pipeline finished with exit code: $exitCode"
    exit $exitCode
} finally {
    if ($lockStream) {
        $lockStream.Close()
        $lockStream.Dispose()
    }
    if (Test-Path $lockFile) {
        Remove-Item -Path $lockFile -Force -ErrorAction SilentlyContinue
    }
    Write-HarvestLog "Harvest daemon run completed and lock released"
}
