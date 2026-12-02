"""Workload analysis from pg_stat_statements: find the queries that cost the most in aggregate,
explain them with generic plans (PostgreSQL 16+), and roll index advice up across the workload."""
from __future__ import annotations

import psycopg

from .db import ReadOnlyDatabase
from .guard import SQLGuard
from .index_advisor import IndexAdvisor
from .plan_analyzer import PlanAnalysis
from .schema import SchemaIntrospector
from .sql_linter import lint_sql

_ORDER = {"total": "total_exec_time", "mean": "mean_exec_time", "calls": "calls", "io": "shared_blks_read",
          "temp": "temp_blks_written"}


class WorkloadAnalyzer:
    def __init__(self, db: ReadOnlyDatabase, schema: SchemaIntrospector, guard: SQLGuard, advisor: IndexAdvisor):
        self.db, self.schema, self.guard, self.advisor = db, schema, guard, advisor

    def available(self) -> bool:
        return self.db.has_extension("pg_stat_statements")

    def top_queries(self, limit: int = 10, order_by: str = "total", include_own: bool = False) -> list[dict]:
        col = _ORDER.get(order_by, "total_exec_time")
        rows = self.db.fetch_dicts(
            f"""
            WITH s AS (
              SELECT s.queryid, s.query, s.calls, s.total_exec_time, s.mean_exec_time, s.stddev_exec_time,
                     s.max_exec_time, s.rows, s.shared_blks_hit, s.shared_blks_read, s.temp_blks_written,
                     r.rolname AS username
              FROM pg_stat_statements s
              LEFT JOIN pg_roles r ON r.oid = s.userid
              WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                AND (%s OR s.userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user))
                AND s.query !~* '^\\s*(explain|begin|commit|rollback|set|show|reset|deallocate|discard|vacuum|analyze|create|alter|drop|grant|revoke|copy)\\y'
            )
            SELECT *, round((100 * total_exec_time / NULLIF(sum(total_exec_time) OVER (), 0))::numeric, 2) AS pct_total_time,
                   round((100.0 * shared_blks_hit / NULLIF(shared_blks_hit + shared_blks_read, 0))::numeric, 2) AS cache_hit_pct
            FROM s ORDER BY {col} DESC NULLS LAST LIMIT %s""",
            (include_own, limit))
        for r in rows:
            for k in ("total_exec_time", "mean_exec_time", "stddev_exec_time", "max_exec_time"):
                if r.get(k) is not None:
                    r[k] = round(float(r[k]), 2)
            r["queryid"] = str(r["queryid"])
        return rows

    def analyze(self, limit: int = 5, order_by: str = "total") -> dict:
        if not self.available():
            return {"available": False, "note": "pg_stat_statements is not installed/loaded "
                    "(shared_preload_libraries = 'pg_stat_statements'; CREATE EXTENSION pg_stat_statements)."}
        generic_ok = self.db.server_version_num >= 160000
        try:
            top = self.top_queries(limit, order_by)
        except psycopg.Error as e:
            return {"available": False, "note": "pg_stat_statements is installed but not active: add "
                    "shared_preload_libraries = 'pg_stat_statements' to postgresql.conf and restart PostgreSQL "
                    f"({str(e).strip().splitlines()[0]})"}
        table_rows = {k: v.est_rows for k, v in self.schema.tables().items()}
        rollup: dict[str, dict] = {}
        for q in top:
            g = self.guard.check(q["query"])
            q["is_select"] = g.ok
            if not g.ok:
                q["analysis_note"] = ("Not analysed: " + "; ".join(g.errors[:2]) +
                                      " (only read queries over the agent's schemas are analysed)")
                continue
            q["lint"] = [f.as_dict() for f in lint_sql(g.sql)]
            if not generic_ok and "$" in g.sql:
                q["analysis_note"] = "Parameterised query: generic plans need PostgreSQL 16+."
                continue
            try:
                pa = PlanAnalysis(self.db.explain(g.sql, generic="$" in g.sql), table_rows)
                q["plan"] = {"metrics": pa.metrics, "findings": [f.as_dict() for f in pa.findings],
                             "text": pa.text_tree(25)}
                adv = self.advisor.advise(g.sql, pa, generic="$" in g.sql)
                q["index_advice"] = {k: adv.get(k) for k in ("recommended", "cost_before", "cost_after", "gain_pct", "note")}
                for r in adv.get("recommended", []):
                    e = rollup.setdefault(r["ddl"], {"ddl": r["ddl"], "table": r["table"], "queries": [],
                                                     "weighted_exec_ms": 0.0, "est_size_mb": r.get("est_size_mb")})
                    e["queries"].append(q["queryid"])
                    gain = r.get("gain_pct_alone")
                    # unverified (no HypoPG): rank by the query's time with a conservative 50% assumption
                    e["weighted_exec_ms"] += float(q["total_exec_time"] or 0) * ((gain if gain is not None else 50) / 100.0)
                    e["verified"] = gain is not None
            except psycopg.Error as e:
                q["analysis_note"] = f"could not plan: {str(e).splitlines()[0]}"
        recs = sorted(rollup.values(), key=lambda x: -x["weighted_exec_ms"])
        for r in recs:
            r["weighted_exec_ms"] = round(r["weighted_exec_ms"], 1)
        return {"available": True, "order_by": order_by, "top_queries": top,
                "workload_index_recommendations": recs, "table_access": self.table_access()}

    def table_access(self) -> list[dict]:
        """Tables read mostly by sequential scans (classic missing-index signal)."""
        return self.db.fetch_dicts(
            """
            SELECT schemaname || '.' || relname AS table, seq_scan, seq_tup_read, COALESCE(idx_scan, 0) AS idx_scan,
                   n_live_tup, round((seq_tup_read::numeric / NULLIF(seq_scan, 0)), 0) AS avg_rows_per_seq_scan,
                   round((100.0 * seq_scan / NULLIF(seq_scan + COALESCE(idx_scan, 0), 0))::numeric, 1) AS seq_scan_pct
            FROM pg_stat_user_tables
            WHERE schemaname = ANY(%s) AND n_live_tup > 10000 AND seq_scan > 0
            ORDER BY seq_tup_read DESC LIMIT 15""", (self.schema.schemas,))
