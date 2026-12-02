"""Database health check: indexes, bloat, vacuum/analyze, cache, connections, locks, settings, wraparound."""
from __future__ import annotations

from typing import Any, Callable

import psycopg

from .db import ReadOnlyDatabase


def _check(name: str, status: str, summary: str, details: Any = None, recommendation: str | None = None) -> dict:
    return {"check": name, "status": status, "summary": summary, "details": details or [],
            "recommendation": recommendation}


class HealthChecker:
    def __init__(self, db: ReadOnlyDatabase, schemas: list[str]):
        self.db = db
        self.schemas = schemas

    def run(self) -> dict:
        checks: list[Callable[[], dict]] = [
            self.cache_hit, self.duplicate_indexes, self.redundant_indexes, self.unused_indexes,
            self.missing_fk_indexes, self.dead_tuples, self.table_bloat, self.stale_stats, self.seq_scan_heavy,
            self.long_running, self.blocking, self.connections, self.wraparound, self.temp_files, self.settings,
            self.extensions,
        ]
        results = []
        for fn in checks:
            try:
                results.append(fn())
            except psycopg.Error as e:
                results.append(_check(fn.__name__, "unknown", f"check failed: {str(e).splitlines()[0]}"))
        weights = {"ok": 0, "info": 0, "unknown": 0, "warn": 6, "crit": 15}
        score = max(0, 100 - sum(weights.get(r["status"], 0) for r in results))
        overview = self.db.fetch_dicts(
            """SELECT current_database() AS database, version() AS version,
                      pg_size_pretty(pg_database_size(current_database())) AS size,
                      (SELECT count(*) FROM pg_stat_user_tables WHERE schemaname = ANY(%s)) AS tables,
                      (SELECT count(*) FROM pg_stat_user_indexes WHERE schemaname = ANY(%s)) AS indexes,
                      pg_postmaster_start_time() AS started_at,
                      (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()) AS stats_reset""",
            (self.schemas, self.schemas))[0]
        largest = self.db.fetch_dicts(
            """SELECT schemaname || '.' || relname AS table, n_live_tup AS rows,
                      pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
                      pg_size_pretty(pg_indexes_size(relid)) AS index_size
               FROM pg_stat_user_tables WHERE schemaname = ANY(%s)
               ORDER BY pg_total_relation_size(relid) DESC LIMIT 10""", (self.schemas,))
        return {"score": score, "overview": overview, "largest_tables": largest, "checks": results}

    # ------------------------------------------------------------------ checks
    def cache_hit(self) -> dict:
        r = self.db.fetch_dicts(
            """SELECT round(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS table_hit_pct,
                      (SELECT round(100.0 * sum(idx_blks_hit) / NULLIF(sum(idx_blks_hit + idx_blks_read), 0), 2)
                       FROM pg_statio_user_indexes) AS index_hit_pct,
                      xact_commit, xact_rollback, deadlocks
               FROM pg_stat_database WHERE datname = current_database()""")[0]
        pct = float(r["table_hit_pct"] or 100)
        st = "ok" if pct >= 99 else ("warn" if pct >= 95 else "crit")
        return _check("cache_hit_ratio", st, f"Buffer cache hit ratio {pct}% (indexes {r['index_hit_pct']}%)", r,
                      None if st == "ok" else "Working set does not fit in shared_buffers: add RAM / raise "
                                              "shared_buffers (~25% of RAM), or reduce data read with better indexes.")

    def duplicate_indexes(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT n.nspname || '.' || c.relname AS table, array_agg(i.relname ORDER BY i.relname) AS indexes,
                      pg_size_pretty(sum(pg_relation_size(x.indexrelid))) AS total_size
               FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class c ON c.oid = x.indrelid
               JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = ANY(%s)
               GROUP BY n.nspname, c.relname, x.indkey::text, x.indclass::text, COALESCE(pg_get_expr(x.indexprs, x.indrelid), ''),
                        COALESCE(pg_get_expr(x.indpred, x.indrelid), ''), i.relam
               HAVING count(*) > 1""", (self.schemas,))
        return _check("duplicate_indexes", "warn" if rows else "ok",
                      f"{len(rows)} set(s) of identical indexes" if rows else "No duplicate indexes", rows,
                      "Drop all but one of each set: DROP INDEX CONCURRENTLY <name>; (keep the one backing a constraint)."
                      if rows else None)

    def redundant_indexes(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT n.nspname || '.' || c.relname AS table, a.relname AS redundant_index, b.relname AS covered_by,
                      pg_size_pretty(pg_relation_size(xa.indexrelid)) AS size
               FROM pg_index xa JOIN pg_index xb ON xa.indrelid = xb.indrelid AND xa.indexrelid <> xb.indexrelid
               JOIN pg_class a ON a.oid = xa.indexrelid JOIN pg_class b ON b.oid = xb.indexrelid
               JOIN pg_class c ON c.oid = xa.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = ANY(%s) AND NOT xa.indisunique AND NOT xa.indisprimary
                 AND a.relam = b.relam AND xa.indexprs IS NULL AND xb.indexprs IS NULL
                 AND xa.indpred IS NULL AND xb.indpred IS NULL
                 AND xa.indnkeyatts < xb.indnkeyatts
                 AND (xb.indkey::int2[])[0:xa.indnkeyatts - 1] = (xa.indkey::int2[])[0:xa.indnkeyatts - 1]""",
            (self.schemas,))
        return _check("redundant_indexes", "warn" if rows else "ok",
                      f"{len(rows)} index(es) are a left-prefix of another index" if rows else "No prefix-redundant indexes",
                      rows, "These are usually safe to drop (the wider index serves the same lookups); verify no "
                            "query relies on the smaller index being cheaper to scan." if rows else None)

    def unused_indexes(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT s.schemaname || '.' || s.relname AS table, s.indexrelname AS index, s.idx_scan,
                      pg_size_pretty(pg_relation_size(s.indexrelid)) AS size, pg_relation_size(s.indexrelid) AS bytes
               FROM pg_stat_user_indexes s JOIN pg_index x ON x.indexrelid = s.indexrelid
               WHERE s.schemaname = ANY(%s) AND s.idx_scan = 0 AND NOT x.indisunique AND NOT x.indisprimary
                 AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = s.indexrelid)
               ORDER BY pg_relation_size(s.indexrelid) DESC""", (self.schemas,))
        total = sum(int(r["bytes"]) for r in rows)
        return _check("unused_indexes", "warn" if total > 50 * 1048576 else ("info" if rows else "ok"),
                      f"{len(rows)} index(es) never scanned since stats reset ({total / 1048576:.1f} MB)" if rows
                      else "All indexes are used", rows,
                      "Confirm over a full business cycle (and on replicas) before dropping; they cost write "
                      "throughput and disk." if rows else None)

    def missing_fk_indexes(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT n.nspname || '.' || c.relname AS table, con.conname AS constraint,
                      (SELECT string_agg(a.attname, ', ') FROM unnest(con.conkey) k(n)
                         JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.n) AS columns,
                      rc.relname AS references, c.reltuples::bigint AS est_rows
               FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid
               JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_class rc ON rc.oid = con.confrelid
               WHERE con.contype = 'f' AND n.nspname = ANY(%s)
                 AND NOT EXISTS (SELECT 1 FROM pg_index x WHERE x.indrelid = con.conrelid
                                 AND (x.indkey::int2[])[0:array_length(con.conkey, 1) - 1] @> con.conkey
                                 AND (x.indkey::int2[])[0:array_length(con.conkey, 1) - 1] <@ con.conkey)
               ORDER BY c.reltuples DESC""", (self.schemas,))
        big = [r for r in rows if (r["est_rows"] or 0) > 10000]
        for r in rows:
            r["suggested_ddl"] = (f"CREATE INDEX CONCURRENTLY ON {r['table']} ({r['columns']});")
        return _check("missing_fk_indexes", "warn" if big else ("info" if rows else "ok"),
                      f"{len(rows)} foreign key(s) without a supporting index" if rows else "All foreign keys are indexed",
                      rows, "Unindexed FKs make joins on them and DELETE/UPDATE on the parent table slow "
                            "(each parent change scans the child). Index the ones used in joins." if rows else None)

    def dead_tuples(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT schemaname || '.' || relname AS table, n_live_tup, n_dead_tup,
                      round(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 1) AS dead_pct,
                      last_vacuum, last_autovacuum
               FROM pg_stat_user_tables WHERE schemaname = ANY(%s) AND n_dead_tup > 1000
                 AND n_dead_tup > 0.1 * (n_live_tup + n_dead_tup)
               ORDER BY n_dead_tup DESC""", (self.schemas,))
        return _check("dead_tuples", "warn" if rows else "ok",
                      f"{len(rows)} table(s) with >10% dead rows" if rows else "Dead tuples under control", rows,
                      "Run VACUUM (ANALYZE) on them and tune autovacuum_vacuum_scale_factor for large tables."
                      if rows else None)

    def table_bloat(self) -> dict:
        rows = self.db.fetch_dicts(
            """WITH t AS (
                 SELECT c.oid, n.nspname || '.' || c.relname AS tbl, c.relpages, c.reltuples,
                        (SELECT sum(s.avg_width) FROM pg_stats s WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS row_width
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE c.relkind = 'r' AND n.nspname = ANY(%s) AND c.relpages > 1280)
               SELECT tbl AS "table", pg_size_pretty(relpages::bigint * 8192) AS size,
                      ceil(reltuples * (row_width + 28) / (8192 * 0.9))::bigint AS expected_pages, relpages,
                      round((100 * (1 - (reltuples * (row_width + 28) / (8192 * 0.9)) / NULLIF(relpages, 0)))::numeric, 1) AS est_bloat_pct,
                      pg_size_pretty(GREATEST(relpages - ceil(reltuples * (row_width + 28) / (8192 * 0.9)), 0)::bigint * 8192) AS est_wasted
               FROM t WHERE row_width IS NOT NULL ORDER BY relpages - reltuples * (row_width + 28) / (8192 * 0.9) DESC""",
            (self.schemas,))
        bad = [r for r in rows if (r["est_bloat_pct"] or 0) >= 40]
        return _check("table_bloat", "warn" if bad else "ok",
                      f"{len(bad)} table(s) with an estimated >=40% bloat" if bad else "No significant table bloat (estimate)",
                      bad, "Reclaim with pg_repack (online) or VACUUM FULL (locks the table) in a maintenance window; "
                           "bloat inflates every sequential scan." if bad else None)

    def stale_stats(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT schemaname || '.' || relname AS table, n_live_tup, n_mod_since_analyze,
                      GREATEST(last_analyze, last_autoanalyze) AS last_analyzed
               FROM pg_stat_user_tables WHERE schemaname = ANY(%s)
                 AND (GREATEST(last_analyze, last_autoanalyze) IS NULL
                      OR n_mod_since_analyze > 0.1 * GREATEST(n_live_tup, 1))
                 AND n_live_tup + n_mod_since_analyze > 1000""", (self.schemas,))
        return _check("stale_statistics", "warn" if rows else "ok",
                      f"{len(rows)} table(s) with stale or missing statistics" if rows else "Planner statistics are fresh",
                      rows, "Run ANALYZE on them; stale stats cause bad row estimates and bad plans." if rows else None)

    def seq_scan_heavy(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT schemaname || '.' || relname AS table, seq_scan, COALESCE(idx_scan, 0) AS idx_scan, n_live_tup,
                      seq_tup_read, round(seq_tup_read::numeric / NULLIF(seq_scan, 0)) AS avg_rows_per_scan
               FROM pg_stat_user_tables WHERE schemaname = ANY(%s) AND n_live_tup > 50000
                 AND seq_scan > 20 AND seq_scan > 2 * COALESCE(idx_scan, 0)
               ORDER BY seq_tup_read DESC""", (self.schemas,))
        return _check("seq_scan_heavy_tables", "warn" if rows else "ok",
                      f"{len(rows)} large table(s) read mostly by sequential scans" if rows else "Large tables are mostly index-accessed",
                      rows, "Look at the Workload tab: the top queries on these tables likely need indexes." if rows else None)

    def long_running(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT pid, usename, state, now() - xact_start AS xact_age, now() - query_start AS query_age,
                      wait_event_type, left(query, 200) AS query
               FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
                 AND ((state = 'active' AND now() - query_start > interval '5 minutes')
                      OR (state LIKE 'idle in transaction%%' AND now() - state_change > interval '5 minutes'))""")
        return _check("long_running_transactions", "crit" if any("idle" in (r["state"] or "") for r in rows)
                      else ("warn" if rows else "ok"),
                      f"{len(rows)} long-running / idle-in-transaction session(s)" if rows else "No long-running transactions",
                      rows, "Long transactions block VACUUM and cause bloat; set idle_in_transaction_session_timeout "
                            "and fix the application." if rows else None)

    def blocking(self) -> dict:
        rows = self.db.fetch_dicts(
            """SELECT a.pid AS blocked_pid, a.usename, pg_blocking_pids(a.pid) AS blocked_by,
                      now() - a.query_start AS waiting_for, left(a.query, 160) AS query
               FROM pg_stat_activity a WHERE cardinality(pg_blocking_pids(a.pid)) > 0""")
        return _check("lock_blocking", "crit" if rows else "ok",
                      f"{len(rows)} session(s) waiting on locks" if rows else "No lock waits", rows,
                      "Inspect the blocking PIDs (pg_stat_activity) and shorten their transactions." if rows else None)

    def connections(self) -> dict:
        r = self.db.fetch_dicts(
            """SELECT count(*) AS total, count(*) FILTER (WHERE state = 'active') AS active,
                      count(*) FILTER (WHERE state LIKE 'idle in transaction%%') AS idle_in_tx,
                      current_setting('max_connections')::int AS max_connections
               FROM pg_stat_activity WHERE backend_type = 'client backend'""")[0]
        pct = 100.0 * r["total"] / r["max_connections"]
        st = "ok" if pct < 70 else ("warn" if pct < 90 else "crit")
        return _check("connections", st, f"{r['total']}/{r['max_connections']} connections used ({pct:.0f}%)", r,
                      None if st == "ok" else "Use a connection pooler (PgBouncer) instead of raising max_connections.")

    def wraparound(self) -> dict:
        r = self.db.fetch_dicts("SELECT age(datfrozenxid) AS xid_age FROM pg_database WHERE datname = current_database()")[0]
        age = int(r["xid_age"])
        st = "ok" if age < 500_000_000 else ("warn" if age < 1_500_000_000 else "crit")
        return _check("xid_wraparound", st, f"Transaction ID age {age:,} (limit ~2.1 billion)", r,
                      None if st == "ok" else "Run VACUUM FREEZE on the oldest tables and check autovacuum is keeping up.")

    def temp_files(self) -> dict:
        r = self.db.fetch_dicts(
            """SELECT temp_files, pg_size_pretty(temp_bytes) AS temp_size, temp_bytes
               FROM pg_stat_database WHERE datname = current_database()""")[0]
        gb = int(r["temp_bytes"] or 0) / 1073741824
        st = "ok" if gb < 1 else ("info" if gb < 20 else "warn")
        return _check("temp_files", st, f"{r['temp_files']} temp files ({r['temp_size']}) since stats reset", r,
                      None if st == "ok" else "Sorts/hashes spill to disk: find them in the Workload tab (temp order) "
                                              "and raise work_mem selectively.")

    def settings(self) -> dict:
        names = ["shared_buffers", "work_mem", "maintenance_work_mem", "effective_cache_size", "random_page_cost",
                 "effective_io_concurrency", "max_parallel_workers_per_gather", "jit", "track_io_timing",
                 "default_statistics_target", "autovacuum", "checkpoint_timeout", "max_wal_size",
                 "shared_preload_libraries", "statement_timeout"]
        rows = self.db.fetch_dicts(
            "SELECT name, setting, unit, source FROM pg_settings WHERE name = ANY(%s) ORDER BY name", (names,))
        s = {r["name"]: r for r in rows}
        advice = []
        if s.get("random_page_cost", {}).get("setting") == "4":
            advice.append("random_page_cost = 4 assumes spinning disks; on SSD/NVMe use 1.1 so index scans are costed fairly.")
        if s.get("track_io_timing", {}).get("setting") == "off":
            advice.append("Enable track_io_timing to see I/O time in EXPLAIN and pg_stat_statements.")
        if s.get("autovacuum", {}).get("setting") == "off":
            advice.append("autovacuum is OFF - turn it on.")
        if s.get("work_mem", {}).get("setting") and int(s["work_mem"]["setting"]) <= 4096:
            advice.append("work_mem is at the 4MB default; analytical queries may spill to disk (check temp files).")
        if s.get("jit", {}).get("setting") == "on":
            advice.append("JIT is on: good for long analytics, wasteful for short OLTP queries (watch JIT time in plans).")
        if s.get("effective_io_concurrency", {}).get("setting") in ("0", "1"):
            advice.append("effective_io_concurrency is low; on SSD set 200 to speed up bitmap heap scans.")
        return _check("configuration", "info" if advice else "ok",
                      f"{len(advice)} configuration suggestion(s)" if advice else "Key settings look reasonable",
                      rows, " ".join(advice) if advice else None)

    def extensions(self) -> dict:
        rows = self.db.fetch_dicts("SELECT extname, extversion FROM pg_extension ORDER BY 1")
        have = {r["extname"] for r in rows}
        missing = [e for e in ("pg_stat_statements", "hypopg") if e not in have]
        return _check("tuning_extensions", "info" if missing else "ok",
                      ("Missing: " + ", ".join(missing)) if missing else "pg_stat_statements and hypopg installed",
                      rows, "Install pg_stat_statements (workload analysis) and hypopg (verified index advice)."
                      if missing else None)
