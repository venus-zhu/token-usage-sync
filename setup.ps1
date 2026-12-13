<#
Token usage two-machine sync - one-shot setup.

Usage (PowerShell):
  powershell -ExecutionPolicy Bypass -File .\setup.ps1
  powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Machine PC_A -Time 23:50
  powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipTask

What it does:
  1. make sure the repo exists inside the package folder
  2. set TOKEN_SYNC_MACHINE (and TOKEN_PKG when needed) for the current user
  3. detect a usable Python
  4. run one sync now
  5. register a daily scheduled task at 23:50
#>
param(
    [string]$Pkg = "",
    [string]$RepoUrl = "https://github.com/venus-zhu/token-usage-sync.git",
    [string]$Machine = "PC_A",
    [string]$Time = "23:50",
    [string]$Python = "",
    [switch]$SkipTask
)

$ErrorActionPreference = "Stop"

function Info($m) { Write-Host "[sync] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[warn] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[fail] $m" -ForegroundColor Red }

# ---------- 0. sanity ----------
if ($Machine -ne "PC_A" -and $Machine -ne "PC_B") {
    Fail "Machine must be PC_A or PC_B"
    exit 1
}

if ([string]::IsNullOrWhiteSpace($Pkg)) {
    $Pkg = Split-Path -Parent $PSScriptRoot
}
if (-not (Test-Path $Pkg)) {
    Fail "Package folder not found: $Pkg"
    exit 1
}
$Pkg = (Resolve-Path $Pkg).Path
Info "package : $Pkg"
Info "machine : $Machine"

$syncDir = Join-Path $Pkg "token-usage-sync"
$syncPy = Join-Path $syncDir "sync_github.py"
$checkPy = Join-Path $syncDir "check_sync.py"

# ---------- 1. repository ----------
if (Test-Path (Join-Path $syncDir ".git")) {
    Info "1/5 repo already present, skipping clone"
} elseif (Test-Path $syncDir) {
    Info "1/5 folder exists without .git, attaching to remote"
    Push-Location $syncDir
    git init | Out-Null
    $existing = git remote
    if ($existing -contains "origin") { git remote remove origin | Out-Null }
    git remote add origin $RepoUrl
    git fetch origin main
    git checkout -B main origin/main
    Pop-Location
} else {
    Info "1/5 cloning repo"
    git clone $RepoUrl $syncDir
}
if (-not (Test-Path $syncPy)) {
    Fail "sync_github.py missing after clone: $syncPy"
    exit 1
}

# git identity (repo local, only if unset)
Push-Location $syncDir
$uname = git config user.name
if ([string]::IsNullOrWhiteSpace($uname)) {
    git config user.name "venus-zhu"
    git config user.email "127757315+venus-zhu@users.noreply.github.com"
    Info "git identity set for this repo"
}
Pop-Location

# ---------- 2. environment ----------
Info "2/5 setting user environment variables"
[Environment]::SetEnvironmentVariable("TOKEN_SYNC_MACHINE", $Machine, "User")
$env:TOKEN_SYNC_MACHINE = $Machine
Write-Host "      TOKEN_SYNC_MACHINE=$Machine"

if ($Pkg.TrimEnd('\') -ne "D:\token-monitor") {
    [Environment]::SetEnvironmentVariable("TOKEN_PKG", $Pkg, "User")
    $env:TOKEN_PKG = $Pkg
    Write-Host "      TOKEN_PKG=$Pkg"
}

# ---------- 3. python ----------
Info "3/5 detecting python"
$pyExe = ""
if (-not [string]::IsNullOrWhiteSpace($Python)) {
    $pyExe = $Python
} else {
    $candidates = @("py -V:3.14", "py -V:3.13", "py -V:3.12", "py -3", "python")
    foreach ($c in $candidates) {
        try {
            $out = & cmd /c "$c -c `"import sys;print(sys.executable)`"" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $pyExe = ($out | Select-Object -First 1).Trim()
                break
            }
        } catch { }
    }
}
if ([string]::IsNullOrWhiteSpace($pyExe) -or -not (Test-Path $pyExe)) {
    Fail "No usable python found. Install Python 3.8+ (or pass -Python C:\path\python.exe)"
    exit 1
}
Info "      python: $pyExe"

# ---------- 4. first sync ----------
Info "4/5 running first sync (a credential window may appear once)"
& $pyExe $syncPy
if ($LASTEXITCODE -ne 0) {
    Warn "first sync exited with code $LASTEXITCODE, check messages above"
}

# ---------- 5. scheduled task ----------
if ($SkipTask) {
    Info "5/5 skipped scheduled task (-SkipTask)"
} else {
    Info "5/5 registering daily task 'TokenUsageSync' at $Time"
    $arg = '"' + $syncPy + '"'
    try {
        $action = New-ScheduledTaskAction -Execute $pyExe -Argument $arg -WorkingDirectory $Pkg
        $trigger = New-ScheduledTaskTrigger -Daily -At $Time
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName "TokenUsageSync" -Action $action -Trigger $trigger -Settings $settings -Description "Two-machine token usage ledger sync" -Force | Out-Null
        Info "      task registered, run now with: Start-ScheduledTask -TaskName TokenUsageSync"
    } catch {
        Warn "could not register task automatically: $($_.Exception.Message)"
        Warn "register manually as admin:"
        Write-Host ('  schtasks /Create /TN "TokenUsageSync" /SC DAILY /ST ' + $Time + ' /TR "\"' + $pyExe + '\" \"' + $syncPy + '\"" /F')
    }
}

# ---------- summary ----------
Write-Host ""
Info "done. self-check:"
& $pyExe $checkPy
Write-Host ""
Info "open a NEW terminal for env vars to take effect in other windows."
