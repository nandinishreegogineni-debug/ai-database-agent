"""End-to-end agent pipeline with a scripted LLM (deterministic)."""
from tests.conftest import REVENUE_SQL


def test_ask_self_corrects_runs_and_tunes(agent):
    r = agent.ask("Which 5 countries generated the most delivered revenue in 2025?")
    assert r["status"] == "ok", r.get("error")
    gen = r["generation"]
    assert gen["attempts"] == 2 and "does not exist" in gen["attempt_log"][0]["error"]
    assert r["sql"] == REVENUE_SQL
    assert r["result"]["row_count"] == 5
    perf = r["performance"]
    assert perf["metrics"]["analyzed"] and perf["grade"] in "ABCDF"
    assert any(f["code"] == "NON_SARGABLE" for f in perf["lint"])
    rw = r["tuning"]["rewrites"]
    accepted = [x for x in rw if x.get("accepted")]
    rejected = [x for x in rw if not x.get("accepted")]
    assert accepted, rw
    assert any("NOT equivalent" in (x.get("verdict") or "") for x in rejected), "wrong LLM rewrite must be rejected"
    assert r["recommendations"][0]["type"] == "rewrite"
    assert any(x["type"] == "index" for x in r["recommendations"])


def test_llm_generated_write_never_runs(agent):
    r = agent.ask("delete everything")
    assert r["generation"]["attempt_log"][0]["error"].startswith("guard:")
    assert r["status"] == "ok" and r["sql"].lstrip().upper().startswith("SELECT")


def test_raw_dml_is_blocked(agent):
    r = agent.ask("DELETE FROM shop.orders WHERE order_id = 1")
    assert r["status"] == "blocked"


def test_clarification(agent):
    r = agent.ask("ambiguous")
    assert r["status"] == "clarification"


def test_pii_masking_through_aliases(agent):
    r = agent.ask("SELECT c.email AS contact, split_part(c.email, '@', 2) AS dom, c.phone, c.first_name "
                  "FROM shop.customers c ORDER BY c.customer_id LIMIT 3", tune=False)
    m = r["result"]["masking"]
    assert set(m["masked_columns"]) == {"contact", "dom", "phone"}
    assert all("***" in row[0] for row in r["result"]["rows"])
    raw = agent.ask("SELECT c.email FROM shop.customers c ORDER BY 1 LIMIT 1", tune=False, pii_access=True)
    assert "***" not in raw["result"]["rows"][0][0]


def test_cost_firewall(agent):
    r = agent.ask("SELECT o.order_id FROM shop.orders o, shop.order_items i, shop.payments p", tune=False)
    assert r["cost_firewall"]["blocked"] and "result" not in r


def test_chat_agent_uses_tools_and_is_blocked_from_writes(agent):
    r = agent.chat([{"role": "user", "content": "Why are customer lookups slow?"}], dba=True)
    assert r["status"] == "ok"
    tools = [t["tool"] for t in r["trace"]]
    assert tools == ["explain_sql", "run_sql", "run_sql"]
    assert "BLOCKED" in r["trace"][1]["result_preview"]          # DROP TABLE refused
    assert '"n"' in r["trace"][2]["result_preview"]
    assert "indexes_used" in r["trace"][0]["result_preview"]
    assert "CREATE INDEX" in r["answer"]


def test_analyst_chat_has_no_dba_tools(agent):
    names = {t["name"] for t in agent._tools(dba=False)}
    assert "health_check" not in names and "top_queries" not in names


def test_tuned_query_is_executed_and_returns_same_rows(agent):
    sql = ("SELECT c.customer_id, c.city FROM shop.customers c WHERE c.country = 'India' "
           "AND c.customer_id NOT IN (SELECT customer_id FROM shop.support_tickets) ORDER BY 1 LIMIT 20")
    r = agent.analyze_sql(sql)
    t = r["result_tuned"]
    assert "NOT EXISTS" in t["sql"] and t["original_ms"] == r["result"]["elapsed_ms"]
    assert t["rows"] == r["result"]["rows"] and t["row_count"] == 20
