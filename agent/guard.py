"""SQL firewall  (layer 3 of 3 of read-only enforcement).

Validates any SQL before it reaches the database - whether it was written by the LLM
or pasted by a user:
  * exactly ONE statement, and it must be a query (SELECT / WITH ... SELECT / set ops / VALUES)
  * no DML/DDL/DCL/transaction control anywhere in the tree (incl. data-modifying CTEs)
  * no SELECT ... INTO, no FOR UPDATE/SHARE row locks
  * no dangerous functions (sleep, file access, dblink, advisory locks, xid assignment,
    query_to_xml(text) which would run arbitrary SQL, ...)
  * only tables from the allowed schemas (catalog snooping is blocked for data queries)
The DB role (layer 1) and READ ONLY transactions (layer 2) still apply if anything slips past.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

MAX_SQL_LENGTH = 20000

_FORBIDDEN_NODES: tuple[type, ...] = tuple(
    getattr(exp, n) for n in (
        "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "TruncateTable",
        "Command", "Transaction", "Commit", "Rollback", "Set", "Copy", "Grant", "Revoke",
        "Comment", "Analyze", "Use", "Pragma", "Kill", "Refresh", "Cache", "Uncache", "LoadData",
        "Into", "Lock",
    ) if hasattr(exp, n)
)

_ALLOWED_ROOTS: tuple[type, ...] = (exp.Select, exp.SetOperation, exp.Values, exp.Subquery)

# exact names
_BLOCKED_FUNCS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "set_config", "nextval", "setval", "currval", "lastval",
    "pg_read_file", "pg_read_binary_file", "pg_stat_file", "pg_file_write", "pg_file_rename",
    "pg_file_unlink", "pg_notify", "txid_current", "pg_current_xact_id", "pg_export_snapshot",
    "query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "cursor_to_xml",
    "cursor_to_xmlschema", "table_to_xml", "table_to_xmlschema", "table_to_xml_and_xmlschema",
    "schema_to_xml", "database_to_xml", "pg_switch_wal", "pg_promote", "pg_create_restore_point",
    "pg_import_system_collations", "pg_stat_reset", "pg_stat_reset_shared",
    "pg_stat_reset_single_table_counters", "pg_stat_reset_single_function_counters",
    "pg_stat_statements_reset", "pg_log_backend_memory_contexts", "make_interval_sleep",
    "pg_try_advisory_lock", "pg_advisory_lock",
}
# prefixes
_BLOCKED_PREFIXES = (
    "pg_advisory", "pg_try_advisory", "lo_", "dblink", "pg_ls_", "pg_logical_", "pg_replication_",
    "pg_create_", "pg_drop_", "pg_backup_", "pg_start_backup", "pg_stop_backup", "binary_upgrade_",
    "hypopg", "pg_wal_replay", "pg_copy_", "pg_stat_reset",
)

_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(insert|update|delete|merge|create|drop|alter|truncate|grant|revoke|copy|vacuum|analyze|"
    r"reindex|cluster|refresh|comment|call|do|execute|prepare|deallocate|listen|notify|unlisten|"
    r"lock|set|reset|begin|commit|rollback|savepoint|release|checkpoint|discard|load|import|"
    r"security|owner|into)\b",
    re.I,
)


@dataclass
class GuardResult:
    ok: bool
    sql: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    parsed_with: str = "sqlglot"

    def as_dict(self) -> dict:
        return {"ok": self.ok, "errors": self.errors, "warnings": self.warnings,
                "tables": self.tables, "parsed_with": self.parsed_with}


def _strip_literals_and_comments(sql: str) -> str:
    """Remove string literals, quoted identifiers, dollar-quoted strings and comments."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                j = sql.find(tag, i + len(tag))
                i = n if j < 0 else j + len(tag)
                out.append(" '' ")
                continue
        if c in ("'", '"'):
            q, j = c, i + 1
            while j < n:
                if sql[j] == q and j + 1 < n and sql[j + 1] == q:
                    j += 2
                    continue
                if sql[j] == q:
                    break
                j += 1
            i = j + 1
            out.append(" '' " if q == "'" else ' "x" ')
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _func_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.this).lower()
    try:
        return (node.sql_name() or "").lower()
    except Exception:
        return node.key.lower()


class SQLGuard:
    def __init__(self, allowed_schemas: list[str] | None = None,
                 known_tables: set[str] | None = None, default_schema: str | None = None):
        """known_tables: lower-case 'schema.table' names the query may reference."""
        self.allowed_schemas = {s.lower() for s in (allowed_schemas or [])}
        self.known_tables = {t.lower() for t in (known_tables or set())}
        self.default_schema = (default_schema or (allowed_schemas or ["public"])[0]).lower()

    def set_known_tables(self, tables: set[str]) -> None:
        self.known_tables = {t.lower() for t in tables}

    # ------------------------------------------------------------------ public
    def check(self, sql: str) -> GuardResult:
        sql = (sql or "").strip()
        res = GuardResult(ok=False, sql=sql)
        if not sql:
            res.errors.append("empty SQL")
            return res
        if len(sql) > MAX_SQL_LENGTH:
            res.errors.append(f"SQL longer than {MAX_SQL_LENGTH} characters")
            return res
        if "\x00" in sql:
            res.errors.append("NUL byte in SQL")
            return res
        sql = re.sub(r"[;\s]+$", "", sql)
        res.sql = sql

        # statement count from a literal/comment-free copy (independent of the parser)
        bare = _strip_literals_and_comments(sql)
        if ";" in bare:
            res.errors.append("multiple statements are not allowed")
            return res

        try:
            stmts = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
        except (ParseError, Exception) as e:  # noqa: BLE001 - sqlglot can raise various errors
            return self._fallback_check(sql, bare, res, f"{type(e).__name__}: {str(e)[:160]}")

        if len(stmts) != 1:
            res.errors.append("exactly one statement is required")
            return res
        root = stmts[0]
        if not isinstance(root, _ALLOWED_ROOTS):
            res.errors.append(f"only read queries are allowed (got {root.key.upper()})")
            return res

        for node in root.walk():
            if isinstance(node, _FORBIDDEN_NODES):
                what = "SELECT ... INTO" if isinstance(node, exp.Into) else (
                    "row locking (FOR UPDATE/SHARE)" if isinstance(node, exp.Lock) else node.key.upper())
                res.errors.append(f"forbidden operation: {what}")
            elif isinstance(node, exp.Func):
                name = _func_name(node)
                if name in _BLOCKED_FUNCS or name.startswith(_BLOCKED_PREFIXES):
                    res.errors.append(f"function not allowed: {name}()")

        # tables
        cte_names = {c.alias_or_name.lower() for c in root.find_all(exp.CTE)}
        tables = set()
        for t in root.find_all(exp.Table):
            if not isinstance(t.this, exp.Identifier):
                continue  # table function such as generate_series(...) / unnest(...)
            name = t.name.lower()
            schema = (t.db or "").lower()
            if not schema and name in cte_names:
                continue
            full = f"{schema or self.default_schema}.{name}"
            if schema and self.allowed_schemas and schema not in self.allowed_schemas:
                res.errors.append(f"schema '{schema}' is not allowed (allowed: {', '.join(sorted(self.allowed_schemas))})")
                continue
            if self.known_tables and full not in self.known_tables:
                # unqualified pg_* / information_schema objects resolve to the catalog
                res.errors.append(f"unknown or non-permitted table: {t.sql(dialect='postgres')}")
                continue
            tables.add(full)
        res.tables = sorted(tables)

        if any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star))
               for s in root.find_all(exp.Select) for p in s.expressions):
            res.warnings.append("SELECT * returns every column; list only the columns you need")
        res.ok = not res.errors
        res.errors = list(dict.fromkeys(res.errors))
        return res

    # ------------------------------------------------------------------ fallback
    def _fallback_check(self, sql: str, bare: str, res: GuardResult, why: str) -> GuardResult:
        """Conservative keyword-based check when sqlglot cannot parse valid PostgreSQL syntax."""
        res.parsed_with = "fallback-lexer"
        res.warnings.append(f"parser could not fully parse the SQL ({why}); used strict keyword check")
        first = re.match(r"\s*\(*\s*(\w+)", bare)
        if not first or first.group(1).lower() not in ("select", "with", "values", "table"):
            res.errors.append("only read queries (SELECT / WITH / VALUES) are allowed")
        kw = sorted({m.group(1).lower() for m in _FORBIDDEN_KEYWORDS.finditer(bare)})
        # 'set' is legal in e.g. "character set"/"SETOF"? keep strict: any hit is rejected
        if kw:
            res.errors.append("forbidden keyword(s): " + ", ".join(kw))
        for m in re.finditer(r"\b([a-z_][a-z0-9_]*)\s*\(", bare, re.I):
            name = m.group(1).lower()
            if name in _BLOCKED_FUNCS or name.startswith(_BLOCKED_PREFIXES):
                res.errors.append(f"function not allowed: {name}()")
        if re.search(r"\bfor\s+(update|share|no\s+key\s+update|key\s+share)\b", bare, re.I):
            res.errors.append("row locking (FOR UPDATE/SHARE) is not allowed")
        if re.search(r"\b(pg_catalog|information_schema)\s*\.", bare, re.I) or re.search(r"\bpg_(stat|class|authid|roles|user|shadow)", bare, re.I):
            res.errors.append("catalog access is not allowed in data queries")
        res.errors = list(dict.fromkeys(res.errors))
        res.ok = not res.errors
        return res
