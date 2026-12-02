"""SQL tuning: rule-based + LLM query rewrites, each PROVEN before it is recommended.

A rewrite is only accepted when
  1. it passes the read-only SQL guard,
  2. it returns exactly the same multiset of rows as the original (server-side fingerprint), and
  3. it is measurably faster (median of N EXPLAIN ANALYZE runs after a warm-up).
Session-setting experiments (work_mem, jit) are measured the same way with SET LOCAL inside a
read-only transaction - nothing is changed on the server.
"""
from __future__ import annotations

import json
import logging

import psycopg
import sqlglot
from sqlglot import exp

from .db import ReadOnlyDatabase
from .guard import SQLGuard
from .llm import LLMError, LLMProvider, extract_json
from .plan_analyzer import PlanAnalysis

log = logging.getLogger(__name__)

_UNITS = {"YEAR": "1 year", "QUARTER": "3 months", "MONTH": "1 month", "WEEK": "1 week", "DAY": "1 day",
          "HOUR": "1 hour"}


def _date_lit(s: str) -> exp.Expression:
    return exp.cast(exp.Literal.string(s), exp.DataType.build("date"))


def _plus(e: exp.Expression, interval: str) -> exp.Expression:
    return exp.Paren(this=exp.Add(this=e.copy(), expression=exp.Interval(this=exp.Literal.string(interval))))


def _range(col: exp.Column, lo: exp.Expression | None, hi: exp.Expression | None) -> exp.Expression:
    parts = []
    if lo is not None:
        parts.append(exp.GTE(this=col.copy(), expression=lo))
    if hi is not None:
        parts.append(exp.LT(this=col.copy(), expression=hi))
    return parts[0] if len(parts) == 1 else exp.Paren(this=exp.And(this=parts[0], expression=parts[1]))


def _int_literal(e: exp.Expression) -> int | None:
    if isinstance(e, exp.Literal) and not e.is_string:
        try:
            return int(e.this)
        except ValueError:
            return None
    return None


def _const(e: exp.Expression | None) -> bool:
    return e is not None and e.find(exp.Column) is None and e.find(exp.Select) is None


class QueryRewriter:
    def __init__(self, db: ReadOnlyDatabase, guard: SQLGuard, llm: LLMProvider | None = None,
                 runs: int = 3, min_speedup_pct: float = 10.0):
        self.db, self.guard, self.llm = db, guard, llm
        self.runs = runs
        self.min_speedup_pct = min_speedup_pct

    # ================================================================== rule-based rewrites
    def rule_rewrites(self, sql: str) -> list[dict]:
        out = []
        try:
            ast = sqlglot.parse_one(sql, read="postgres")
        except Exception:  # noqa: BLE001
            return out
        for fn in (self._sargable_dates, self._not_in_to_not_exists):
            try:
                tree = ast.copy()
                changed, notes = fn(tree)
                if changed:
                    out.append({"source": "rule", "rule": fn.__name__.strip("_"),
                                "sql": tree.sql(dialect="postgres", pretty=True), "rationale": "; ".join(notes)})
                    ast = tree  # compose rules
            except Exception as e:  # noqa: BLE001
                log.debug("rule %s failed: %s", fn.__name__, e)
        if len(out) > 1:  # the last entry already contains all composed rules
            out[-1]["rule"] = "+".join(o["rule"] for o in out)
            out[-1]["rationale"] = " | ".join(o["rationale"] for o in out)
            out = [out[-1]]
        return out

    def _sargable_dates(self, ast: exp.Expression) -> tuple[bool, list[str]]:
        notes: list[str] = []
        for node in list(ast.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
            left = node.this
            col = None
            kind = None
            if isinstance(left, exp.Extract) and isinstance(left.expression, exp.Column) \
                    and left.this.name.upper() == "YEAR":
                col, kind = left.expression, "year"
            elif isinstance(left, exp.Cast) and isinstance(left.this, exp.Column) and \
                    left.to.this == exp.DataType.Type.DATE:
                col, kind = left.this, "date"
            elif isinstance(left, exp.Date) and isinstance(left.this, exp.Column):
                col, kind = left.this, "date"
            elif isinstance(left, (exp.TimestampTrunc, exp.DateTrunc)) and isinstance(left.this, exp.Column) \
                    and isinstance(node, exp.EQ):
                unit = (left.args.get("unit").name if left.args.get("unit") else "").upper()
                if unit in _UNITS and _const(node.expression):
                    col = left.this
                    new = _range(col, node.expression.copy(), _plus(node.expression, _UNITS[unit]))
                    notes.append(f"date_trunc('{unit.lower()}', {col.sql()}) = X  ->  {col.sql()} >= X AND {col.sql()} < X + {_UNITS[unit]}")
                    node.replace(new)
                continue
            if col is None:
                continue
            if kind == "year":
                if isinstance(node, exp.Between):
                    lo, hi = _int_literal(node.args["low"]), _int_literal(node.args["high"])
                    if lo is None or hi is None:
                        continue
                    new = _range(col, _date_lit(f"{lo}-01-01"), _date_lit(f"{hi + 1}-01-01"))
                else:
                    n = _int_literal(node.expression)
                    if n is None:
                        continue
                    lo, hi = _date_lit(f"{n}-01-01"), _date_lit(f"{n + 1}-01-01")
                    new = {exp.EQ: lambda: _range(col, lo, hi), exp.GTE: lambda: _range(col, lo, None),
                           exp.GT: lambda: _range(col, hi, None), exp.LT: lambda: _range(col, None, lo),
                           exp.LTE: lambda: _range(col, None, hi)}[type(node)]()
                notes.append(f"EXTRACT(YEAR FROM {col.sql()}) predicate -> range on {col.sql()}")
                node.replace(new)
            else:  # ::date / DATE()
                if isinstance(node, exp.Between):
                    lo, hi = node.args["low"], node.args["high"]
                    if not (_const(lo) and _const(hi)):
                        continue
                    new = _range(col, lo.copy(), _plus(hi, "1 day"))
                else:
                    x = node.expression
                    if not _const(x):
                        continue
                    new = {exp.EQ: lambda: _range(col, x.copy(), _plus(x, "1 day")),
                           exp.GTE: lambda: _range(col, x.copy(), None),
                           exp.GT: lambda: _range(col, _plus(x, "1 day"), None),
                           exp.LT: lambda: _range(col, None, x.copy()),
                           exp.LTE: lambda: _range(col, None, _plus(x, "1 day"))}[type(node)]()
                notes.append(f"{col.sql()}::date predicate -> half-open range on raw {col.sql()}")
                node.replace(new)
        return bool(notes), notes

    def _not_in_to_not_exists(self, ast: exp.Expression) -> tuple[bool, list[str]]:
        notes = []
        for n in list(ast.find_all(exp.Not)):
            inn = n.this
            if not (isinstance(inn, exp.In) and inn.args.get("query") is not None):
                continue
            sub = inn.args["query"]
            inner = sub.this if isinstance(sub, exp.Subquery) else sub
            if not isinstance(inner, exp.Select) or len(inner.expressions) != 1:
                continue
            if any(inner.args.get(k) for k in ("group", "having", "limit", "distinct", "joins", "with")):
                continue
            tables = list(inner.find_all(exp.Table))
            if len(tables) != 1:
                continue
            t = tables[0]
            t_alias = t.alias_or_name
            inner_col = inner.expressions[0]
            if isinstance(inner_col, exp.Alias):
                inner_col = inner_col.this
            if not isinstance(inner_col, exp.Column):
                continue
            outer_col = inn.this
            if not isinstance(outer_col, exp.Column):
                continue
            if not outer_col.table:
                outer_sel = n.find_ancestor(exp.Select)
                outer_tabs = [x for x in (outer_sel.find_all(exp.Table) if outer_sel else []) if x is not t
                              and x.find_ancestor(exp.Subquery) is not sub]
                if len(outer_tabs) != 1:
                    continue
                outer_col = exp.column(outer_col.name, table=outer_tabs[0].alias_or_name)
            if not t.alias:  # give the inner table an explicit alias to avoid name capture
                t.set("alias", exp.TableAlias(this=exp.to_identifier("_ni")))
                t_alias = "_ni"
            cond = exp.EQ(this=exp.column(inner_col.name, table=t_alias), expression=outer_col.copy())
            new_inner = inner.copy()
            new_inner.set("expressions", [exp.Literal.number(1)])
            # re-qualify the inner column references to the alias
            for c in new_inner.find_all(exp.Column):
                if not c.table and c is not None:
                    c.set("table", exp.to_identifier(t_alias))
            w = new_inner.args.get("where")
            new_inner.set("where", exp.Where(this=exp.And(this=w.this, expression=cond) if w else cond))
            n.replace(exp.Not(this=exp.Exists(this=new_inner)))
            notes.append(f"{inn.this.sql()} NOT IN (subquery) -> NOT EXISTS (null-safe anti-join)")
        return bool(notes), notes

    # ================================================================== LLM rewrites
    def llm_rewrites(self, sql: str, plan: PlanAnalysis | None, findings: list[dict], schema_text: str,
                     index_advice: dict | None = None, llm: LLMProvider | None = None) -> dict:
        llm = llm or self.llm
        if not llm:
            return {"rewrites": [], "summary": None}
        system = (
            "You are a world-class PostgreSQL performance engineer. You receive a query, its execution plan, "
            "detected problems, the relevant schema and (optionally) index advice. "
            "Propose up to 2 semantically EQUIVALENT rewrites that would run faster - same rows, same column "
            "order and names, same ordering semantics. Typical wins: sargable predicates, EXISTS/NOT EXISTS "
            "instead of IN/NOT IN/DISTINCT, aggregate-before-join, replacing correlated subqueries with joins "
            "or LATERAL, removing redundant joins/sorts, window functions instead of self-joins, "
            "filtering early in CTEs. Do NOT add or drop rows, do NOT change LIMIT semantics. "
            "Reply with ONLY JSON: {\"summary\": \"<3-5 sentence plain-English diagnosis of why the query is "
            "slow or fast and what matters most>\", \"rewrites\": [{\"sql\": \"...\", \"rationale\": \"...\"}]}. "
            "If the query is already optimal, return an empty rewrites list."
        )
        parts = [f"QUERY:\n{sql}", f"SCHEMA:\n{schema_text}"]
        if plan:
            parts.append("PLAN:\n" + plan.text_tree(40))
            parts.append("METRICS: " + json.dumps({k: v for k, v in plan.metrics.items()
                                                   if k in ("execution_ms", "planning_ms", "total_cost",
                                                            "cache_hit_pct", "temp_written_mb", "worst_misestimate")}))
        if findings:
            parts.append("DETECTED ISSUES:\n" + "\n".join(f"- [{f['severity']}] {f['title']}: {f['recommendation']}"
                                                         for f in findings[:12]))
        if index_advice and index_advice.get("recommended"):
            parts.append("INDEX ADVICE:\n" + "\n".join(
                f"- {r['ddl']} " + (f"(verified with hypothetical index: est. cost -{r['gain_pct_alone']}%)"
                                    if r.get("gain_pct_alone") is not None else "(heuristic, not verified)")
                for r in index_advice["recommended"]))
        try:
            resp = llm.chat(system, [{"role": "user", "content": "\n\n".join(parts)}], json_mode=True)
        except LLMError as e:
            return {"rewrites": [], "summary": None, "error": str(e)}
        obj = extract_json(resp.text, ("rewrites", "summary")) or {}
        rw = [{"source": "llm", "sql": str(r.get("sql", "")).strip(), "rationale": r.get("rationale", "")}
              for r in (obj.get("rewrites") or []) if isinstance(r, dict) and r.get("sql")]
        return {"rewrites": rw[:2], "summary": obj.get("summary"), "usage": resp.usage, "provider": resp.provider}

    # ================================================================== verification
    def verify(self, original: str, candidates: list[dict], baseline: dict | None = None) -> list[dict]:
        if not candidates:
            return []
        results = []
        try:
            fp0 = self.db.result_fingerprint(original)
            base = baseline or self.db.benchmark(original, self.runs)
        except psycopg.Error as e:
            return [dict(c, accepted=False, verdict=f"could not baseline the original query: {_err(e)}")
                    for c in candidates]
        seen = {_norm(original)}
        for c in candidates:
            r = dict(c)
            if _norm(c["sql"]) in seen:
                continue
            seen.add(_norm(c["sql"]))
            g = self.guard.check(c["sql"])
            if not g.ok:
                r.update(accepted=False, verdict="rejected by guard: " + "; ".join(g.errors))
                results.append(r)
                continue
            r["sql"] = g.sql
            try:
                fp1 = self.db.result_fingerprint(g.sql)
            except psycopg.Error as e:
                r.update(accepted=False, verdict=f"failed to run: {_err(e)}")
                results.append(r)
                continue
            r["same_results"] = fp1 == fp0
            r["rows_original"], r["rows_rewrite"] = fp0["rows"], fp1["rows"]
            if fp1 != fp0:
                r.update(accepted=False, verdict=f"NOT equivalent: returns different rows "
                                                 f"({fp1['rows']} vs {fp0['rows']} rows / different values)")
                results.append(r)
                continue
            try:
                b = self.db.benchmark(g.sql, self.runs)
            except psycopg.Error as e:
                r.update(accepted=False, verdict=f"benchmark failed: {_err(e)}")
                results.append(r)
                continue
            speed = 100.0 * (base["median_ms"] - b["median_ms"]) / base["median_ms"] if base["median_ms"] else 0
            r.update(original_ms=base["median_ms"], rewrite_ms=b["median_ms"], speedup_pct=round(speed, 1),
                     speedup_x=round(base["median_ms"] / b["median_ms"], 2) if b["median_ms"] else None,
                     accepted=speed >= self.min_speedup_pct)
            r["verdict"] = (f"verified: identical results, {r['speedup_x']}x faster" if r["accepted"]
                            else f"identical results but only {speed:.1f}% faster - not worth it")
            results.append(r)
        results.sort(key=lambda x: (not x.get("accepted"), -(x.get("speedup_pct") or -1e9)))
        return results

    # ================================================================== settings what-if
    def settings_experiments(self, sql: str, plan: PlanAnalysis, baseline: dict | None = None) -> list[dict]:
        codes = {f.code for f in plan.findings}
        trials = []
        if codes & {"SORT_SPILL", "HASH_SPILL", "HASHAGG_SPILL", "BITMAP_LOSSY"}:
            need_mb = 64
            for f in plan.findings:
                if f.code == "SORT_SPILL" and "work_mem = '" in f.recommendation:
                    need_mb = int(f.recommendation.split("work_mem = '")[1].split("MB")[0])
            trials.append({"work_mem": f"{max(need_mb, 16)}MB"})
        if "JIT_OVERHEAD" in codes:
            trials.append({"jit": "off"})
        if not trials:
            return []
        out = []
        try:
            base = baseline or self.db.benchmark(sql, self.runs)
        except psycopg.Error as e:
            return [{"settings": t, "error": _err(e)} for t in trials]
        for t in trials:
            try:
                b = self.db.benchmark(sql, self.runs, settings=t)
            except (psycopg.Error, ValueError) as e:
                out.append({"settings": t, "error": _err(e)})
                continue
            gain = 100.0 * (base["median_ms"] - b["median_ms"]) / base["median_ms"] if base["median_ms"] else 0
            setting_sql = "; ".join(f"SET {k} = '{v}'" for k, v in t.items())
            out.append({"settings": t, "baseline_ms": base["median_ms"], "with_setting_ms": b["median_ms"],
                        "gain_pct": round(gain, 1), "helps": gain >= 10,
                        "how_to_apply": f"{setting_sql};  -- per session/transaction for this query (or ALTER ROLE app_user SET ...)"})
        return out


def _norm(s: str) -> str:
    return " ".join(s.lower().split()).rstrip(";")


def _err(e: Exception) -> str:
    return str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
