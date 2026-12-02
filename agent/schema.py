"""Schema introspection, schema linking and prompt rendering."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .db import ReadOnlyDatabase


@dataclass
class Column:
    name: str
    type: str
    nullable: bool
    comment: str | None = None
    n_distinct: float | None = None
    sample_values: list[str] = field(default_factory=list)
    avg_width: int | None = None


@dataclass
class Index:
    name: str
    columns: list[str]
    definition: str
    unique: bool
    primary: bool
    size_bytes: int
    scans: int
    method: str


@dataclass
class ForeignKey:
    columns: list[str]
    ref_table: str  # schema.table
    ref_columns: list[str]


@dataclass
class Table:
    schema: str
    name: str
    comment: str | None
    est_rows: int
    size_bytes: int
    columns: list[Column] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}"

    def column(self, name: str) -> Column | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None


def _tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        out.add(w)
        if len(w) > 3 and w.endswith("ies"):
            out.add(w[:-3] + "y")
        elif len(w) > 3 and w.endswith("es"):
            out.add(w[:-2])
        if len(w) > 2 and w.endswith("s"):
            out.add(w[:-1])
    return out


# business words -> table hints (helps schema linking for vague questions)
_SYNONYMS = {
    "revenue": {"order", "order_item", "payment"}, "sales": {"order", "order_item"},
    "sold": {"order_item"}, "buyer": {"customer"}, "client": {"customer"}, "user": {"customer"},
    "stock": {"inventory"}, "rating": {"review"}, "complaint": {"support_ticket"},
    "ticket": {"support_ticket"}, "spend": {"order"}, "purchase": {"order"},
    "item": {"product", "order_item"}, "country": {"customer", "order"}, "brand": {"product"},
}


class SchemaIntrospector:
    def __init__(self, db: ReadOnlyDatabase, schemas: list[str], ttl_s: int = 600):
        self.db = db
        self.schemas = schemas
        self.ttl_s = ttl_s
        self._cache: dict[str, Table] | None = None
        self._loaded_at = 0.0

    # ------------------------------------------------------------------ loading
    def tables(self, refresh: bool = False) -> dict[str, Table]:
        if refresh or self._cache is None or time.time() - self._loaded_at > self.ttl_s:
            self._cache = self._load()
            self._loaded_at = time.time()
        return self._cache

    def _load(self) -> dict[str, Table]:
        sch = self.schemas
        tabs = {}
        for r in self.db.fetch_dicts(
            """
            SELECT n.nspname AS schema, c.relname AS name, obj_description(c.oid, 'pg_class') AS comment,
                   GREATEST(c.reltuples, 0)::bigint AS est_rows, pg_total_relation_size(c.oid) AS size_bytes
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(%s) AND c.relkind IN ('r','p','v','m','f')
              AND has_table_privilege(c.oid, 'SELECT')
            ORDER BY 1, 2""", (sch,)):
            t = Table(r["schema"], r["name"], r["comment"], int(r["est_rows"] or 0), int(r["size_bytes"] or 0))
            tabs[t.fqn] = t

        for r in self.db.fetch_dicts(
            """
            SELECT n.nspname AS schema, c.relname AS tbl, a.attname AS col,
                   format_type(a.atttypid, a.atttypmod) AS type, NOT a.attnotnull AS nullable,
                   col_description(c.oid, a.attnum) AS comment,
                   s.n_distinct, s.avg_width,
                   CASE WHEN s.n_distinct BETWEEN 1 AND 30 OR (s.n_distinct < 0 AND s.n_distinct > -0.0005)
                        THEN (s.most_common_vals::text) END AS mcv
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.relname AND s.attname = a.attname
            WHERE n.nspname = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r','p','v','m','f')
            ORDER BY n.nspname, c.relname, a.attnum""", (sch,)):
            t = tabs.get(f"{r['schema']}.{r['tbl']}")
            if not t:
                continue
            samples = []
            if r["mcv"] and (r["type"] == "text" or r["type"].startswith(("character", "varchar"))):
                samples = [v.strip('"') for v in _split_pg_array(r["mcv"])][:20]
            t.columns.append(Column(r["col"], r["type"], bool(r["nullable"]), r["comment"],
                                    r["n_distinct"], samples, r["avg_width"]))

        for r in self.db.fetch_dicts(
            """
            SELECT n.nspname AS schema, c.relname AS tbl, con.contype,
                   ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY k(n, o)
                         JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.n ORDER BY k.o) AS cols,
                   rn.nspname || '.' || rc.relname AS ref_table,
                   ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY k(n, o)
                         JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.n ORDER BY k.o) AS ref_cols
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_class rc ON rc.oid = con.confrelid LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
            WHERE n.nspname = ANY(%s) AND con.contype IN ('p','f')""", (sch,)):
            t = tabs.get(f"{r['schema']}.{r['tbl']}")
            if not t:
                continue
            if r["contype"] == "p":
                t.primary_key = r["cols"]
            else:
                t.foreign_keys.append(ForeignKey(r["cols"], r["ref_table"], r["ref_cols"]))

        for r in self.db.fetch_dicts(
            """
            SELECT n.nspname AS schema, c.relname AS tbl, i.relname AS name, pg_get_indexdef(x.indexrelid) AS def,
                   x.indisunique AS uniq, x.indisprimary AS prim, pg_relation_size(x.indexrelid) AS size_bytes,
                   COALESCE(s.idx_scan, 0) AS scans, am.amname AS method,
                   ARRAY(SELECT CASE WHEN k.n = 0 THEN 'expr' ELSE a.attname END
                         FROM unnest(x.indkey::int2[]) WITH ORDINALITY k(n, o)
                         LEFT JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.n
                         WHERE k.o <= x.indnkeyatts ORDER BY k.o) AS cols
            FROM pg_index x
            JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class c ON c.oid = x.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_am am ON am.oid = i.relam
            LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = x.indexrelid
            WHERE n.nspname = ANY(%s)""", (sch,)):
            t = tabs.get(f"{r['schema']}.{r['tbl']}")
            if t:
                t.indexes.append(Index(r["name"], r["cols"], r["def"], r["uniq"], r["prim"],
                                       int(r["size_bytes"] or 0), int(r["scans"] or 0), r["method"]))
        return tabs

    def known_table_names(self) -> set[str]:
        return set(self.tables().keys())

    def sqlglot_schema(self) -> dict:
        """{schema: {table: {column: type}}} for sqlglot's qualifier / lineage."""
        out: dict = {}
        for t in self.tables().values():
            out.setdefault(t.schema, {})[t.name] = {c.name: c.type for c in t.columns}
        return out

    # ------------------------------------------------------------------ linking
    def link(self, question: str, max_tables: int = 8) -> list[Table]:
        """Pick the tables most relevant to a natural-language question (+ FK neighbours)."""
        tabs = self.tables()
        if len(tabs) <= max_tables:
            return list(tabs.values())
        q = _tokens(question)
        for w in list(q):
            q |= _SYNONYMS.get(w, set())
        scores: dict[str, float] = {}
        for fqn, t in tabs.items():
            s = 0.0
            name_toks = _tokens(t.name.replace("_", " ")) | {t.name, t.name.rstrip("s")}
            s += 3.0 * len(q & name_toks)
            for c in t.columns:
                ct = _tokens(c.name.replace("_", " "))
                s += 1.0 * len(q & ct)
                if c.sample_values and q & _tokens(" ".join(c.sample_values)):
                    s += 1.5
            s += 0.5 * len(q & _tokens(t.comment or ""))
            scores[fqn] = s
        ranked = [f for f, s in sorted(scores.items(), key=lambda kv: -kv[1]) if s > 0][:max_tables]
        if not ranked:  # nothing matched: give the biggest tables
            ranked = [t.fqn for t in sorted(tabs.values(), key=lambda t: -t.est_rows)][:max_tables]
        chosen = list(dict.fromkeys(ranked))
        # add FK neighbours of chosen tables (bridge tables matter for joins)
        for fqn in list(chosen):
            for fk in tabs[fqn].foreign_keys:
                if fk.ref_table in tabs and fk.ref_table not in chosen and len(chosen) < max_tables + 3:
                    chosen.append(fk.ref_table)
        return [tabs[f] for f in chosen]

    # ------------------------------------------------------------------ rendering
    @staticmethod
    def render(tables: list[Table], with_indexes: bool = True) -> str:
        lines = []
        for t in tables:
            hdr = f"TABLE {t.fqn}  (~{t.est_rows:,} rows)"
            if t.comment:
                hdr += f"  -- {t.comment}"
            lines.append(hdr)
            fk_map = {fk.columns[0]: f"{fk.ref_table}.{fk.ref_columns[0]}" for fk in t.foreign_keys if len(fk.columns) == 1}
            for c in t.columns:
                bits = [f"  {c.name} {c.type}"]
                if c.name in t.primary_key:
                    bits.append("PK")
                if not c.nullable and c.name not in t.primary_key:
                    bits.append("NOT NULL")
                if c.name in fk_map:
                    bits.append(f"-> {fk_map[c.name]}")
                extra = []
                if c.comment:
                    extra.append(c.comment)
                if c.sample_values:
                    extra.append("values: " + ", ".join(c.sample_values[:15]))
                line = " ".join(bits)
                if extra:
                    line += "  -- " + "; ".join(extra)
                lines.append(line)
            if with_indexes and t.indexes:
                lines.append("  indexes: " + "; ".join(
                    f"{i.name}({', '.join(i.columns)}){' UNIQUE' if i.unique else ''}" for i in t.indexes))
            lines.append("")
        return "\n".join(lines).strip()

    def as_json(self) -> list[dict]:
        out = []
        for t in self.tables().values():
            out.append({
                "table": t.fqn, "comment": t.comment, "est_rows": t.est_rows, "size_bytes": t.size_bytes,
                "primary_key": t.primary_key,
                "columns": [{"name": c.name, "type": c.type, "nullable": c.nullable, "comment": c.comment,
                             "values": c.sample_values} for c in t.columns],
                "foreign_keys": [{"columns": f.columns, "ref_table": f.ref_table, "ref_columns": f.ref_columns}
                                 for f in t.foreign_keys],
                "indexes": [{"name": i.name, "columns": i.columns, "unique": i.unique, "primary": i.primary,
                             "size_bytes": i.size_bytes, "scans": i.scans, "definition": i.definition}
                            for i in t.indexes],
            })
        return out


def _split_pg_array(text: str) -> list[str]:
    """Split a PostgreSQL array literal like {a,"b c",d}."""
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    out, cur, q = [], [], False
    for ch in text:
        if ch == '"':
            q = not q
            continue
        if ch == "," and not q:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out
