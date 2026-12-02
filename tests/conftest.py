"""Test fixtures. Integration tests need the sample database (see README) and these env vars:
    DATABASE_URL       read-only agent DSN   (default: ai_agent_ro on localhost/shopdb)
    ADMIN_DATABASE_URL superuser DSN, only used to prove the role cannot write (optional)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.config import Settings  # noqa: E402
from agent.llm import LLMResponse, ScriptedLLM, ToolCall  # noqa: E402

REVENUE_SQL_BAD = ("SELECT c.country, SUM(o.amount) FROM shop.orders o JOIN shop.customers c "
                   "ON c.customer_id = o.customer_id GROUP BY 1")
REVENUE_SQL = ("SELECT c.country, ROUND(SUM(o.total_amount), 2) AS revenue, COUNT(*) AS orders "
               "FROM shop.orders o JOIN shop.customers c ON c.customer_id = o.customer_id "
               "WHERE EXTRACT(YEAR FROM o.order_date) = 2025 AND o.status = 'delivered' "
               "GROUP BY c.country ORDER BY revenue DESC LIMIT 5")
REVENUE_SQL_FAST = REVENUE_SQL.replace(
    "EXTRACT(YEAR FROM o.order_date) = 2025",
    "o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'")


def scripted_responder(system: str, messages: list[dict], tools):
    """Plays the LLM: NL->SQL (wrong first, then corrected), rewrite proposals, and a tool-using chat."""
    last = messages[-1].get("content") if isinstance(messages[-1].get("content"), str) else ""
    if "Translate the user's question" in system:
        if "QUESTION: delete everything" in last:
            return json.dumps({"sql": "DELETE FROM shop.orders", "explanation": "x"})
        if "QUESTION: ambiguous" in last:
            return json.dumps({"sql": None, "clarification": "Which metric do you mean?"})
        if "rejected" in last or "safety guard" in last:
            return json.dumps({"sql": REVENUE_SQL, "explanation": "Top countries by delivered 2025 revenue.",
                               "assumptions": ["revenue = delivered total_amount"], "confidence": 0.9})
        return "```json\n" + json.dumps({"sql": REVENUE_SQL_BAD, "explanation": "first try"}) + "\n```"
    if "performance engineer" in system:
        return json.dumps({"summary": "EXTRACT() on order_date makes the filter non-sargable.",
                           "rewrites": [{"sql": REVENUE_SQL_FAST, "rationale": "sargable date range"},
                                        {"sql": REVENUE_SQL.replace("EXTRACT(YEAR FROM o.order_date) = 2025 AND ", ""),
                                         "rationale": "WRONG: drops a filter"}]})
    if tools:  # chat agent
        n_tool_results = sum(1 for m in messages if m["role"] == "tool")
        if n_tool_results == 0:
            return LLMResponse("", [ToolCall("t1", "explain_sql", {
                "sql": "SELECT order_id FROM shop.orders WHERE customer_id = 42",
                "hypothetical_indexes": ["CREATE INDEX ON shop.orders (customer_id)"]})])
        if n_tool_results == 1:
            return LLMResponse("", [ToolCall("t2", "run_sql", {"sql": "DROP TABLE shop.orders"}),
                                    ToolCall("t3", "run_sql", {"sql": "SELECT count(*) AS n FROM shop.orders WHERE customer_id = 42"})])
        return LLMResponse("Customer lookups scan the whole orders table. **Fix:** "
                           "```sql\nCREATE INDEX CONCURRENTLY ON shop.orders (customer_id);\n```")
    return "{}"


@pytest.fixture(scope="session")
def settings(tmp_path_factory) -> Settings:
    s = Settings()
    d = tmp_path_factory.mktemp("agentdata")
    s.users_file = d / "users.json"
    s.audit_db = d / "audit.sqlite"
    s.benchmark_runs = 2
    s.secret_key = "test-secret"
    return s


@pytest.fixture(scope="session")
def agent(settings):
    from agent.core import DBTuningAgent
    a = DBTuningAgent(settings, llm=ScriptedLLM(scripted_responder))
    yield a
    a.close()


@pytest.fixture(scope="session")
def admin_dsn():
    dsn = os.getenv("ADMIN_DATABASE_URL")
    if not dsn:
        pytest.skip("ADMIN_DATABASE_URL not set")
    return dsn
