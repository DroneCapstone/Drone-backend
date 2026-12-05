param(
    [switch]$DryRun,
    [switch]$NoBackup
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ScriptPath = Join-Path $RepoRoot "app\shared\database\reset_db_for_defense.py"

# Tự động chọn Python venv khả dụng
$Candidates = @(
    (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
    (Join-Path (Split-Path -Parent (Split-Path -Parent $RepoRoot)) "Drone-backend_29\.venv\Scripts\python.exe")
)
$PythonExe = $null
foreach ($c in $Candidates) {
    if (Test-Path $c) {
        $PythonExe = $c
        break
    }
}
if (-not $PythonExe) {
    $PythonExe = "python"
}

$env:RESET_DB_TIMEOUT_SEC = "120"
$ArgsList = @("-u", $ScriptPath, "--mode", "demo-stabilize")
if (-not $DryRun) {
    $ArgsList += @("--execute", "--yes")
}
if ($NoBackup) {
    $ArgsList += "--no-backup"
}

Write-Host "[clear_demo] Python: $PythonExe" -ForegroundColor Cyan
& $PythonExe @ArgsList
exit $LASTEXITCODE
