#!/usr/bin/env bash
# Set up the sample database on an existing local PostgreSQL 16+ (Linux / macOS).
# Prerequisites on the server:
#   * postgresql.conf: shared_preload_libraries = 'pg_stat_statements'   (restart afterwards)
#   * HypoPG installed: apt install postgresql-16-hypopg | brew install hypopg | build from github.com/HypoPG/hypopg
# Usage:  ADMIN_URL=postgresql://postgres:secret@localhost:5432 ./scripts/setup_local.sh
set -euo pipefail
ADMIN_URL="${ADMIN_URL:-postgresql://postgres:postgres@localhost:5432}"
AGENT_DB_PASSWORD="${AGENT_DB_PASSWORD:-agent_ro_pw_change_me}"
SCALE="${SEED_SCALE:-1}"
cd "$(dirname "$0")/.."

psql "$ADMIN_URL/postgres" -v ON_ERROR_STOP=1 -qc "CREATE DATABASE shopdb" || echo "(shopdb exists?)"
psql "$ADMIN_URL/shopdb" -v ON_ERROR_STOP=1 -q -f db/01_schema.sql
echo "seeding (scale=$SCALE) ..."
psql "$ADMIN_URL/shopdb" -v ON_ERROR_STOP=1 -q -v scale="$SCALE" -f db/02_seed.sql
psql "$ADMIN_URL/shopdb" -v ON_ERROR_STOP=1 -q -v agent_password="$AGENT_DB_PASSWORD" -v schema=shop -f db/03_readonly_role.sql
echo
echo "Done. Agent DSN: postgresql://ai_agent_ro:$AGENT_DB_PASSWORD@localhost:5432/shopdb"
echo "Optional - generate an app workload for the Workload tab:"
echo "  python scripts/simulate_workload.py --dsn $ADMIN_URL/shopdb --seconds 60"
