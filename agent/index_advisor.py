"""Index advisor: workload-aware candidate generation + HypoPG planner what-if verification.

1. The query is parsed and fully qualified (sqlglot) so every column is resolved to its table.
2. Per table we collect equality / range / IN / join / ORDER BY / GROUP BY columns and the
   columns needed for a covering (index-only) scan; function-wrapped predicates become
   expression-index candidates.
3. Candidate B-tree indexes are generated with classic rules (equality columns first, then one
   range column; ORDER BY columns for top-N; join keys for nested-loop lookups; INCLUDE for covering).
4. Each candidate is created as a *hypothetical* index with HypoPG (no disk, no locks, invisible to
   other sessions) and the query is re-planned. Only indexes the planner actually uses and that cut
   the estimated cost by at least `min_gain_pct` are recommended; a greedy pass then builds the best
   combined set.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from .db import ReadOnlyDatabase
from .plan_analyzer import PlanAnalysis
from .schema import SchemaIntrospector

log = logging.getLogger(__name__)
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE)
_IMMUTABLE_EXPR_FUNCS = {"lower", "upper", "abs", "coalesce", "btrim", "trim", "length", "md5", "left", "substr", "substring"}


@dataclass
class TableUsage:
    table: str
    eq: list[str] = field(default_factory=list)
    in_list: list[str] = field(default_factory=list)
    range: list[str] = field(default_factory=list)
    join: list[str] = field(default_factory=list)
    order: list[tuple[str, bool]] = field(default_factory=list)   # (col, desc)
    group: list[str] = field(default_factory=list)
    referenced: list[str] = field(default_factory=list)
    expressions: list[str] = field(default_factory=list)          # e.g. "lower(email)"
    prefix_like: list[str] = field(default_factory=list)

    def add(self, attr: str, col: str) -> None:
        lst = getattr(self, attr)
        if col not in lst:
            lst.append(col)


@dataclass
class Candidate:
    table: str
    columns: list[str]
    include: list[str] = field(default_factory=list)
    reason: str = ""
    expression: bool = False

    @property
    def key(self) -> tuple:
        return (self.table, tuple(self.columns), tuple(self.include))

    def hypo_ddl(self) -> str:
        inc = f" INCLUDE ({', '.join(self.include)})" if self.include else ""
        cols = ", ".join(f"({c})" if self.expression and "(" in c else c for c in self.columns)
        return f"CREATE INDEX ON {self.table} ({cols}){inc}"

    def ddl(self) -> str:
        schema, tbl = self.table.split(".", 1)
        base = "_".join(re.sub(r"[^a-z0-9]+", "_", c.lower()).strip("_") for c in self.columns)
        name = f"idx_{tbl}_{base}" + ("_cov" if self.include else "")
        name = name[:63]
        inc = f" INCLUDE ({', '.join(self.include)})" if self.include else ""
        cols = ", ".join(f"({c})" if self.expression and "(" in c else c for c in self.columns)
        return f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {self.table} ({cols}){inc};"


def _split_and(e: exp.Expression | None) -> list[exp.Expression]:
    if e is None:
        return []
    if isinstance(e, exp.Where):
        e = e.this
    if isinstance(e, exp.Paren):
        return _split_and(e.this)
    if isinstance(e, exp.And):
        return _split_and(e.left) + _split_and(e.right)
    return [e]


def _const(e: exp.Expression | None) -> bool:
    return e is not None and e.find(exp.Column) is None and e.find(exp.Select) is None


class IndexAdvisor:
    def __init__(self, db: ReadOnlyDatabase, schema: SchemaIntrospector, max_candidates: int = 25,
                 min_gain_pct: float = 20.0, default_schema: str | None = None):
        self.db = db
        self.schema = schema
        self.max_candidates = max_candidates
        self.min_gain_pct = min_gain_pct
        self.default_schema = default_schema or schema.schemas[0]

    # ------------------------------------------------------------------ analysis
    def analyze_usage(self, sql: str) -> dict[str, TableUsage]:
        ast = sqlglot.parse_one(sql, read="postgres")
        try:
            ast = qualify(ast, schema=self.schema.sqlglot_schema(), dialect="postgres", db=self.default_schema,
                          quote_identifiers=False, identify=False, validate_qualify_columns=False)
        except Exception as e:  # noqa: BLE001 - fall back to unqualified analysis
            log.debug("qualify failed: %s", e)
        usage: dict[str, TableUsage] = {}
        tabs = self.schema.tables()

        for scope in traverse_scope(ast):
            alias_map: dict[str, str] = {}
            for alias, src in scope.sources.items():
                if isinstance(src, exp.Table) and isinstance(src.this, exp.Identifier):
                    fq = f"{(src.db or self.default_schema)}.{src.name}".lower()
                    if fq in tabs:
                        alias_map[alias] = fq
            if not alias_map:
                continue

            def tbl_of(col: exp.Column) -> str | None:
                if col.table and col.table in alias_map:
                    return alias_map[col.table]
                if not col.table and len(alias_map) == 1:
                    return next(iter(alias_map.values()))
                return None

            def u(t: str) -> TableUsage:
                return usage.setdefault(t, TableUsage(t))

            sel = scope.expression
            if not isinstance(sel, exp.Select):
                continue
            # referenced columns (covering)
            for col in scope.columns:
                t = tbl_of(col)
                if t:
                    u(t).add("referenced", col.name)
            conds = _split_and(sel.args.get("where"))
            for j in sel.args.get("joins") or []:
                conds += _split_and(j.args.get("on"))
            for c in conds:
                self._classify(c, tbl_of, u)
            # ORDER BY (only plain columns of one table matter for index order)
            order = sel.args.get("order")
            if order is not None:
                for o in order.expressions:
                    target = o.this
                    if isinstance(target, exp.Column):
                        t = tbl_of(target)
                        if t:
                            u(t).order.append((target.name, bool(o.args.get("desc"))))
            for g in (sel.args.get("group").expressions if sel.args.get("group") else []):
                if isinstance(g, exp.Column):
                    t = tbl_of(g)
                    if t:
                        u(t).add("group", g.name)
        return usage

    def _classify(self, c: exp.Expression, tbl_of, u) -> None:
        if isinstance(c, exp.Paren):
            c = c.this
        if isinstance(c, exp.Or):  # OR of equalities on the same column == IN
            cols = {x.name for x in c.find_all(exp.Column)}
            if len(cols) == 1:
                col = next(c.find_all(exp.Column))
                t = tbl_of(col)
                if t:
                    u(t).add("in_list", col.name)
            return
        if isinstance(c, exp.Not):
            return
        if isinstance(c, exp.Is) and isinstance(c.this, exp.Column):
            t = tbl_of(c.this)
            if t:
                u(t).add("eq", c.this.name)
            return
        if isinstance(c, (exp.EQ, *_RANGE)):
            l, r = c.this, c.expression
            if isinstance(l, exp.Column) and isinstance(r, exp.Column):
                tl, tr = tbl_of(l), tbl_of(r)
                if tl and tr and tl != tr:
                    u(tl).add("join", l.name)
                    u(tr).add("join", r.name)
                elif tl and not tr and isinstance(c, exp.EQ):   # correlated outer reference -> parameter
                    u(tl).add("eq", l.name)
                elif tr and not tl and isinstance(c, exp.EQ):
                    u(tr).add("eq", r.name)
                return
            for col_side, other in ((l, r), (r, l)):
                if isinstance(col_side, exp.Column) and _const(other):
                    t = tbl_of(col_side)
                    if t:
                        u(t).add("eq" if isinstance(c, exp.EQ) else "range", col_side.name)
                    return
                # function-wrapped column = const -> expression index candidate
                if not isinstance(col_side, exp.Column) and _const(other):
                    cols = list(col_side.find_all(exp.Column))
                    if len(cols) == 1 and isinstance(col_side, exp.Func):
                        fname = (col_side.sql_name() if not isinstance(col_side, exp.Anonymous) else str(col_side.this)).lower()
                        t = tbl_of(cols[0])
                        if t and fname in _IMMUTABLE_EXPR_FUNCS:
                            expr = col_side.copy()
                            for cc in expr.find_all(exp.Column):
                                cc.set("table", None)
                            u(t).add("expressions", expr.sql(dialect="postgres").lower())
                        return
            return
        if isinstance(c, exp.Between) and isinstance(c.this, exp.Column):
            t = tbl_of(c.this)
            if t:
                u(t).add("range", c.this.name)
            return
        if isinstance(c, exp.In) and isinstance(c.this, exp.Column):
            t = tbl_of(c.this)
            if t:
                if c.args.get("query") is not None:
                    u(t).add("join", c.this.name)       # semi-join key
                else:
                    u(t).add("in_list", c.this.name)
            return
        if isinstance(c, exp.Like) and isinstance(c.this, exp.Column):
            pat = c.expression
            if isinstance(pat, exp.Literal) and pat.is_string and not pat.this.startswith(("%", "_")):
                t = tbl_of(c.this)
                if t:
                    u(t).add("prefix_like", c.this.name)

    # ------------------------------------------------------------------ candidates
    def _ndistinct(self, table: str, col: str) -> float:
        t = self.schema.tables().get(table)
        c = t.column(col) if t else None
        if not c or c.n_distinct is None:
            return 100.0
        return -c.n_distinct * max(t.est_rows, 1) if c.n_distinct < 0 else c.n_distinct

    def candidates(self, usage: dict[str, TableUsage], plan: PlanAnalysis | None = None) -> list[Candidate]:
        tabs = self.schema.tables()
        out: dict[tuple, Candidate] = {}
        seq_tables = set(plan.metrics.get("seq_scans", [])) if plan else set()

        def add(cand: Candidate) -> None:
            if not cand.columns:
                return
            t = tabs.get(cand.table)
            if t:
                for ix in t.indexes:  # already served by an existing index (same leading columns)?
                    if ix.method == "btree" and ix.columns[:len(cand.columns)] == cand.columns and \
                            (not cand.include or set(cand.include) <= set(ix.columns)):
                        return
            out.setdefault(cand.key, cand)

        ordered_tables = sorted(usage.values(), key=lambda tu: (tu.table not in seq_tables,
                                                                -(tabs[tu.table].est_rows if tu.table in tabs else 0)))
        for tu in ordered_tables:
            t = tabs.get(tu.table)
            if not t or t.est_rows < 2000:
                continue  # small tables are fine with seq scans
            eq = sorted(tu.eq, key=lambda c: -self._ndistinct(tu.table, c))
            ins = [c for c in tu.in_list if c not in eq]
            rng = [c for c in tu.range + tu.prefix_like if c not in eq]
            joins = [c for c in tu.join if c not in eq]
            lead = (eq + ins)[:3]
            # singles
            for c in eq + ins + rng + joins:
                add(Candidate(tu.table, [c], reason=self._why(c, tu)))
            if len(lead) > 1:
                add(Candidate(tu.table, lead, reason="equality columns"))
            for r in rng[:2]:
                if lead:
                    add(Candidate(tu.table, lead + [r], reason="equality columns then range column"))
            for j in joins[:2]:
                if lead:
                    add(Candidate(tu.table, [j] + lead[:2], reason="join key + filter columns (nested-loop lookup)"))
                if rng:
                    add(Candidate(tu.table, [j, rng[0]], reason="join key + range column"))
            if tu.order:
                ocols = [c for c, _ in tu.order if c not in lead][:2]
                if ocols:
                    add(Candidate(tu.table, lead + ocols, reason="filter columns + ORDER BY (top-N without sort)"))
            # covering variant of the most promising composite
            key = (lead + rng[:1]) or joins[:1] or rng[:1]
            extra = [c for c in tu.referenced if c not in key and c not in t.primary_key]
            if key and 0 < len(extra) <= 4:
                add(Candidate(tu.table, key, include=extra, reason="covering index (index-only scan)"))
            for e in tu.expressions:
                add(Candidate(tu.table, [e], reason="expression index for function-wrapped predicate", expression=True))
        return list(out.values())[: self.max_candidates]

    @staticmethod
    def _why(c: str, tu: TableUsage) -> str:
        if c in tu.eq:
            return "equality filter"
        if c in tu.in_list:
            return "IN-list filter"
        if c in tu.range:
            return "range filter"
        if c in tu.prefix_like:
            return "prefix LIKE"
        return "join key"

    # ------------------------------------------------------------------ main
    def advise(self, sql: str, plan: PlanAnalysis | None = None, generic: bool = False) -> dict:
        try:
            usage = self.analyze_usage(sql)
        except Exception as e:  # noqa: BLE001
            return {"available": False, "error": f"could not analyse SQL: {e}", "recommended": []}
        cands = self.candidates(usage, plan)
        result = {
            "available": True,
            "verified_with": None,
            "usage": {t: {k: v for k, v in tu.__dict__.items() if v and k != "table"} for t, tu in usage.items()},
            "candidates_considered": len(cands),
            "recommended": [],
            "rejected": [],
        }
        if not cands:
            result["note"] = "No index candidates: the query has no selective filters/joins on large tables, or existing indexes already cover them."
            return result
        if not self.db.has_extension("hypopg"):
            result["verified_with"] = None
            result["note"] = "HypoPG is not installed - candidates are heuristic and NOT verified by the planner."
            seen_tables: set[str] = set()
            for c in cands:  # best heuristic candidate per table (candidates are ordered by priority)
                if c.table in seen_tables or c.include or len(result["recommended"]) >= 3:
                    continue
                seen_tables.add(c.table)
                result["recommended"].append({"table": c.table, "columns": c.columns, "include": [],
                                              "ddl": c.ddl(), "reason": c.reason, "verified": False})
            return result

        result["verified_with"] = "hypopg"
        runs = self.db.plan_costs_with_hypo(sql, [[]] + [[c.hypo_ddl()] for c in cands], generic=generic)
        base = runs[0].get("total_cost")
        if base is None:
            result["error"] = runs[0].get("error")
            return result
        result["cost_before"] = base
        scored = []
        for c, r in zip(cands, runs[1:]):
            if "error" in r:
                result["rejected"].append({"ddl": c.ddl(), "reason": f"not creatable: {r['error']}"})
                continue
            gain = 100.0 * (base - r["total_cost"]) / base if base else 0.0
            used = bool(r["used"])
            size = r["info"][0]["est_size_bytes"] if r.get("info") else 0
            rec = {"cand": c, "cost": r["total_cost"], "gain": gain, "used": used, "size": size}
            if used and gain > 0.5:
                scored.append(rec)
            else:
                result["rejected"].append({"ddl": c.ddl(), "reason": "planner would not use it" if not used
                                           else f"only {gain:.1f}% cheaper", "gain_pct": round(gain, 1)})
        if not scored or max(s["gain"] for s in scored) < self.min_gain_pct:
            for s in scored:
                result["rejected"].append({"ddl": s["cand"].ddl(), "reason": f"only {s['gain']:.1f}% cheaper",
                                           "gain_pct": round(s["gain"], 1)})
            result["note"] = "No candidate index improves this query's estimated cost enough."
            return result

        # prefer the cheapest-to-maintain index among near-equal winners (within 3 percentage points)
        scored.sort(key=lambda s: (-round(s["gain"] / 3), len(s["cand"].columns) + len(s["cand"].include), s["size"]))
        chosen = [scored[0]]
        best_cost = scored[0]["cost"]
        # greedy: add an index only if it cuts the *remaining* cost by >= 10% (marginal gain)
        for s in scored[1:]:
            if len(chosen) >= 3:
                break
            if s["cand"].table in {c["cand"].table for c in chosen} and \
                    s["cand"].columns[0] in {c["cand"].columns[0] for c in chosen if c["cand"].table == s["cand"].table}:
                continue  # same table + same leading column: redundant
            combo = [c["cand"].hypo_ddl() for c in chosen] + [s["cand"].hypo_ddl()]
            r = self.db.plan_costs_with_hypo(sql, [combo], generic=generic)[0]
            t = self.schema.tables().get(s["cand"].table)
            dup_of_pk = bool(t and s["cand"].columns == t.primary_key)   # 2nd index on the PK: demand more
            need = 0.70 if dup_of_pk else 0.90
            if "error" not in r and r["total_cost"] < best_cost * need and \
                    s["cand"].hypo_ddl() in [i["ddl"] for i in r["used"]]:
                s["marginal_gain"] = 100.0 * (best_cost - r["total_cost"]) / best_cost
                chosen.append(s)
                best_cost = r["total_cost"]
        chosen_keys = {c["cand"].key for c in chosen}
        result["alternatives"] = [
            {"ddl": s["cand"].ddl(), "gain_pct_alone": round(s["gain"], 1),
             "est_size_mb": round(s["size"] / 1048576, 1), "reason": s["cand"].reason}
            for s in scored if s["cand"].key not in chosen_keys][:4]

        final = self.db.plan_costs_with_hypo(sql, [[c["cand"].hypo_ddl() for c in chosen]], generic=generic)[0]
        tabs = self.schema.tables()
        hypo_to_name = {}
        for info in final.get("info", []):
            for s in chosen:
                if s["cand"].hypo_ddl() == info["ddl"]:
                    hypo_to_name[info["hypo_name"]] = s["cand"].ddl().split(" IF NOT EXISTS ")[1].split(" ON ")[0]
        for s in chosen:
            c = s["cand"]
            t = tabs.get(c.table)
            result["recommended"].append({
                "table": c.table, "columns": c.columns, "include": c.include, "reason": c.reason,
                "ddl": c.ddl(), "verified": True,
                "cost_after_alone": round(s["cost"], 2), "gain_pct_alone": round(s["gain"], 1),
                "marginal_gain_pct": round(s.get("marginal_gain", s["gain"]), 1),
                "est_size_mb": round(s["size"] / 1048576, 1),
                "existing_indexes_on_table": len(t.indexes) if t else None,
                "write_overhead_note": "Every extra index slows INSERT/UPDATE on this table slightly and uses disk; "
                                       "build with CONCURRENTLY to avoid blocking writes.",
            })
        if "total_cost" in final:
            result["cost_after"] = round(final["total_cost"], 2)
            result["gain_pct"] = round(100.0 * (base - final["total_cost"]) / base, 1)
            txt = PlanAnalysis({"Plan": final["plan"]}).text_tree(30)
            for hypo, name in hypo_to_name.items():
                txt = txt.replace(hypo, f"{name} (hypothetical)")
            result["plan_after"] = txt
        result["rejected"] = result["rejected"][:10]
        return result
