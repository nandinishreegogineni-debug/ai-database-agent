<#
.SYNOPSIS
  Starts the AI DB Tuning Agent on Windows:
  starts PostgreSQL in WSL (if DB_MODE=wsl in .env), checks Ollama, runs the web server and opens
  the browser. Press Ctrl+C to stop.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1
  powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1 -Port 8080 -NoBrowser
#>
param([int]$Port = 8000, [switch]$NoBrowser)
$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
Set-Location $project

$vpy = Join-Path $project ".venv\Scripts\python.exe"
if (-not (Test-Path $vpy)) {
    Write-Host "Run the installer first:  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1" -ForegroundColor Red
    exit 1
}
$envFile = Join-Path $project ".env"
$settings = @{}
if (Test-Path $envFile) {
    foreach ($l in [IO.File]::ReadAllLines($envFile)) {
        if ($l -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
    }
}

$keepAlive = $null
if ($settings["DB_MODE"] -eq "wsl") {
    Write-Host "Starting PostgreSQL inside WSL ..." -ForegroundColor Cyan
    $d = ""
    if ($settings["WSL_DISTRO"]) { $d = "-d " + $settings["WSL_DISTRO"] + " " }
    # 'sleep infinity' keeps the WSL VM (and PostgreSQL) running while the agent runs
    $keepAlive = Start-Process wsl.exe -ArgumentList ($d + '-u root --exec bash -c "service postgresql start >/dev/null 2>&1; exec sleep infinity"') `
                                       -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 5
}

$ollamaUrl = $settings["OLLAMA_BASE_URL"]
if (-not $ollamaUrl) { $ollamaUrl = "http://localhost:11434" }
try {
    $v = Invoke-RestMethod -Uri ($ollamaUrl.TrimEnd('/') + "/api/version") -TimeoutSec 3
    Write-Host "Ollama $($v.version) is running." -ForegroundColor Green
} catch {
    Write-Host "Ollama is not running - start the Ollama app. Until then the agent answers with Gemini." -ForegroundColor Yellow
}

if (-not $NoBrowser) {
    Start-Job -ScriptBlock { param($p) Start-Sleep -Seconds 6; Start-Process "http://localhost:$p" } -ArgumentList $Port | Out-Null
}
Write-Host "Starting the agent on http://localhost:$Port  (Ctrl+C to stop) ..." -ForegroundColor Cyan
try {
    & $vpy cli.py serve --port $Port
} finally {
    if ($keepAlive -and -not $keepAlive.HasExited) { Stop-Process -Id $keepAlive.Id -ErrorAction SilentlyContinue }
}
