<#
.SYNOPSIS
  Installs the agent's Python environment on Windows: finds Python 3.10+, creates .venv,
  installs requirements, creates .env from .env.example if missing.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Python "C:\Users\me\anaconda3\python.exe"
#>
param([string]$Python = "")
$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
Set-Location $project

function Get-PyVersion([string]$Exe, [string[]]$PyArgs) {
    try {
        $out = & $Exe @PyArgs -c "import sys; print('{}.{}'.format(*sys.version_info[:2]))" 2>$null
    } catch { return $null }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    try { return [version](("$out" -split "\s+")[-1]) } catch { return $null }
}

$choices = @()
if ($Python) { $choices += @{ Exe = $Python; Args = @() } }
$choices += @(
    @{ Exe = "py"; Args = @("-3.13") }, @{ Exe = "py"; Args = @("-3.12") }, @{ Exe = "py"; Args = @("-3.14") },
    @{ Exe = "py"; Args = @("-3.11") }, @{ Exe = "py"; Args = @("-3.10") },
    @{ Exe = "python"; Args = @() }, @{ Exe = "python3"; Args = @() }
)
$py = $null
foreach ($c in $choices) {
    $v = Get-PyVersion $c.Exe $c.Args
    if ($v -and $v -ge [version]"3.10") { $py = $c; Write-Host "Using Python $v ($($c.Exe) $($c.Args -join ' '))" -ForegroundColor Cyan; break }
}
if (-not $py) {
    Write-Host "Python 3.10 or newer not found. Install it:  winget install Python.Python.3.12   (then reopen PowerShell)" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment .venv ..." -ForegroundColor Cyan
    & $py.Exe @($py.Args) -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "could not create .venv" }
}
$vpy = Join-Path $project ".venv\Scripts\python.exe"
Write-Host "Installing packages (1-2 minutes) ..." -ForegroundColor Cyan
& $vpy -m pip install --disable-pip-version-check -q --upgrade pip
& $vpy -m pip install --disable-pip-version-check -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example" -ForegroundColor Green
}
Write-Host ""
Write-Host "Installed. Now edit .env (GEMINI_API_KEY, BOOTSTRAP_ADMIN_PASSWORD, APP_SECRET_KEY):  notepad .env" -ForegroundColor Green
Write-Host "Check:   .venv\Scripts\python cli.py check"
Write-Host "         .venv\Scripts\python cli.py llm-check"
Write-Host "Start:   powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1"
