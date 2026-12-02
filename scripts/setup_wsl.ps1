<#
.SYNOPSIS
  Database option A (all features): PostgreSQL + HypoPG + pg_stat_statements
  inside WSL (Ubuntu), sample database, read-only agent role. Writes the connection into .env.
  Random passwords are generated on first run and stored in .env (re-runs reuse them).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1
  powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1 -Port 5433      # if 5432 is taken on Windows
  powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1 -Reset          # rebuild the sample DB
#>
param(
    [int]$Port = 5432,
    [string]$Distro = "",
    [string]$AdminPassword = "",
    [string]$AgentPassword = "",
    [int]$Scale = 1,
    [switch]$Reset
)
$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $project ".env"

function Get-EnvValue([string]$Path, [string]$Key) {
    if (Test-Path $Path) {
        foreach ($l in [IO.File]::ReadAllLines($Path)) {
            if ($l -match ("^\s*" + [regex]::Escape($Key) + "=(.*)$")) { return $Matches[1].Trim() }
        }
    }
    return ""
}
function Set-EnvValue([string]$Path, [string]$Key, [string]$Value) {
    $lines = @()
    if (Test-Path $Path) { $lines = @([IO.File]::ReadAllLines($Path)) }
    $found = $false
    $out = foreach ($l in $lines) {
        if ($l -match ("^\s*" + [regex]::Escape($Key) + "=")) { $found = $true; "$Key=$Value" } else { $l }
    }
    $out = @($out)
    if (-not $found) { $out += "$Key=$Value" }
    [IO.File]::WriteAllLines($Path, [string[]]$out)
}
function New-Password([string]$Prefix) { return $Prefix + [guid]::NewGuid().ToString("N").Substring(0, 20) }

# ---- passwords: explicit > existing .env value > new random (never the public defaults)
$publicDefaults = @("", "postgres_admin_pw", "agent_ro_pw_change_me")
if (-not $AdminPassword) { $AdminPassword = Get-EnvValue $envFile "POSTGRES_ADMIN_PASSWORD" }
if ($publicDefaults -contains $AdminPassword) { $AdminPassword = New-Password "pg" }
if (-not $AgentPassword) { $AgentPassword = Get-EnvValue $envFile "AGENT_DB_PASSWORD" }
if ($publicDefaults -contains $AgentPassword) { $AgentPassword = New-Password "ro" }
foreach ($pw in @($AdminPassword, $AgentPassword)) {
    if ($pw -notmatch '^[A-Za-z0-9_.-]{8,}$') {
        Write-Host "Passwords must be at least 8 characters of letters, digits, _ . - only." -ForegroundColor Red
        exit 1
    }
}

# ---- WSL + Ubuntu present?
if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
    Write-Host "WSL is not installed. In an *Administrator* PowerShell run:  wsl --install" -ForegroundColor Red
    Write-Host "then restart Windows, open 'Ubuntu' once from the Start menu to create your Linux user, and run this script again."
    exit 1
}
$env:WSL_UTF8 = "1"
$distros = @(& wsl.exe -l -q 2>$null | ForEach-Object { ("$_" -replace "`0", "").Trim() } | Where-Object { $_ })
if (-not $Distro) {
    $Distro = $distros | Where-Object { $_ -match '^Ubuntu' } | Select-Object -First 1
}
if (-not $Distro) {
    Write-Host "No Ubuntu found in WSL (installed: $($distros -join ', '))." -ForegroundColor Red
    Write-Host "In an *Administrator* PowerShell run:  wsl --install -d Ubuntu   then restart, open 'Ubuntu' once, and rerun."
    exit 1
}
$d = @("-d", $Distro)
Write-Host "Using WSL distribution: $Distro" -ForegroundColor Cyan

$wslProject = (& wsl.exe @d --exec wslpath -a ($project -replace '\\', '/')) | Select-Object -Last 1
if ($LASTEXITCODE -ne 0 -or -not $wslProject) {
    Write-Host "Could not start '$Distro'. Open it once from the Start menu (finish its first-time setup), then retry." -ForegroundColor Red
    exit 1
}
$wslProject = "$wslProject".Trim()
Write-Host "Project inside WSL: $wslProject"

$resetFlag = 0
if ($Reset) { $resetFlag = 1 }
# strip Windows line endings (in case an editor changed them) and run the Linux setup script as root
$cmd = "tr -d '\r' < '$wslProject/scripts/setup_wsl_postgres.sh' > /tmp/setup_ai_db_agent.sh && " +
       "PG_PORT=$Port POSTGRES_ADMIN_PASSWORD=$AdminPassword AGENT_DB_PASSWORD=$AgentPassword " +
       "SEED_SCALE=$Scale RESET_DB=$resetFlag PROJECT_DIR='$wslProject' bash /tmp/setup_ai_db_agent.sh"
& wsl.exe @d -u root --exec bash -c $cmd
if ($LASTEXITCODE -ne 0) { Write-Host "Setup inside WSL failed (see messages above)." -ForegroundColor Red; exit 1 }

# ---- write the connection settings into .env
if (-not (Test-Path $envFile)) { Copy-Item (Join-Path $project ".env.example") $envFile }
Set-EnvValue $envFile "DATABASE_URL" "postgresql://ai_agent_ro:$AgentPassword@localhost:$Port/shopdb"
Set-EnvValue $envFile "POSTGRES_ADMIN_PASSWORD" $AdminPassword
Set-EnvValue $envFile "AGENT_DB_PASSWORD" $AgentPassword
Set-EnvValue $envFile "DB_PORT" "$Port"
Set-EnvValue $envFile "DB_MODE" "wsl"
Set-EnvValue $envFile "WSL_DISTRO" $Distro

Write-Host ""
Write-Host "Database ready. Connection + generated passwords saved in .env (DB_MODE=wsl)." -ForegroundColor Green
Write-Host "Next:  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1   (once)"
Write-Host "Then:  powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1"
