#!/usr/bin/env bash
# =====================================================================
# Install + configure PostgreSQL with HypoPG and pg_stat_statements inside WSL (Ubuntu),
# then load the sample database and the read-only agent role.
#
# Normally started from Windows with:   powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1
# Or directly inside Ubuntu:            sudo bash scripts/setup_wsl_postgres.sh
#
# Environment (all optional):
#   PG_PORT=5432                 port (use 5433 if a Windows PostgreSQL already uses 5432)
#   POSTGRES_ADMIN_PASSWORD=...  password for the 'postgres' superuser (TCP logins)
#   AGENT_DB_PASSWORD=...        password for the read-only 'ai_agent_ro' role
#   SEED_SCALE=1                 sample data size (1 = ~1M orders)
# Safe to re-run: existing shopdb is kept unless RESET_DB=1.
# =====================================================================
set -euo pipefail
PG_PORT="${PG_PORT:-5432}"
POSTGRES_ADMIN_PASSWORD="${POSTGRES_ADMIN_PASSWORD:-postgres_admin_pw}"
AGENT_DB_PASSWORD="${AGENT_DB_PASSWORD:-agent_ro_pw_change_me}"
SEED_SCALE="${SEED_SCALE:-1}"
RESET_DB="${RESET_DB:-0}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
PROJECT="${PROJECT_DIR:-$(dirname "$HERE")}"
SQL_DIR="$PROJECT/db"

say() { printf '\n\033[1;36m>> %s\033[0m\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Run as root (sudo)."; exit 1; }
[ -f "$SQL_DIR/01_schema.sql" ] || { echo "Cannot find $SQL_DIR/01_schema.sql (PROJECT_DIR=$PROJECT)"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

say "Installing PostgreSQL (Ubuntu packages)"
apt-get update -q
apt-get install -y -q postgresql postgresql-contrib curl ca-certificates >/dev/null
PGV="$(ls /usr/lib/postgresql | sort -V | tail -1)"
echo "PostgreSQL major version: $PGV"

say "Installing HypoPG (hypothetical indexes) for PostgreSQL $PGV"
if ! apt-get install -y -q "postgresql-$PGV-hypopg" >/dev/null 2>&1; then
  echo "Not in Ubuntu's repository - adding the official PostgreSQL apt repository (apt.postgresql.org)"
  apt-get install -y -q postgresql-common >/dev/null
  /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y >/dev/null
  apt-get update -q
  apt-get install -y -q "postgresql-$PGV-hypopg" >/dev/null || echo "WARNING: HypoPG could not be installed; index advice will be heuristic."
fi

say "Configuring the cluster ($PGV/main) on port $PG_PORT"
if ! pg_lsclusters -h 2>/dev/null | awk '{print $1" "$2}' | grep -q "^$PGV main$"; then
  pg_createcluster "$PGV" main >/dev/null
fi
CONF_DIR="/etc/postgresql/$PGV/main"
cat > "$CONF_DIR/conf.d/90-ai-db-agent.conf" <<EOF
# added by setup_wsl_postgres.sh (AI DB Tuning Agent)
# '*' so WSL's localhost forwarding reliably reaches PostgreSQL from Windows; pg_hba.conf below
# only admits password logins from this machine's own networks (never from the internet)
listen_addresses = '*'
shared_preload_libraries = 'pg_stat_statements'
pg_stat_statements.track = all
track_io_timing = on
shared_buffers = 512MB
EOF
grep -q "^include_dir = 'conf.d'" "$CONF_DIR/postgresql.conf" || echo "include_dir = 'conf.d'" >> "$CONF_DIR/postgresql.conf"
# port lives in postgresql.conf itself so Ubuntu's pg_ctlcluster/pg_lsclusters see it too
sed -i -E "s/^#?port = [0-9]+/port = $PG_PORT/" "$CONF_DIR/postgresql.conf"
HBA="$CONF_DIR/pg_hba.conf"
grep -q "ai-db-agent" "$HBA" || cat >> "$HBA" <<'HBAEOF'
# ai-db-agent: password logins from Windows through WSL networking (local subnets only)
host    all    all    samenet    scram-sha-256
HBAEOF
pg_ctlcluster "$PGV" main restart 2>/dev/null || pg_ctlcluster "$PGV" main start
sleep 2
PSQL=(sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -p "$PG_PORT")
"${PSQL[@]}" -d postgres -c "SELECT 1" >/dev/null
"${PSQL[@]}" -d postgres -v pw="$POSTGRES_ADMIN_PASSWORD" <<'SQL'
ALTER ROLE postgres PASSWORD :'pw';
SQL

if [ "$RESET_DB" = 1 ]; then
  say "RESET_DB=1: dropping shopdb"
  "${PSQL[@]}" -d postgres -c "DROP DATABASE IF EXISTS shopdb WITH (FORCE)"
fi
if [ "$("${PSQL[@]}" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='shopdb'")" != 1 ]; then
  say "Creating shopdb and loading sample data (scale=$SEED_SCALE, takes 1-3 minutes)"
  "${PSQL[@]}" -d postgres -c "CREATE DATABASE shopdb"
  "${PSQL[@]}" -d shopdb -f "$SQL_DIR/01_schema.sql"
  "${PSQL[@]}" -d shopdb -v scale="$SEED_SCALE" -f "$SQL_DIR/02_seed.sql" >/dev/null
else
  say "shopdb already exists - keeping its data (RESET_DB=1 to rebuild)"
  "${PSQL[@]}" -d shopdb -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements" \
               -c "DO \$\$BEGIN IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name='hypopg') THEN CREATE EXTENSION IF NOT EXISTS hypopg; END IF; END\$\$"
fi

say "Creating the read-only agent role (ai_agent_ro)"
"${PSQL[@]}" -d shopdb -v agent_password="$AGENT_DB_PASSWORD" -v schema=shop -f "$SQL_DIR/03_readonly_role.sql" 2>&1 | grep -v NOTICE || true

say "Checking"
"${PSQL[@]}" -d shopdb -tA -c "SELECT 'extensions: ' || string_agg(extname || ' ' || extversion, ', ') FROM pg_extension WHERE extname IN ('hypopg','pg_stat_statements')" \
                        -c "SELECT 'orders: ' || count(*) FROM shop.orders"
PGPASSWORD="$AGENT_DB_PASSWORD" psql -X -h localhost -p "$PG_PORT" -U ai_agent_ro -d shopdb -tAc \
  "SELECT 'agent login ok, read-only = ' || current_setting('default_transaction_read_only')"

cat <<EOF

=====================================================================
 PostgreSQL $PGV is ready inside WSL on localhost:$PG_PORT
   agent DSN (put in .env):
     DATABASE_URL=postgresql://ai_agent_ro:$AGENT_DB_PASSWORD@localhost:$PG_PORT/shopdb
   admin DSN (workload simulator):
     postgresql://postgres:$POSTGRES_ADMIN_PASSWORD@localhost:$PG_PORT/shopdb
 Start it later with:  wsl -u root service postgresql start
=====================================================================
EOF
