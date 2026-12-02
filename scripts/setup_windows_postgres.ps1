<#
.SYNOPSIS
  Database option B (pure Windows, no WSL): uses a PostgreSQL you installed with the
  official Windows installer (EDB) or winget. Loads the sample database, enables pg_stat_statements
  and creates the read-only agent role. Writes the connection into .env.

  Note: HypoPG has no ready-made Windows build, so index suggestions will be heuristic
  (not verified by the planner). Everything else works. Use scripts\setup_wsl.ps1 for full features.

.EXAMPLE
  winget install PostgreSQL.PostgreSQL.18          # once; remember the 'postgres' password you set
  powershell -ExecutionPolicy Bypass -File scripts\setup_windows_postgres.ps1
#>
param(
    [int]$Port = 5432,
    [string]$PgBin = "",
    [string]$AgentPassword = "",
    [int]$Scale = 1,
    [switch]$Reset
)
$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$db = Join-Path $project "db"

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

$envFile = Join-Path $project ".env"
if (-not $AgentPassword -and (Test-Path $envFile)) {
    foreach ($l in [IO.File]::ReadAllLines($envFile)) {
        if ($l -match '^\s*AGENT_DB_PASSWORD=(.*)$') { $AgentPassword = $Matches[1].Trim() }
    }
}
if (@("", "agent_ro_pw_change_me") -contains $AgentPassword) {   # never keep the public default
    $AgentPassword = "ro" + [guid]::NewGuid().ToString("N").Substring(0, 20)
}
if ($AgentPassword -notmatch '^[A-Za-z0-9_.-]{8,}$') {
    Write-Host "AgentPassword: at least 8 characters of letters, digits, _ . - only." -ForegroundColor Red; exit 1
}

# ---- find psql.exe
if (-not $PgBin) {
    $found = Get-ChildItem "C:\Program Files\PostgreSQL\*\bin\psql.exe" -ErrorAction SilentlyContinue |
        Sort-Object { [int](($_.Directory.Parent.Name) -replace '[^0-9]', '') } -Descending | Select-Object -First 1
    if (-not $found) {
        $c = Get-Command psql.exe -ErrorAction SilentlyContinue
        if ($c) { $found = Get-Item $c.Source }
    }
    if (-not $found) {
        Write-Host "PostgreSQL not found. Install it first:  winget install PostgreSQL.PostgreSQL.18" -ForegroundColor Red
        Write-Host "(or the installer from https://www.postgresql.org/download/windows/), then run this script again."
        exit 1
    }
    $PgBin = $found.Directory.FullName
}
$psql = Join-Path $PgBin "psql.exe"
Write-Host "Using $psql" -ForegroundColor Cyan

$sec = Read-Host "Password of the 'postgres' superuser (the one you chose when installing PostgreSQL)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
$env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
$env:PGCLIENTENCODING = "UTF8"

function Invoke-Psql([string]$Database, [string[]]$Arguments) {
    & $psql -X -q -v ON_ERROR_STOP=1 -h localhost -p $Port -U postgres -d $Database @Arguments
    if ($LASTEXITCODE -ne 0) { throw "psql failed on database '$Database'" }
}
function Get-PsqlValue([string]$Database, [string]$Sql) {
    $v = & $psql -X -tA -h localhost -p $Port -U postgres -d $Database -c $Sql
    if ($LASTEXITCODE -ne 0) { throw "psql failed: $Sql" }
    return ("$v").Trim()
}

try {
    Write-Host "Connecting ..." -ForegroundColor Cyan
    $version = Get-PsqlValue "postgres" "SHOW server_version"
    Write-Host "PostgreSQL $version"

    # ---- pg_stat_statements must be preloaded (needs a service restart)
    $needRestart = $false
    $preload = Get-PsqlValue "postgres" "SHOW shared_preload_libraries"
    if ($preload -notmatch 'pg_stat_statements') {
        $new = "pg_stat_statements"
        if ($preload) { $new = "$preload,pg_stat_statements" }
        Invoke-Psql "postgres" @("-c", "ALTER SYSTEM SET shared_preload_libraries = '$new'")
        $needRestart = $true
    }
    Invoke-Psql "postgres" @("-c", "ALTER SYSTEM SET track_io_timing = on", "-c", "ALTER SYSTEM SET pg_stat_statements.track = 'all'")

    # ---- sample database
    if ($Reset) { Invoke-Psql "postgres" @("-c", "DROP DATABASE IF EXISTS shopdb WITH (FORCE)") }
    if ((Get-PsqlValue "postgres" "SELECT count(*) FROM pg_database WHERE datname = 'shopdb'") -eq "0") {
        Write-Host "Creating shopdb and loading sample data (1-3 minutes) ..." -ForegroundColor Cyan
        Invoke-Psql "postgres" @("-c", "CREATE DATABASE shopdb ENCODING 'UTF8' TEMPLATE template0")
        Invoke-Psql "shopdb" @("-f", (Join-Path $db "01_schema.sql"))
        Invoke-Psql "shopdb" @("-v", "scale=$Scale", "-f", (Join-Path $db "02_seed.sql")) | Out-Null
    } else {
        Write-Host "shopdb already exists - keeping it (use -Reset to rebuild)"
    }
    Write-Host "Creating the read-only agent role ..." -ForegroundColor Cyan
    Invoke-Psql "shopdb" @("-v", "agent_password=$AgentPassword", "-v", "schema=shop", "-f", (Join-Path $db "03_readonly_role.sql"))

    $hypo = Get-PsqlValue "shopdb" "SELECT count(*) FROM pg_extension WHERE extname = 'hypopg'"
    $orders = Get-PsqlValue "shopdb" "SELECT count(*) FROM shop.orders"
    Write-Host "orders loaded: $orders"
    if ($hypo -eq "0") {
        Write-Host "HypoPG is not available on this Windows PostgreSQL: index advice will be heuristic (unverified)." -ForegroundColor Yellow
    }
} finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}

# ---- restart the service so pg_stat_statements is loaded
if ($needRestart) {
    $svc = Get-Service -Name "postgresql*" -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq "Running" } | Select-Object -First 1
    $restarted = $false
    if ($svc) {
        try { Restart-Service -Name $svc.Name -ErrorAction Stop; $restarted = $true; Write-Host "Restarted service $($svc.Name)." -ForegroundColor Green }
        catch { }
    }
    if (-not $restarted) {
        Write-Host "Restart PostgreSQL once to activate pg_stat_statements (Workload tab):" -ForegroundColor Yellow
        Write-Host "  open PowerShell *as Administrator* and run:  Restart-Service $(if ($svc) { $svc.Name } else { 'postgresql-x64-18' })"
        Write-Host "  (or simply restart Windows)"
    }
}

if (-not (Test-Path $envFile)) { Copy-Item (Join-Path $project ".env.example") $envFile }
Set-EnvValue $envFile "DATABASE_URL" "postgresql://ai_agent_ro:$AgentPassword@localhost:$Port/shopdb"
Set-EnvValue $envFile "AGENT_DB_PASSWORD" $AgentPassword
Set-EnvValue $envFile "DB_PORT" "$Port"
Set-EnvValue $envFile "DB_MODE" "windows"

Write-Host ""
Write-Host "Database ready. .env updated (DATABASE_URL)." -ForegroundColor Green
Write-Host "Next:  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1   (once)"
Write-Host "Then:  powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1"
