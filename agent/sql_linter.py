"""Static SQL anti-pattern detection (AST based, via sqlglot)."""
from __future__ import annotations

import sqlglot
from sqlglot import exp

from .plan_analyzer import Finding

_CMP = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def _has_column(e: exp.Expression) -> bool:
    return e.find(exp.Column) is not None


def _is_constantish(e: exp.Expression) -> bool:
    """No column references -> constant / parameter / CURRENT_DATE expression."""
    return not _has_column(e) and e.find(exp.Select) is None


def _wrapped_column(e: exp.Expression) -> exp.Column | None:
    """Column hidden inside a function or cast (e.g. EXTRACT(YEAR FROM col), col::date, lower(col))."""
    if isinstance(e, exp.Column):
        return None
    if isinstance(e, (exp.Func, exp.Cast, exp.TryCast)) or isinstance(e, exp.Binary):
        cols = list(e.find_all(exp.Column))
        if len(cols) == 1:
            return cols[0]
    return None


def lint_sql(sql: str) -> list[Finding]:
    try:
        root = sqlglot.parse_one(sql, read="postgres")
    except Exception:  # noqa: BLE001
        return []
    out: list[Finding] = []
    F = out.append
    seen: set[tuple] = set()

    def add(f: Finding) -> None:
        key = (f.code, f.title)
        if key not in seen:
            seen.add(key)
            F(f)

    for sel in root.find_all(exp.Select):
        # SELECT *
        for p in sel.expressions:
            if isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)):
                add(Finding("SELECT_STAR", "low", "SELECT * fetches every column",
                            "Wider rows mean more I/O and prevent index-only scans.",
                            "List only the columns you need."))
        # correlated scalar subqueries in the projection
        for p in sel.expressions:
            for sub in p.find_all(exp.Subquery):
                inner = sub.this
                if isinstance(inner, exp.Select) and _is_correlated(inner, sel):
                    add(Finding("CORRELATED_SUBQUERY", "medium", "Correlated subquery in the SELECT list",
                                f"`{sub.sql(dialect='postgres')[:120]}` runs once per output row.",
                                "Rewrite as a LEFT JOIN to a pre-aggregated derived table or LEFT JOIN LATERAL."))
        # DISTINCT over joins
        if sel.args.get("distinct") and sel.args.get("joins"):
            add(Finding("DISTINCT_JOIN", "low", "DISTINCT combined with JOINs",
                        "DISTINCT is often used to hide row multiplication caused by a join.",
                        "Use EXISTS for existence checks or aggregate before joining."))
        # implicit joins (comma joins) without predicate
        for j in sel.args.get("joins") or []:
            if not j.args.get("on") and not j.args.get("using") and (j.args.get("kind") or "").upper() != "CROSS" \
                    and not isinstance(j.this, (exp.Unnest, exp.Lateral)) and not j.args.get("side") \
                    and isinstance(j.this, exp.Table) and j.this.find(exp.Anonymous) is None:
                add(Finding("IMPLICIT_JOIN", "medium", "Comma / implicit join",
                            f"`{j.this.sql(dialect='postgres')}` is joined without ON; a missing predicate creates a cartesian product.",
                            "Use explicit JOIN ... ON."))
        # OFFSET pagination
        off = sel.args.get("offset")
        if off is not None:
            try:
                v = int(off.expression.name)
                if v >= 1000:
                    add(Finding("LARGE_OFFSET", "medium", f"OFFSET {v} pagination",
                                "PostgreSQL still reads and discards every skipped row.",
                                "Use keyset pagination: WHERE (sort_col, id) > (:last_sort, :last_id) ORDER BY sort_col, id LIMIT n."))
            except (AttributeError, ValueError):
                pass
        # ORDER BY random()
        order = sel.args.get("order")
        if order is not None and any(isinstance(o.this, exp.Rand) or
                                     (isinstance(o.this, exp.Anonymous) and str(o.this.this).lower() == "random")
                                     for o in order.expressions):
            add(Finding("ORDER_BY_RANDOM", "medium", "ORDER BY random()",
                        "Sorts the entire input to pick a few rows.",
                        "Use TABLESAMPLE SYSTEM / BERNOULLI, or pick random ids from the key range."))
        # HAVING without aggregate
        hav = sel.args.get("having")
        if hav is not None and hav.find(exp.AggFunc) is None:
            add(Finding("HAVING_NO_AGG", "low", "HAVING condition without an aggregate",
                        f"`{hav.this.sql(dialect='postgres')}` can be evaluated before grouping.",
                        "Move it to WHERE so rows are filtered before aggregation."))

    # predicates (WHERE / ON)
    for cond_root in list(root.find_all(exp.Where)) + [j.args["on"] for j in root.find_all(exp.Join) if j.args.get("on")]:
        for node in cond_root.find_all(*_CMP, exp.In, exp.Between, exp.Like, exp.ILike):
            if isinstance(node, (exp.Like, exp.ILike)):
                pat = node.expression
                if isinstance(pat, exp.Literal) and pat.is_string and pat.this.startswith("%"):
                    col = node.this.sql(dialect="postgres")
                    add(Finding("LEADING_WILDCARD", "medium", f"Leading-wildcard pattern on {col}",
                                f"`{node.sql(dialect='postgres')}` cannot use a B-tree index.",
                                f"CREATE EXTENSION pg_trgm; CREATE INDEX ... USING gin ({col} gin_trgm_ops); or use full-text search."))
                if isinstance(node, exp.ILike) and isinstance(pat, exp.Literal) and "%" not in pat.this and "_" not in pat.this:
                    add(Finding("ILIKE_EQUALITY", "low", "ILIKE without wildcards",
                                f"`{node.sql(dialect='postgres')}` is a case-insensitive equality.",
                                "If case matters not, store normalized values or index lower(col) and compare lower(col) = lower(:v)."))
                continue
            left = node.this
            rights = [node.expression] if isinstance(node, _CMP) else (
                node.expressions if isinstance(node, exp.In) else [node.args.get("low"), node.args.get("high")])
            rights = [r for r in rights if r is not None]
            if isinstance(node, exp.In) and node.args.get("query") is not None:
                continue
            if rights and all(_is_constantish(r) for r in rights):
                col = _wrapped_column(left)
                if col is not None:
                    add(Finding("NON_SARGABLE", "high",
                                f"Function/cast on column {col.sql(dialect='postgres')} in a predicate",
                                f"`{node.sql(dialect='postgres')[:140]}` hides the column from indexes and from "
                                "column statistics (bad row estimates).",
                                "Compare the raw column with a computed range, e.g. col >= DATE '2025-01-01' AND col < DATE '2026-01-01', "
                                "or create a matching expression index.", columns=[col.name]))
            if isinstance(node, exp.In) and len(node.expressions) > 200:
                add(Finding("HUGE_IN_LIST", "low", f"IN list with {len(node.expressions)} values",
                            "Long IN lists slow planning and execution.",
                            "Use = ANY(:array) or join to a VALUES list / temp table."))

    # NOT IN (subquery)
    for n in root.find_all(exp.Not):
        if isinstance(n.this, exp.In) and n.this.args.get("query") is not None:
            add(Finding("NOT_IN_SUBQUERY", "high", "NOT IN (subquery)",
                        "NOT IN returns no rows if the subquery yields a NULL and usually cannot become an anti-join.",
                        "Use NOT EXISTS (SELECT 1 FROM ... WHERE ...)."))

    # UNION (distinct)
    for u in root.find_all(exp.Union):
        if u.args.get("distinct"):
            add(Finding("UNION_DISTINCT", "low", "UNION removes duplicates",
                        "UNION sorts/hashes the combined result to de-duplicate.",
                        "Use UNION ALL when the branches cannot overlap or duplicates are acceptable."))

    # OR across different columns in WHERE
    for w in root.find_all(exp.Where):
        for o in w.find_all(exp.Or):
            cols = {c.name for c in o.find_all(exp.Column)}
            if len(cols) >= 2 and o.find(exp.Select) is None:
                add(Finding("OR_DIFFERENT_COLUMNS", "low", "OR across different columns",
                            f"`{o.sql(dialect='postgres')[:120]}` often defeats single-column indexes.",
                            "Ensure each column is indexed (BitmapOr) or split into UNION ALL branches."))
                break

    # no LIMIT on a plain listing
    if isinstance(root, exp.Select) and not root.args.get("limit") and not root.args.get("group") \
            and root.find(exp.AggFunc) is None and not root.args.get("distinct"):
        add(Finding("NO_LIMIT", "info", "Row listing without LIMIT",
                    "The query can return an unbounded number of rows.",
                    "Add ORDER BY ... LIMIT n (the agent also caps rows returned to the client)."))
    return out


def _is_correlated(inner: exp.Select, outer: exp.Select) -> bool:
    inner_aliases = {t.alias_or_name for t in inner.find_all(exp.Table)}
    outer_aliases = {t.alias_or_name for t in outer.find_all(exp.Table)} - inner_aliases
    return any(c.table and c.table in outer_aliases for c in inner.find_all(exp.Column))
