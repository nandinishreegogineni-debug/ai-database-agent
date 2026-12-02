"""Natural language -> SQL with schema linking, safety validation and self-correction."""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field

import psycopg

from .db import ReadOnlyDatabase
from .guard import SQLGuard
from .llm import LLMError, LLMProvider, extract_json, extract_sql
from .schema import SchemaIntrospector

SYSTEM_PROMPT = """You are a senior PostgreSQL data analyst and performance engineer working inside a READ-ONLY database agent.
Translate the user's question into ONE correct, efficient PostgreSQL {pg_version} SELECT statement.

Output format - reply with ONLY a JSON object, no prose:
{{"sql": "<single SELECT>", "explanation": "<one or two sentences in plain English>", "assumptions": ["..."], "confidence": 0.0-1.0}}
If the question cannot be answered from the schema, or is genuinely ambiguous, reply:
{{"sql": null, "clarification": "<the question you need answered>"}}

Rules
1. Read-only: exactly one SELECT (CTEs allowed). Never INSERT/UPDATE/DELETE/DDL/SET, never two statements.
2. Use ONLY tables and columns from the schema. Always schema-qualify tables (e.g. shop.orders o) and qualify every column with its alias.
3. Sargable predicates: compare raw columns with constants. Write
     o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'
   NOT  EXTRACT(YEAR FROM o.order_date) = 2025,  o.order_date::date = ...,  lower(c.email) = ...
4. No SELECT *. Explicit JOIN ... ON. Use EXISTS / NOT EXISTS instead of IN / NOT IN with subqueries or DISTINCT to de-duplicate joins.
5. Row listings: add ORDER BY and LIMIT (default LIMIT 100 unless the user asks for a number or "all"). Rankings ("top N") need ORDER BY + LIMIT N.
6. Today is {today}. Express relative dates against CURRENT_DATE on the constant side, e.g.
   last calendar year: o.order_date >= date_trunc('year', CURRENT_DATE) - INTERVAL '1 year' AND o.order_date < date_trunc('year', CURRENT_DATE)
7. Categorical filters must use the exact values listed in the schema comments ("values: ...").
8. Money: ROUND(..., 2). Give every output column a readable snake_case alias.
9. Prefer window functions, FILTER (WHERE ...) and a single pass over large tables instead of repeated subqueries.
10. Aggregate on the smallest possible row set first (filter early, then join to dimension tables).
"""

EXAMPLE = """Example (different schema):
QUESTION: How many tickets did each agent close last month?
{"sql": "SELECT a.agent_name, COUNT(*) AS tickets_closed FROM crm.tickets t JOIN crm.agents a ON a.agent_id = t.agent_id WHERE t.closed_at >= date_trunc('month', CURRENT_DATE) - INTERVAL '1 month' AND t.closed_at < date_trunc('month', CURRENT_DATE) GROUP BY a.agent_name ORDER BY tickets_closed DESC", "explanation": "Counts tickets closed in the previous calendar month per agent.", "assumptions": ["'last month' = previous calendar month"], "confidence": 0.9}"""


@dataclass
class NL2SQLResult:
    question: str
    sql: str | None = None
    explanation: str | None = None
    assumptions: list[str] = field(default_factory=list)
    confidence: float | None = None
    clarification: str | None = None
    attempts: list[dict] = field(default_factory=list)
    tables_in_context: list[str] = field(default_factory=list)
    estimated_cost: float | None = None
    estimated_rows: int | None = None
    error: str | None = None
    usage: dict = field(default_factory=dict)
    provider_used: str | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


class NL2SQL:
    def __init__(self, llm: LLMProvider | None, db: ReadOnlyDatabase, schema: SchemaIntrospector,
                 guard: SQLGuard, max_attempts: int = 3):
        self.llm, self.db, self.schema, self.guard = llm, db, schema, guard
        self.max_attempts = max_attempts

    def _system(self) -> str:
        v = self.db.server_version_num
        return SYSTEM_PROMPT.format(pg_version=f"{v // 10000}", today=_dt.date.today().isoformat()) + "\n" + EXAMPLE

    def generate(self, question: str, history: list[dict] | None = None,
                 llm: LLMProvider | None = None) -> NL2SQLResult:
        llm = llm or self.llm
        res = NL2SQLResult(question=question)
        if llm is None:
            res.error = "no LLM configured"
            return res
        tables = self.schema.link(question)
        res.tables_in_context = [t.fqn for t in tables]
        messages: list[dict] = []
        for h in (history or [])[-6:]:  # follow-up questions ("now only for India")
            if h.get("question") and h.get("sql"):
                messages.append({"role": "user", "content": f"QUESTION: {h['question']}"})
                messages.append({"role": "assistant", "content": f'{{"sql": {_q(h["sql"])}}}'})
        messages.append({"role": "user", "content":
                         f"SCHEMA:\n{self.schema.render(tables)}\n\nQUESTION: {question}"})
        widened = False
        usage = {"input_tokens": 0, "output_tokens": 0}

        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = llm.chat(self._system(), messages, json_mode=True)
            except LLMError as e:
                res.error = str(e)
                return res
            for k in usage:
                usage[k] += int(resp.usage.get(k, 0) or 0)
            res.provider_used = resp.provider
            obj = extract_json(resp.text)
            if obj is None:
                sql = extract_sql(resp.text)
                obj = {"sql": sql} if sql else None
            rec = {"attempt": attempt, "raw": resp.text[:4000]}
            if obj is None:
                feedback = "Your reply was not a JSON object. Reply with ONLY the JSON object described."
                rec["error"] = "unparseable reply"
            elif not obj.get("sql"):
                res.clarification = obj.get("clarification") or "Could you rephrase the question?"
                res.attempts.append(rec)
                res.usage = usage
                return res
            else:
                sql = str(obj["sql"]).strip()
                rec["sql"] = sql
                g = self.guard.check(sql)
                if not g.ok:
                    rec["error"] = "guard: " + "; ".join(g.errors)
                    feedback = (f"The SQL was rejected by the read-only safety guard: {'; '.join(g.errors)}. "
                                "Return a corrected single SELECT using only the schema tables.")
                    if any("unknown" in e for e in g.errors) and not widened:
                        widened = True
                        feedback += "\nFULL SCHEMA:\n" + self.schema.render(list(self.schema.tables().values()), False)
                else:
                    try:
                        plan = self.db.explain(g.sql)["Plan"]   # planning only: catches bad columns/types
                    except psycopg.Error as e:
                        msg = (getattr(e, "diag", None) and e.diag.message_primary) or str(e).splitlines()[0]
                        hint = getattr(getattr(e, "diag", None), "message_hint", None)
                        rec["error"] = f"postgres: {msg}"
                        feedback = f"PostgreSQL rejected the SQL: {msg}" + (f" (hint: {hint})" if hint else "") + \
                                   ". Fix it and reply with the JSON object again."
                    else:
                        res.sql = g.sql
                        res.explanation = obj.get("explanation")
                        res.assumptions = list(obj.get("assumptions") or [])
                        try:
                            res.confidence = float(obj["confidence"]) if obj.get("confidence") is not None else None
                        except (TypeError, ValueError):
                            res.confidence = None
                        res.estimated_cost = plan.get("Total Cost")
                        res.estimated_rows = plan.get("Plan Rows")
                        res.attempts.append(rec)
                        res.usage = usage
                        return res
            res.attempts.append(rec)
            messages.append({"role": "assistant", "content": resp.text or "(empty)"})
            messages.append({"role": "user", "content": feedback})

        res.error = "could not produce valid SQL after %d attempts: %s" % (
            self.max_attempts, res.attempts[-1].get("error") if res.attempts else "unknown")
        res.usage = usage
        return res


def _q(s: str) -> str:
    import json
    return json.dumps(s)
