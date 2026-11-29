<#
.SYNOPSIS
    Resilient hotspot-safe wrapper for Termux-to-Google Drive Parquet incremental sync.
.DESCRIPTION
    Performs a non-blocking 3-second TCP handshake to Termux (10.234.123.210:8022).
    If unreachable (e.g. laptop offline or not connected to phone hotspot), exits cleanly with code 0.
    If reachable, executes `uv run python scripts/sync_termux_to_drive.py` with structured logging.
#>

[CmdletBinding()]
param(
    [string]$TermuxHost = "10.234.123.210",
    [int]$TermuxPort = 8022,
    [int]$TimeoutMs = 3000
)

$ErrorActionPreference = "Continue"

$repoRoot = (Resolve-Path "$PSScriptRoot\..").Path
Set-Location -Path $repoRoot

$logDir = Join-Path $repoRoot "logs"
if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$logPath = Join-Path $logDir "windows_sync.log"

$nowStr = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")

# 1. Fast TCP connection check (Hotspot-safe)
$tcpClient = New-Object System.Net.Sockets.TcpClient
$asyncConnect = $tcpClient.ConnectAsync($TermuxHost, $TermuxPort)
$connected = $asyncConnect.Wait($TimeoutMs)

if (-not $connected -or -not $tcpClient.Connected) {
    $tcpClient.Close()
    $msg = "[$nowStr] [SKIP] Termux (${TermuxHost}:${TermuxPort}) unreachable (laptop offline or away from hotspot). Exiting cleanly."
    Write-Host $msg
    Add-Content -Path $logPath -Value $msg
    exit 0
}
$tcpClient.Close()

$msg = "[$nowStr] [START] Termux (${TermuxHost}:${TermuxPort}) reachable. Starting incremental sync..."
Write-Host $msg
Add-Content -Path $logPath -Value $msg

# 2. Execute incremental sync via uv
try {
    $syncScript = Join-Path $repoRoot "scripts\sync_termux_to_drive.py"
    $processOutput = & uv run python $syncScript 2>&1
    
    $endStr = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $logEntry = "[$endStr] [RESULT] ExitCode: $LASTEXITCODE`n$processOutput`n----------------------------------------"
    Write-Host $logEntry
    Add-Content -Path $logPath -Value $logEntry
    exit $LASTEXITCODE
}
catch {
    $errStr = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $errMsg = "[$errStr] [ERROR] Exception executing sync: $_"
    Write-Error $errMsg
    Add-Content -Path $logPath -Value $errMsg
    exit 1
}
