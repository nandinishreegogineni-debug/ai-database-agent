"""Read-only PostgreSQL access layer  (layer 2 of 3 of read-only enforcement).

Every statement the agent runs goes through `ReadOnlyDatabase.ro_tx()`, which:
  * opens `BEGIN ... READ ONLY` (the server rejects any write inside it),
  * applies a per-transaction statement_timeout / lock_timeout,
  * ALWAYS ends with ROLLBACK, so nothing can ever be committed.
On top of that the pool's sessions are forced to default_transaction_read_only=on,
and `verify_readonly_role()` refuses to run if the login role has any write privilege.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import json
import re
import statistics
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import psycopg
from psycopg_pool import ConnectionPool

# GUCs the tuner may change *for one read-only transaction* to run what-if experiments.
_SETTABLE_GUCS = {
    "work_mem", "hash_mem_multiplier", "jit", "random_page_cost", "seq_page_cost",
    "effective_cache_size", "max_parallel_workers_per_gather", "enable_seqscan",
    "enable_indexscan", "enable_bitmapscan", "enable_hashjoin", "enable_mergejoin",
    "enable_nestloop", "enable_sort", "enable_hashagg", "enable_material",
    "plan_cache_mode", "default_statistics_target", "join_collapse_limit", "from_collapse_limit",
}
_GUC_VALUE_RE = re.compile(r"^[A-Za-z0-9_.]{1,32}$")


class ReadOnlyViolation(RuntimeError):
    """Raised when the configured DB role is able to write."""


@dataclass
class QueryResult:
    columns: list[str]
    column_types: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float
    notices: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "columns": self.columns,
            "column_types": self.column_types,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


def jsonable(v: Any) -> Any:
    """Convert DB values to JSON-friendly Python values."""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else str(v)
    if isinstance(v, decimal.Decimal):
        return float(v) if v.is_finite() and abs(v) < 1e15 else str(v)
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, _dt.timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(v).hex()[:200]
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    return str(v)


class ReadOnlyDatabase:
    def __init__(self, dsn: str, *, statement_timeout_ms: int = 30000, pool_size: int = 5,
                 schemas: list[str] | None = None):
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self.schemas = schemas or ["public"]

        def _configure(conn: psycopg.Connection) -> None:
            # Session-level guard rails (in addition to the per-transaction READ ONLY).
            conn.execute("SET default_transaction_read_only = on")
            conn.execute("SET idle_in_transaction_session_timeout = '60s'")
            conn.execute(f"SET statement_timeout = {int(statement_timeout_ms)}")

        self.pool = ConnectionPool(
            dsn, min_size=1, max_size=pool_size, open=True, configure=_configure,
            # prepare_threshold=None: never auto-prepare (EXPLAIN GENERIC_PLAN texts contain $n, and
            # server-side prepared statements break behind PgBouncer in transaction mode)
            kwargs={"autocommit": True, "application_name": "ai-db-tuning-agent", "prepare_threshold": None},
        )
        self.pool.wait(timeout=15)
        self._ext_cache: dict[str, bool] = {}
        self.server_version_num = int(self.scalar("SHOW server_version_num"))

    # ------------------------------------------------------------------ plumbing
    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def ro_tx(self, timeout_ms: int | None = None,
              settings: dict[str, str] | None = None) -> Iterator[psycopg.Cursor]:
        """A READ ONLY, REPEATABLE READ transaction that is always rolled back."""
        timeout = int(timeout_ms or self.statement_timeout_ms)
        with self.pool.connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = {timeout}")
                cur.execute("SET LOCAL lock_timeout = '2s'")
                for k, v in (settings or {}).items():
                    k = k.lower().strip()
                    v = str(v).strip()
                    if k not in _SETTABLE_GUCS or not _GUC_VALUE_RE.match(v):
                        raise ValueError(f"setting {k}={v!r} is not allowed in what-if experiments")
                    cur.execute(f"SET LOCAL {k} = '{v}'")
                yield cur
            finally:
                try:
                    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                        conn.execute("ROLLBACK")
                except Exception:  # broken connection -> let the pool discard it
                    pass
                cur.close()

    def scalar(self, sql: str, params: Any = None) -> Any:
        with self.ro_tx() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return row[0] if row else None

    def fetch_dicts(self, sql: str, params: Any = None, timeout_ms: int | None = None) -> list[dict]:
        """Internal catalog / monitoring queries (fixed SQL written by us)."""
        with self.ro_tx(timeout_ms) as cur:
            cur.execute(sql, params)
            cols = [d.name for d in cur.description]
            return [{c: jsonable(v) for c, v in zip(cols, r)} for r in cur.fetchall()]

    # ------------------------------------------------------------------ safety
    def verify_readonly_role(self) -> dict:
        """Inspect the login role. Returns a report; `ok` is False if it can write anything."""
        rep = self.fetch_dicts(
            """
            SELECT current_user AS role, r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolbypassrls,
                   r.rolreplication,
                   has_database_privilege(current_database(), 'CREATE') AS db_create,
                   has_database_privilege(current_database(), 'TEMP')   AS db_temp,
                   current_setting('default_transaction_read_only')     AS default_ro,
                   pg_is_in_recovery()                                  AS is_replica
            FROM pg_roles r WHERE r.rolname = current_user
            """
        )[0]
        writable = self.fetch_dicts(
            """
            SELECT n.nspname || '.' || c.relname AS rel,
                   array_remove(ARRAY[
                     CASE WHEN has_table_privilege(c.oid, 'INSERT')   THEN 'INSERT' END,
                     CASE WHEN has_table_privilege(c.oid, 'UPDATE')   THEN 'UPDATE' END,
                     CASE WHEN has_table_privilege(c.oid, 'DELETE')   THEN 'DELETE' END,
                     CASE WHEN has_table_privilege(c.oid, 'TRUNCATE') THEN 'TRUNCATE' END], NULL) AS privs
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r','p','v','m','f')
              AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%%'
              AND (has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE')
                   OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE'))
            LIMIT 20
            """
        )
        schema_create = self.fetch_dicts(
            """SELECT nspname FROM pg_namespace
               WHERE has_schema_privilege(oid, 'CREATE') AND nspname NOT LIKE 'pg_%%'
                 AND nspname <> 'information_schema'"""
        )
        problems = []
        if rep["rolsuper"]:
            problems.append("role is SUPERUSER")
        for flag, msg in (("rolcreaterole", "CREATEROLE"), ("rolcreatedb", "CREATEDB"),
                          ("rolbypassrls", "BYPASSRLS"), ("rolreplication", "REPLICATION"),
                          ("db_create", "CREATE on database")):
            if rep[flag]:
                problems.append(f"role has {msg}")
        if writable:
            problems.append("write privileges on: " + ", ".join(
                f"{w['rel']}({','.join(w['privs'])})" for w in writable))
        if schema_create:
            problems.append("CREATE privilege on schemas: " + ", ".join(s["nspname"] for s in schema_create))
        warnings = []
        if rep["db_temp"]:
            warnings.append("role can create TEMP tables (REVOKE TEMP ON DATABASE ... FROM PUBLIC)")
        if rep["default_ro"] != "on":
            warnings.append("default_transaction_read_only is off at role level (the agent forces it per session)")
        rep.update({"ok": not problems, "problems": problems, "warnings": warnings})
        return rep

    def has_extension(self, name: str) -> bool:
        if name not in self._ext_cache:
            self._ext_cache[name] = bool(self.scalar(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = %s)", (name,)))
        return self._ext_cache[name]

    # ------------------------------------------------------------------ user queries
    def run_query(self, sql: str, max_rows: int = 500, timeout_ms: int | None = None) -> QueryResult:
        """Execute an (already guarded) SELECT through a server-side cursor, fetching <= max_rows."""
        t0 = time.perf_counter()
        with self.ro_tx(timeout_ms) as cur:
            conn = cur.connection
            with conn.cursor(name=f"agent_{uuid.uuid4().hex[:12]}") as scur:
                scur.itersize = min(max_rows + 1, 2000)
                scur.execute(sql)
                rows = scur.fetchmany(max_rows + 1)
                desc = scur.description or []
            elapsed = (time.perf_counter() - t0) * 1000
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        type_names = []
        for d in desc:
            try:
                info = psycopg.adapters.types.get(d.type_code)
                type_names.append(info.name if info else str(d.type_code))
            except Exception:
                type_names.append(str(d.type_code))
        return QueryResult(
            columns=[d.name for d in desc], column_types=type_names,
            rows=[[jsonable(v) for v in r] for r in rows],
            row_count=len(rows), truncated=truncated, elapsed_ms=elapsed,
        )

    # ------------------------------------------------------------------ EXPLAIN
    def explain(self, sql: str, *, analyze: bool = False, generic: bool = False,
                settings: dict[str, str] | None = None, hypo_indexes: list[str] | None = None,
                timeout_ms: int | None = None) -> dict:
        """Return the EXPLAIN (FORMAT JSON) document for `sql`.

        analyze=True executes the statement (inside the READ ONLY transaction).
        generic=True plans a parameterised statement ($1, $2 ...) - PostgreSQL 16+.
        hypo_indexes: CREATE INDEX statements to simulate with HypoPG (never built).
        """
        opts = ["FORMAT JSON", "VERBOSE", "SETTINGS"]
        if analyze:
            opts += ["ANALYZE", "BUFFERS", "TIMING"]
            if self.server_version_num >= 130000:
                opts.append("WAL")
        if generic:
            opts.append("GENERIC_PLAN")
        with self.ro_tx(timeout_ms, settings) as cur:
            hypo_info = self._create_hypo(cur, hypo_indexes or [])
            try:
                cur.execute(f"EXPLAIN ({', '.join(opts)}) {sql}")
                doc = cur.fetchone()[0]
            finally:
                if hypo_indexes:
                    cur.execute("SELECT hypopg_reset()")
        doc = doc[0] if isinstance(doc, list) else doc
        if hypo_info:
            doc["_hypothetical_indexes"] = hypo_info
        return doc

    def _create_hypo(self, cur: psycopg.Cursor, ddls: list[str]) -> list[dict]:
        out = []
        if not ddls:
            return out
        cur.execute("SELECT hypopg_reset()")
        for ddl in ddls:
            cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (ddl,))
            oid, name = cur.fetchone()
            cur.execute("SELECT hypopg_relation_size(%s)", (oid,))
            size = cur.fetchone()[0]
            out.append({"ddl": ddl, "oid": oid, "hypo_name": name, "est_size_bytes": int(size or 0)})
        return out

    def plan_costs_with_hypo(self, sql: str, index_sets: list[list[str]], generic: bool = False,
                             timeout_ms: int | None = None) -> list[dict]:
        """Planner what-if: for each set of hypothetical indexes, return total cost and the
        hypothetical index names the plan actually uses.  One transaction for all sets."""
        results = []
        opt = "FORMAT JSON" + (", GENERIC_PLAN" if generic else "")
        with self.ro_tx(timeout_ms) as cur:
            for ddls in index_sets:
                rec: dict[str, Any] = {"ddls": ddls}
                cur.execute("SAVEPOINT sp")
                try:
                    info = self._create_hypo(cur, ddls)
                    cur.execute(f"EXPLAIN ({opt}) {sql}")
                    plan = cur.fetchone()[0][0]["Plan"]
                    cur.execute("RELEASE SAVEPOINT sp")
                    used: set = set()
                    _collect_index_names(plan, used)
                    rec.update({
                        "total_cost": plan["Total Cost"],
                        "used": [i for i in info if i["hypo_name"] in used],
                        "info": info,
                        "plan": plan,
                    })
                except psycopg.Error as e:
                    cur.execute("ROLLBACK TO SAVEPOINT sp")
                    rec["error"] = str(e).strip().splitlines()[0]
                finally:
                    cur.execute("SELECT hypopg_reset()")
                results.append(rec)
        return results

    # ------------------------------------------------------------------ verification
    def benchmark(self, sql: str, runs: int = 3, settings: dict[str, str] | None = None,
                  timeout_ms: int | None = None) -> dict:
        """Median server-side execution time over `runs` (after one warm-up run)."""
        times = []
        with self.ro_tx(timeout_ms, settings) as cur:
            for i in range(runs + 1):
                cur.execute(f"EXPLAIN (ANALYZE, TIMING OFF, BUFFERS, FORMAT JSON) {sql}")
                doc = cur.fetchone()[0][0]
                if i > 0:  # skip warm-up
                    times.append(doc["Execution Time"])
        return {"median_ms": round(statistics.median(times), 3), "runs_ms": [round(t, 3) for t in times]}

    def result_fingerprint(self, sql: str, timeout_ms: int | None = None) -> dict:
        """Order-insensitive fingerprint of the full result multiset (used to prove rewrites
        return exactly the same rows)."""
        q = (f"SELECT count(*) AS n, "
             f"md5(coalesce(string_agg(h, ',' ORDER BY h), '')) AS fp "
             f"FROM (SELECT md5(_q::text) AS h FROM ({sql}) AS _q) AS _f")
        with self.ro_tx(timeout_ms) as cur:
            cur.execute(q)
            n, fp = cur.fetchone()
        return {"rows": int(n), "fingerprint": fp}


def _collect_index_names(node: dict, out: set) -> None:
    if "Index Name" in node:
        out.add(node["Index Name"])
    for ch in node.get("Plans", []) or []:
        _collect_index_names(ch, out)


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=jsonable)
