# morning_brief.ps1: Morning review summary generator for KedaiWeb outreach batches
param (
    [string]$Root = "$PSScriptRoot\..\..\data",
    [string]$Date = (Get-Date -Format "yyyy-MM-dd")
)

$ErrorActionPreference = "Stop"

# Resolve relative -Root against PowerShell $PWD before calling .NET [System.IO.File] APIs
$Root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Root)

$outboxDir = Join-Path $Root "outbox"
$targetDateDir = Join-Path $outboxDir $Date
$morningListPath = Join-Path $targetDateDir "morning-list.md"

if (-not (Test-Path $morningListPath)) {
    # Check if there is a most recent valid YYYY-MM-DD outbox directory
    if (Test-Path $outboxDir) {
        $recentDirs = @(
            Get-ChildItem -Path $outboxDir -Directory |
            Where-Object { $_.Name -match '^\d{4}-\d{2}-\d{2}$' -and $_.Name -le $Date } |
            Sort-Object Name -Descending
        )
        foreach ($candDir in $recentDirs) {
            $fallbackPath = Join-Path $candDir.FullName "morning-list.md"
            if (Test-Path $fallbackPath) {
                Write-Host "Notice: No outbox found for date $Date. Using most recent batch at $($candDir.Name)."
                $Date = $candDir.Name
                $morningListPath = $fallbackPath
                $targetDateDir = $candDir.FullName
                break
            }
        }
    }
}

function Split-MarkdownRow {
    param ([string]$Line)
    $trimmed = $Line.Trim()
    if (-not ($trimmed.StartsWith("|") -and $trimmed.EndsWith("|")) -or $trimmed.Length -lt 2) {
        return @()
    }
    $cells = New-Object System.Collections.Generic.List[string]
    $sb = New-Object System.Text.StringBuilder
    $i = 1
    $end = $trimmed.Length - 1
    while ($i -lt $end) {
        $ch = $trimmed[$i]
        if ($ch -eq '\' -and ($i + 1) -lt $end) {
            $next = $trimmed[$i + 1]
            if ($next -eq '|' -or $next -eq '\') {
                [void]$sb.Append($next)
                $i += 2
                continue
            }
        }
        if ($ch -eq '|') {
            $cells.Add($sb.ToString().Trim())
            $sb.Length = 0
            $i++
            continue
        }
        [void]$sb.Append($ch)
        $i++
    }
    $cells.Add($sb.ToString().Trim())
    return ,$cells.ToArray()
}

if (-not (Test-Path $morningListPath)) {
    Write-Host "No morning-list.md found in $outboxDir for $Date or earlier dates."
    Write-Host "Run scheduled_harvest.ps1 or leads_run.py to generate today's batch."
    exit 1
}

$rawText = Get-Content -Path $morningListPath -Raw -Encoding UTF8

Write-Host "============================================================"
Write-Host "             KEDAIWEB DAILY MORNING BRIEF                   "
Write-Host "============================================================"
Write-Host "Outbox Location: $targetDateDir"
Write-Host "Morning List:    $morningListPath"
Write-Host ""

$batchLines = $rawText -split "`r?`n"
$inSkippedSection = $false
$batchCount = 0
$skippedCount = 0

Write-Host "--- Pending Drafts for Approval ---"
foreach ($line in $batchLines) {
    if ($line -match "^## Skipped") {
        $inSkippedSection = $true
        Write-Host ""
        Write-Host "--- Skipped Leads ---"
        continue
    }

    $cells = Split-MarkdownRow $line
    if (-not $inSkippedSection) {
        if ($cells.Count -eq 7 -and $cells[0] -match "^[0-9]+$" -and $cells[3] -match "^[0-9]+$" -and $cells[6] -match "^[a-f0-9]+$") {
            $batchCount++
            $num = $cells[0]
            $company = $cells[1]
            $to = $cells[2]
            $score = $cells[3]
            $why = $cells[4]
            $hash = $cells[6]
            Write-Host "[$num] $company | To: $to | Score: $score | Hash: $hash"
            Write-Host "    Reason: $why"
        }
    } else {
        if ($cells.Count -eq 2) {
            $col1 = $cells[0]
            $col2 = $cells[1]
            if ($col1 -ne "Company" -and $col1 -notmatch "^---") {
                $skippedCount++
                Write-Host "[$skippedCount] $col1 : $col2"
            }
        }
    }
}

Write-Host ""
Write-Host "Summary: $batchCount drafts pending approval, $skippedCount leads skipped."
Write-Host "Approval is not done in this file. Review the drafts above, then tell the coordinator which items to approve; the approval record is written by the outreach approval function and is bound to the sender, each recipient and the exact draft text. Nothing is sent from this project."
Write-Host "============================================================"

# Write summary to disk
$summaryFile = Join-Path $Root "morning-summary.txt"
$summaryContent = @"
KedaiWeb Morning Brief ($Date)
Target Directory: $targetDateDir
Drafts In Batch:  $batchCount
Leads Skipped:    $skippedCount
Status: Awaiting human operator approval in morning-list.md
"@

[System.IO.File]::WriteAllText($summaryFile, $summaryContent, [System.Text.Encoding]::UTF8)
Write-Host "Written brief summary to $summaryFile"
