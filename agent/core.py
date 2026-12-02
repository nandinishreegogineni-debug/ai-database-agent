"""The AI DB Tuning Agent - orchestrates everything.

  ask(question)      English -> SQL -> (cost firewall) -> execute -> EXPLAIN ANALYZE -> analysis -> tuning
  analyze_sql(sql)   same pipeline for SQL the user already has
  chat(messages)     tool-using DBA agent (LLM decides which read-only tools to call)
  workload_report()  pg_stat_statements top queries + workload-wide index advice
  health_report()    database health check
"""
from __future__ import annotations

import atexit
import json
import logging
import re
import time
from typing import Any

import psycopg

from .config import Settings, settings as default_settings
from .db import ReadOnlyDatabase, ReadOnlyViolation, jsonable
from .guard import SQLGuard
from .health import HealthChecker
from .index_advisor import IndexAdvisor
from .llm import FallbackLLM, LLMError, LLMProvider, build_llms
from .masking import Masker
from .nl2sql import NL2SQL
from .plan_analyzer import PlanAnalysis
from .rewriter import QueryRewriter
from .schema import SchemaIntrospector
from .sql_linter import lint_sql
from .workload import WorkloadAnalyzer

log = logging.getLogger(__name__)
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_SQL_START = re.compile(r"^\s*(\(?\s*select|with|values|table|explain)\b", re.I)
_WRITE_START = re.compile(r"^\s*(insert|update|delete|merge|upsert|create|drop|alter|truncate|grant|revoke|copy|"
                          r"vacuum|reindex|cluster|call|do|set|reset|begin|start|commit|rollback|lock|refresh|"
                          r"comment|security|import|load)\b", re.I)
_EXPLAIN_PREFIX = re.compile(r"^\s*explain\s*(\([^)]*\))?\s*(analy[sz]e\s+)?(verbose\s+)?", re.I)
_SEV_PENALTY = {"high": 30, "medium": 10, "low": 3, "info": 0}


def _grade(score: int) -> str:
    return "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60 else "D" if score >= 40 else "F"


def _err(e: Exception) -> str:
    diag = getattr(e, "diag", None)
    msg = getattr(diag, "message_primary", None) if diag else None
    return msg or (str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__)


class DBTuningAgent:
    def __init__(self, s: Settings | None = None, llm: LLMProvider | None = None, use_llm: bool = True):
        self.s = s or default_settings
        self.db = ReadOnlyDatabase(self.s.database_url, statement_timeout_ms=self.s.statement_timeout_ms,
                                   pool_size=self.s.pool_size, schemas=self.s.schemas)
        atexit.register(self.close)
        self.role_report = self.db.verify_readonly_role()
        if not self.role_report["ok"] and self.s.enforce_readonly_role:
            self.db.close()
            raise ReadOnlyViolation("Refusing to start: the database role is NOT read-only -> "
                                    + "; ".join(self.role_report["problems"]))
        self.schema = SchemaIntrospector(self.db, self.s.schemas)
        self.guard = SQLGuard(self.s.schemas, self.schema.known_table_names())
        # LLMs: 'auto' = primary (e.g. Ollama) with automatic fallback (e.g. Gemini); each provider is
        # also selectable per request. The agent keeps working for SQL tuning without any LLM.
        self.llms: dict[str, LLMProvider] = {}
        self.llm_errors: dict[str, str] = {}
        if llm is not None:
            self.llms = {"auto": llm}
        elif use_llm:
            self.llms, self.llm_errors = build_llms(self.s)
        llm = self.llms.get("auto")
        self.llm = llm
        self.llm_error: str | None = None if llm else ("; ".join(f"{k}: {v}" for k, v in self.llm_errors.items())
                                                        or "no LLM configured")
        self.nl2sql = NL2SQL(llm, self.db, self.schema, self.guard, self.s.nl2sql_max_attempts)
        self.advisor = IndexAdvisor(self.db, self.schema, self.s.max_index_candidates, self.s.min_index_gain_pct)
        self.rewriter = QueryRewriter(self.db, self.guard, llm, self.s.benchmark_runs, self.s.min_rewrite_speedup_pct)
        self.workload = WorkloadAnalyzer(self.db, self.schema, self.guard, self.advisor)
        self.health = HealthChecker(self.db, self.s.schemas)
        self.masker = Masker(self.s.pii_columns, self.schema.sqlglot_schema())
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self.db.close()
            except Exception:  # noqa: BLE001
                pass

    def refresh_schema(self) -> None:
        self.schema.tables(refresh=True)
        self.guard.set_known_tables(self.schema.known_table_names())
        self.masker.schema = self.schema.sqlglot_schema()

    # ================================================================== status
    def status(self) -> dict:
        return {
            "database": self.db.fetch_dicts("SELECT current_database() AS db, current_user AS role, "
                                            "split_part(version(), ' on ', 1) AS version")[0],
            "readonly_role": self.role_report,
            "safety_layers": [
                "DB role: SELECT-only grants, no CREATE/TEMP, default_transaction_read_only=on",
                "Every statement runs inside BEGIN READ ONLY ... ROLLBACK with statement_timeout",
                "SQL firewall: single read-only statement, no dangerous functions, allowed schemas only",
                f"Cost firewall: queries estimated above {self.s.max_plan_cost:,.0f} cost units are not executed",
            ],
            "llm": self.llm.describe() if self.llm else None,
            "llm_error": self.llm_error,
            "llm_tool_use": bool(self.llm and self.llm.supports_tools),
            "llm_options": [{"name": k, "label": ("Auto: " if k == "auto" else "") + v.describe(),
                             "tools": bool(v.supports_tools)}
                            for k, v in sorted(self.llms.items(), key=lambda kv: kv[0] != "auto")],
            "llm_provider_errors": self.llm_errors,
            "extensions": {e: self.db.has_extension(e) for e in ("pg_stat_statements", "hypopg")},
            "schemas": self.s.schemas,
            "tables": len(self.schema.tables()),
            "max_rows": self.s.max_rows,
        }

    def pick_llm(self, name: str | None = None) -> LLMProvider | None:
        """'auto'/None -> primary with fallback; otherwise a specific configured provider."""
        if not name or name == "auto":
            return self.llm
        if name not in self.llms:
            raise ValueError(f"LLM '{name}' is not available "
                             f"({self.llm_errors.get(name, 'not configured')}). Options: {', '.join(self.llms)}")
        return self.llms[name]

    def llm_health(self) -> dict:
        return {k: v.health() for k, v in self.llms.items() if k != "auto" or isinstance(v, FallbackLLM)}

    # ================================================================== English -> SQL -> tuning
    def ask(self, question: str, history: list[dict] | None = None, *, execute: bool = True, tune: bool = True,
            pii_access: bool = False, force: bool = False, llm_name: str | None = None) -> dict:
        t0 = time.perf_counter()
        question = (question or "").strip()
        if not question:
            return {"status": "error", "error": "empty question"}
        if _WRITE_START.match(question) and len(question.split()) >= 2 and \
                re.search(r"\b(from|into|table|index|set|on|to|database|schema|role|function)\b", question, re.I):
            out = self.analyze_sql(question, execute=False, tune=False)   # the firewall blocks it with a reason
            out["mode"] = "sql"
            return out
        if _SQL_START.match(question):  # the user pasted SQL: tune it directly
            sql = _EXPLAIN_PREFIX.sub("", question) if question.lower().lstrip().startswith("explain") else question
            out = self.analyze_sql(sql, execute=execute, tune=tune, pii_access=pii_access, force=force,
                                   llm_name=llm_name)
            out["mode"] = "sql"
            return out
        try:
            llm = self.pick_llm(llm_name)
        except ValueError as e:
            return {"status": "error", "mode": "nl", "error": str(e)}
        if not llm:
            return {"status": "error", "mode": "nl",
                    "error": "No LLM available, so English questions cannot be translated "
                             f"({self.llm_error}). You can still paste SQL to tune it."}
        gen = self.nl2sql.generate(question, history, llm=llm)
        used = gen.provider_used or getattr(llm, "last_used", None)
        base = {"mode": "nl", "question": question, "generation": {
            "explanation": gen.explanation, "assumptions": gen.assumptions, "confidence": gen.confidence,
            "attempts": len(gen.attempts), "attempt_log": gen.attempts, "tables_in_context": gen.tables_in_context,
            "llm": llm.describe(), "provider_used": used,
            "fell_back": isinstance(llm, FallbackLLM) and used == llm.secondary.name,
            "usage": gen.usage}}
        if gen.clarification:
            return {**base, "status": "clarification", "clarification": gen.clarification,
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
        if not gen.sql:
            return {**base, "status": "error", "error": gen.error or "could not generate SQL",
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
        out = self.analyze_sql(gen.sql, execute=execute, tune=tune, pii_access=pii_access, force=force,
                               llm_name=llm_name)
        out.update(base)
        out["timings_ms"]["nl2sql"] = round((time.perf_counter() - t0) * 1000 - sum(out["timings_ms"].values()), 1)
        out["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return out

    def analyze_sql(self, sql: str, *, execute: bool = True, tune: bool = True, pii_access: bool = False,
                    force: bool = False, llm_name: str | None = None) -> dict:
        t_start = time.perf_counter()
        timings: dict[str, float] = {}
        out: dict[str, Any] = {"status": "ok", "sql": sql, "errors": [], "timings_ms": timings}

        def lap(name: str, t: float) -> None:
            timings[name] = round((time.perf_counter() - t) * 1000, 1)

        t = time.perf_counter()
        g = self.guard.check(sql)
        out["guard"] = g.as_dict()
        lap("guard", t)
        if not g.ok:
            out.update(status="blocked", error="Blocked by the read-only SQL firewall: " + "; ".join(g.errors))
            return out
        sql = out["sql"] = g.sql

        # ---- 1. estimate + cost firewall
        t = time.perf_counter()
        try:
            static = self.db.explain(sql)
        except psycopg.Error as e:
            out.update(status="error", error=f"PostgreSQL: {_err(e)}")
            return out
        est_cost = float(static["Plan"]["Total Cost"])
        out["estimate"] = {"total_cost": est_cost, "rows": static["Plan"]["Plan Rows"]}
        blocked = est_cost > self.s.max_plan_cost and not force
        if blocked:
            out["cost_firewall"] = {
                "blocked": True, "estimated_cost": est_cost, "threshold": self.s.max_plan_cost,
                "message": "Estimated cost is above the safety threshold, so the query was NOT executed. "
                           "Static analysis and index advice below are based on the estimated plan. "
                           "Apply the recommendations, or re-run with force=true."}
        lap("estimate", t)

        # ---- 2. execute (read-only, row-capped, PII-masked)
        if execute and not blocked:
            t = time.perf_counter()
            try:
                qr = self.db.run_query(sql, self.s.max_rows)
                res = qr.as_dict()
                if not pii_access:
                    res["rows"], res["masking"] = self.masker.apply(sql, qr.columns, qr.rows)
                out["result"] = res
            except psycopg.Error as e:
                out["errors"].append(f"execution: {_err(e)}")
                out["status"] = "error"
                out["error"] = f"PostgreSQL: {_err(e)}"
            lap("execute", t)

        # ---- 3. performance analysis
        t = time.perf_counter()
        table_rows = {k: v.est_rows for k, v in self.schema.tables().items()}
        plan_doc = static
        if not blocked:
            try:
                plan_doc = self.db.explain(sql, analyze=True)
            except psycopg.Error as e:
                out["errors"].append(f"EXPLAIN ANALYZE: {_err(e)} (using estimated plan)")
        pa = PlanAnalysis(plan_doc, table_rows)
        lint = lint_sql(sql)
        findings = [f.as_dict() for f in pa.findings]
        lint_d = [f.as_dict() for f in lint]
        score = 100 - sum(_SEV_PENALTY[f["severity"]] for f in findings + lint_d)
        exe = pa.metrics.get("execution_ms")
        if exe and exe > 1000:
            score -= 10
        score = max(0, min(100, score))
        out["performance"] = {"metrics": pa.metrics, "findings": findings, "lint": lint_d, "score": score,
                              "grade": _grade(score), "plan_nodes": [n.as_dict() for n in pa.nodes],
                              "plan_text": pa.text_tree()}
        lap("analysis", t)

        # ---- 4. tuning
        if tune and out["status"] != "error":
            tuning: dict[str, Any] = {}
            t = time.perf_counter()
            tuning["index_advice"] = self.advisor.advise(sql, pa)
            lap("index_advice", t)

            t = time.perf_counter()
            cands = self.rewriter.rule_rewrites(sql)
            ai = {"rewrites": [], "summary": None}
            try:
                llm = self.pick_llm(llm_name)
            except ValueError as e:
                llm = None
                out["errors"].append(str(e))
            if llm:
                schema_text = self.schema.render([self.schema.tables()[x] for x in g.tables
                                                  if x in self.schema.tables()])
                ai = self.rewriter.llm_rewrites(sql, pa, findings + lint_d, schema_text, tuning["index_advice"],
                                                llm=llm)
                tuning["ai_provider"] = ai.get("provider")
                if ai.get("error"):
                    out["errors"].append(ai["error"])
            cands += ai.get("rewrites", [])
            tuning["ai_summary"] = ai.get("summary")
            lap("rewrite_generation", t)

            t = time.perf_counter()
            if blocked:
                tuning["rewrites"] = [dict(c, accepted=False, verdict="not verified (cost firewall)") for c in cands]
                tuning["settings_experiments"] = []
            else:
                try:
                    baseline = self.db.benchmark(sql, self.s.benchmark_runs)
                    tuning["baseline"] = baseline
                    tuning["rewrites"] = self.rewriter.verify(sql, cands, baseline)
                    tuning["settings_experiments"] = self.rewriter.settings_experiments(sql, pa, baseline)
                except psycopg.Error as e:
                    out["errors"].append(f"benchmark: {_err(e)}")
                    tuning["rewrites"] = [dict(c, accepted=False, verdict="not verified") for c in cands]
                    tuning["settings_experiments"] = []
            lap("verification", t)

            # indexes for the *rewritten* query (a sargable rewrite often unlocks an index)
            best = next((r for r in tuning.get("rewrites", []) if r.get("accepted")), None)
            if best:
                t = time.perf_counter()
                try:
                    pa2 = PlanAnalysis(self.db.explain(best["sql"]), table_rows)
                    adv2 = self.advisor.advise(best["sql"], pa2)
                    if adv2.get("recommended"):
                        tuning["index_advice_after_rewrite"] = adv2
                except psycopg.Error as e:
                    out["errors"].append(f"index advice for rewrite: {_err(e)}")
                lap("index_advice_rewrite", t)
                # run the tuned query and return ITS rows (proven identical to the original's)
                if execute and not blocked and out.get("result") is not None:
                    t = time.perf_counter()
                    try:
                        qr2 = self.db.run_query(best["sql"], self.s.max_rows)
                        res2 = qr2.as_dict()
                        if not pii_access:
                            res2["rows"], res2["masking"] = self.masker.apply(best["sql"], qr2.columns, qr2.rows)
                        res2.update(sql=best["sql"], original_ms=out["result"]["elapsed_ms"],
                                    speedup_x=best.get("speedup_x"))
                        out["result_tuned"] = res2
                    except psycopg.Error as e:
                        out["errors"].append(f"running the tuned query: {_err(e)}")
                    lap("execute_tuned", t)
            out["tuning"] = tuning
            out["recommendations"] = self._recommendations(pa, lint, tuning)
        out["duration_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
        return out

    def _recommendations(self, pa: PlanAnalysis, lint: list, tuning: dict) -> list[dict]:
        recs: list[dict] = []
        best = next((r for r in tuning.get("rewrites", []) if r.get("accepted")), None)  # sorted best-first
        if best:
            recs.append({"type": "rewrite", "title": f"Use the rewritten query ({best.get('speedup_x')}x faster)",
                         "action": best["sql"], "impact": f"measured {best['original_ms']} ms -> {best['rewrite_ms']} ms, identical results",
                         "evidence": best.get("rationale"), "verified": True, "_w": best.get("speedup_pct", 0) + 100})
        adv = tuning.get("index_advice") or {}
        adv_rw = tuning.get("index_advice_after_rewrite") or {}
        idx_items = [(r, "") for r in adv.get("recommended", [])]
        known = {r["ddl"] for r in adv.get("recommended", [])}
        idx_items += [(r, " - for the rewritten query") for r in adv_rw.get("recommended", []) if r["ddl"] not in known]
        for r, suffix in idx_items:
            recs.append({"type": "index", "title": f"Create index on {r['table']} ({', '.join(r['columns'])}){suffix}",
                         "action": r["ddl"],
                         "impact": (f"estimated cost -{r.get('marginal_gain_pct', r.get('gain_pct_alone'))}% "
                                    f"(planner what-if with HypoPG); ~{r.get('est_size_mb', '?')} MB")
                                   if r.get("verified") else
                                   "heuristic suggestion, not verified by the planner (install the HypoPG "
                                   "extension to measure its effect before creating it)",
                         "evidence": r.get("reason"), "verified": bool(r.get("verified")),
                         "_w": r.get("marginal_gain_pct", r.get("gain_pct_alone")) or 20})
        for s in tuning.get("settings_experiments", []):
            if s.get("helps"):
                recs.append({"type": "setting", "title": "Session setting: " + ", ".join(f"{k}={v}" for k, v in s["settings"].items()),
                             "action": s["how_to_apply"], "impact": f"measured {s['baseline_ms']} ms -> {s['with_setting_ms']} ms",
                             "evidence": "spill/JIT detected in plan", "verified": True, "_w": s["gain_pct"]})
        seen = set()
        for f in pa.findings:
            if f.code == "ROW_MISESTIMATE" and best and "wrapped in a function" in f.recommendation:
                continue  # caused by a non-sargable predicate that the accepted rewrite already removes
            if f.code == "ROW_MISESTIMATE" and f.relation and f.relation not in seen:
                seen.add(f.relation)
                recs.append({"type": "statistics", "title": f"Improve statistics on {f.relation}",
                             "action": f.recommendation, "impact": "better row estimates -> better join/scan choices",
                             "evidence": f.title, "verified": False, "_w": 15})
            if f.code == "HEAP_FETCHES":
                recs.append({"type": "maintenance", "title": f.title, "action": f.recommendation,
                             "impact": "true index-only scans", "evidence": f.detail, "verified": False, "_w": 5})
        accepted_rules = {r.get("rule", "") for r in tuning.get("rewrites", []) if r.get("accepted")}
        for f in lint:
            if f.severity in ("high", "medium") and not (f.code == "NON_SARGABLE" and "sargable_dates" in "".join(accepted_rules)) \
                    and not (f.code == "NOT_IN_SUBQUERY" and "not_in_to_not_exists" in "".join(accepted_rules)):
                recs.append({"type": "sql", "title": f.title, "action": f.recommendation, "impact": f.detail,
                             "evidence": "static analysis", "verified": False, "_w": 10 if f.severity == "high" else 4})
        recs.sort(key=lambda r: -r["_w"])
        for i, r in enumerate(recs, 1):
            r["priority"] = i
            r.pop("_w", None)
        return recs

    # ================================================================== other reports
    def workload_report(self, limit: int = 10, order_by: str = "total") -> dict:
        rep = self.workload.analyze(limit, order_by)
        for q in rep.get("top_queries", []):
            if q.get("is_select"):
                q["suggested_rewrites"] = self.rewriter.rule_rewrites(q["query"])
        return rep

    def health_report(self) -> dict:
        return self.health.run()

    def schema_info(self) -> list[dict]:
        return self.schema.as_json()

    # ================================================================== tool-using chat agent
    def _tools(self, dba: bool) -> list[dict]:
        tools = [
            {"name": "list_tables", "description": "List tables with row counts, sizes and comments.",
             "parameters": {"type": "object", "properties": {}}},
            {"name": "describe_tables", "description": "Columns, types, keys, FKs, indexes and sample values for tables.",
             "parameters": {"type": "object", "properties": {"tables": {"type": "array", "items": {"type": "string"},
                                                                         "description": "schema.table names"}},
                            "required": ["tables"]}},
            {"name": "run_sql", "description": "Run ONE read-only SELECT and get up to 50 rows. Use to answer data "
                                               "questions or inspect data distributions.",
             "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}},
            {"name": "analyze_and_tune_sql",
             "description": "Full performance analysis of a SELECT: EXPLAIN ANALYZE findings, anti-patterns, "
                            "HypoPG-verified index advice, verified rewrites, work_mem/JIT experiments.",
             "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}},
            {"name": "explain_sql", "description": "Estimated plan (no execution) of a SELECT, optionally with "
                                                   "hypothetical indexes (CREATE INDEX statements) to test what-if.",
             "parameters": {"type": "object", "properties": {
                 "sql": {"type": "string"},
                 "hypothetical_indexes": {"type": "array", "items": {"type": "string"}}}, "required": ["sql"]}},
        ]
        if dba:
            tools += [
                {"name": "top_queries", "description": "Most expensive statements from pg_stat_statements.",
                 "parameters": {"type": "object", "properties": {
                     "order_by": {"type": "string", "enum": ["total", "mean", "calls", "io", "temp"]},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 25}}}},
                {"name": "analyze_workload", "description": "Analyse the top workload queries and return "
                                                            "workload-wide index recommendations.",
                 "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 15}}}},
                {"name": "health_check", "description": "Database health: indexes (duplicate/unused/missing FK), bloat, "
                                                        "vacuum/analyze, cache, locks, connections, settings.",
                 "parameters": {"type": "object", "properties": {}}},
            ]
        return tools

    def _run_tool(self, name: str, args: dict, *, dba: bool, pii_access: bool) -> str:
        def dump(o: Any, limit: int = self.s.tool_result_max_chars) -> str:
            s = json.dumps(o, default=jsonable)
            return s if len(s) <= limit else s[:limit] + '..."(truncated)"'

        if name == "list_tables":
            return dump([{"table": t.fqn, "rows": t.est_rows, "size_mb": round(t.size_bytes / 1048576, 1),
                          "comment": t.comment} for t in self.schema.tables().values()])
        if name == "describe_tables":
            tabs = self.schema.tables()
            names = [n if "." in n else f"{self.s.schemas[0]}.{n}" for n in args.get("tables", [])]
            found = [tabs[n] for n in names if n in tabs]
            return self.schema.render(found) if found else "no such tables; call list_tables"
        if name == "run_sql":
            g = self.guard.check(args.get("sql", ""))
            if not g.ok:
                return "BLOCKED: " + "; ".join(g.errors)
            static = self.db.explain(g.sql)
            if static["Plan"]["Total Cost"] > self.s.max_plan_cost:
                return f"BLOCKED by cost firewall (estimated cost {static['Plan']['Total Cost']:,.0f}). Narrow the query."
            qr = self.db.run_query(g.sql, 50)
            rows = qr.rows
            if not pii_access:
                rows, _ = self.masker.apply(g.sql, qr.columns, qr.rows)
            return dump({"columns": qr.columns, "rows": rows, "truncated": qr.truncated,
                         "elapsed_ms": round(qr.elapsed_ms, 1)})
        if name == "analyze_and_tune_sql":
            r = self.analyze_sql(args.get("sql", ""), execute=False, tune=True, pii_access=pii_access)
            if r["status"] != "ok":
                return dump({"status": r["status"], "error": r.get("error")})
            perf, tun = r["performance"], r.get("tuning", {})
            return dump({
                "metrics": {k: perf["metrics"].get(k) for k in ("execution_ms", "planning_ms", "total_cost",
                                                                "actual_rows", "cache_hit_pct", "temp_written_mb",
                                                                "worst_misestimate", "seq_scans", "indexes_used")},
                "grade": perf["grade"], "plan": perf["plan_text"][:3000],
                "findings": [f"[{f['severity']}] {f['title']} -> {f['recommendation']}" for f in perf["findings"]],
                "anti_patterns": [f"[{f['severity']}] {f['title']} -> {f['recommendation']}" for f in perf["lint"]],
                "index_advice": [{"ddl": x["ddl"], "est_cost_gain_pct": x.get("marginal_gain_pct")}
                                 for x in (tun.get("index_advice") or {}).get("recommended", [])],
                "rewrites": [{"sql": x["sql"], "verdict": x.get("verdict")} for x in tun.get("rewrites", [])],
                "settings": [{"settings": x["settings"], "gain_pct": x.get("gain_pct")}
                             for x in tun.get("settings_experiments", [])],
            })
        if name == "explain_sql":
            g = self.guard.check(args.get("sql", ""))
            if not g.ok:
                return "BLOCKED: " + "; ".join(g.errors)
            hypo = [h for h in args.get("hypothetical_indexes") or [] if re.match(r"^\s*create\s+index\b", h, re.I)]
            if hypo and not self.db.has_extension("hypopg"):
                return "hypopg extension is not installed; cannot test hypothetical indexes"
            res = self.db.plan_costs_with_hypo(g.sql, [[]] + ([hypo] if hypo else []))
            outp = {"baseline_cost": res[0].get("total_cost"),
                    "baseline_plan": PlanAnalysis({"Plan": res[0]["plan"]}).text_tree(30) if "plan" in res[0] else res[0].get("error")}
            if hypo:
                r1 = res[1]
                outp.update({"with_indexes_cost": r1.get("total_cost"), "error": r1.get("error"),
                             "indexes_used": [u["ddl"] for u in r1.get("used", [])],
                             "plan_with_indexes": PlanAnalysis({"Plan": r1["plan"]}).text_tree(30) if "plan" in r1 else None})
            return dump(outp)
        if not dba:
            return f"tool {name} requires the dba role"
        if name == "top_queries":
            rows = self.workload.top_queries(int(args.get("limit", 10)), args.get("order_by", "total"))
            return dump([{k: r[k] for k in ("queryid", "query", "calls", "total_exec_time", "mean_exec_time",
                                            "pct_total_time", "cache_hit_pct", "temp_blks_written")} for r in rows])
        if name == "analyze_workload":
            rep = self.workload_report(int(args.get("limit", 5)))
            return dump({"index_recommendations": rep.get("workload_index_recommendations"),
                         "queries": [{"query": q["query"][:300], "pct_total_time": q.get("pct_total_time"),
                                      "mean_ms": q.get("mean_exec_time"),
                                      "findings": [f["title"] for f in (q.get("plan") or {}).get("findings", [])],
                                      "lint": [f["title"] for f in q.get("lint", [])],
                                      "note": q.get("analysis_note")} for q in rep.get("top_queries", [])]})
        if name == "health_check":
            h = self.health_report()
            return dump({"score": h["score"], "checks": [{k: c[k] for k in ("check", "status", "summary", "recommendation")}
                                                         for c in h["checks"]], "largest_tables": h["largest_tables"]})
        return f"unknown tool {name}"

    def chat(self, messages: list[dict], *, dba: bool = False, pii_access: bool = False, max_steps: int = 8,
             llm_name: str | None = None) -> dict:
        t0 = time.perf_counter()
        try:
            llm = self.pick_llm(llm_name)
        except ValueError as e:
            return {"status": "error", "error": str(e)}
        if not llm:
            return {"status": "error", "error": f"No LLM available ({self.llm_error})"}
        convo = [{"role": m["role"], "content": str(m.get("content", ""))} for m in messages
                 if m.get("role") in ("user", "assistant") and m.get("content")]
        if not convo or convo[-1]["role"] != "user":
            return {"status": "error", "error": "last message must be from the user"}
        if not llm.supports_tools:  # models without tool calling: deterministic pipeline instead
            r = self.ask(convo[-1]["content"], pii_access=pii_access, llm_name=llm_name)
            return {"status": "ok", "answer": None, "fallback": "pipeline", "result": r, "trace": []}
        tabs = ", ".join(f"{t.fqn} (~{t.est_rows:,} rows)" for t in self.schema.tables().values())
        system = (
            "You are an expert PostgreSQL DBA and data analyst agent with STRICTLY READ-ONLY access "
            f"(PostgreSQL {self.db.server_version_num // 10000}). Tables: {tabs}.\n"
            "Use the tools to ground every claim in real data, real plans and measurements - never guess numbers. "
            "For data questions: describe the relevant tables, write one efficient SELECT, run it, and answer. "
            "For performance questions: use analyze_and_tune_sql / explain_sql (with hypothetical indexes for "
            "what-if) and, if available, top_queries / analyze_workload / health_check. "
            "You cannot and must not modify anything: present DDL (CREATE INDEX CONCURRENTLY, ANALYZE, settings) "
            "as recommendations for a human DBA to review, with the measured or estimated impact. "
            "Final answers: concise markdown, lead with the answer, SQL in ```sql blocks.")
        tools = self._tools(dba)
        trace: list[dict] = []
        providers_used: set[str] = set()
        usage = {"input_tokens": 0, "output_tokens": 0}
        for _step in range(max_steps):
            try:
                resp = llm.chat(system, convo, tools)
            except LLMError as e:
                return {"status": "error", "error": str(e), "trace": trace}
            providers_used.add(resp.provider or llm.name)
            for k in usage:
                usage[k] += int(resp.usage.get(k, 0) or 0)
            convo.append(resp.as_message())
            if not resp.tool_calls:
                return {"status": "ok", "answer": resp.text, "trace": trace, "usage": usage,
                        "llm": llm.describe(), "providers_used": sorted(providers_used),
                        "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
            for tc in resp.tool_calls:
                t1 = time.perf_counter()
                try:
                    result, is_err = self._run_tool(tc.name, tc.arguments or {}, dba=dba, pii_access=pii_access), False
                except (psycopg.Error, ValueError) as e:
                    result, is_err = f"ERROR: {_err(e)}", True
                trace.append({"tool": tc.name, "args": tc.arguments, "is_error": is_err,
                              "ms": round((time.perf_counter() - t1) * 1000, 1), "result_preview": result[:1500]})
                convo.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": result,
                              "is_error": is_err})
        try:  # step budget exhausted: ask for a final answer without tools
            convo.append({"role": "user", "content": "Tool budget reached. Give your best final answer now."})
            resp = llm.chat(system, convo, tools)  # tools must stay defined while tool blocks exist
            return {"status": "ok", "answer": resp.text or "(stopped: tool budget exhausted)", "trace": trace,
                    "usage": usage, "truncated": True,
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
        except LLMError as e:
            return {"status": "error", "error": str(e), "trace": trace}
