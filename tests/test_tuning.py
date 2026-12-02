"""Performance analysis + tuning engine against the sample database."""
from agent.plan_analyzer import PlanAnalysis
from agent.sql_linter import lint_sql

NON_SARGABLE = ("SELECT c.country, count(*) n FROM shop.orders o JOIN shop.customers c ON c.customer_id = o.customer_id "
                "WHERE extract(year from o.order_date) = 2025 AND o.status = 'delivered' GROUP BY 1")


def test_plan_analyzer_detects_seq_scan_and_misestimate(agent):
    pa = PlanAnalysis(agent.db.explain(NON_SARGABLE, analyze=True),
                      {k: v.est_rows for k, v in agent.schema.tables().items()})
    codes = {f.code for f in pa.findings}
    assert "SEQ_SCAN_FILTER" in codes
    assert "ROW_MISESTIMATE" in codes
    mis = [f for f in pa.findings if f.code == "ROW_MISESTIMATE"]
    assert len(mis) == 1, "misestimate should be reported once, at the node that introduces it"
    assert pa.metrics["execution_ms"] > 0 and pa.metrics["cache_hit_pct"] is not None
    assert pa.scan_info["shop.orders"]["nonsargable_cols"] == ["order_date"]


def test_linter():
    codes = {f.code for f in lint_sql(
        "SELECT * FROM shop.customers c WHERE c.customer_id NOT IN (SELECT customer_id FROM shop.support_tickets) "
        "AND lower(c.email) = 'x' AND c.city LIKE '%bai' ORDER BY random() OFFSET 5000")}
    assert {"SELECT_STAR", "NOT_IN_SUBQUERY", "NON_SARGABLE", "LEADING_WILDCARD", "ORDER_BY_RANDOM",
            "LARGE_OFFSET"} <= codes


def test_index_advisor_hypopg_customer_lookup(agent):
    sql = "SELECT order_id, total_amount FROM shop.orders WHERE customer_id = 4242 ORDER BY order_date DESC LIMIT 20"
    adv = agent.advisor.advise(sql, PlanAnalysis(agent.db.explain(sql)))
    assert adv["verified_with"] == "hypopg"
    rec = adv["recommended"][0]
    assert rec["table"] == "shop.orders" and rec["columns"][0] == "customer_id"
    assert adv["gain_pct"] > 90
    assert "CONCURRENTLY" in rec["ddl"]
    assert "(hypothetical)" in adv["plan_after"]


def test_index_advisor_multi_table_and_expression(agent):
    sql = ("SELECT o.order_id FROM shop.orders o JOIN shop.customers c ON c.customer_id = o.customer_id "
           "WHERE c.email = 'user4242@example.com'")
    adv = agent.advisor.advise(sql)
    tables = {r["table"] for r in adv["recommended"]}
    assert tables == {"shop.orders", "shop.customers"}, adv
    adv2 = agent.advisor.advise("SELECT customer_id FROM shop.customers WHERE lower(email) = 'user1@example.com'")
    assert adv2["recommended"][0]["columns"] == ["lower(email)"]


def test_index_advisor_ignores_existing_index(agent):
    adv = agent.advisor.advise("SELECT order_item_id FROM shop.order_items WHERE order_id = 42")
    assert not adv["recommended"]


def test_rule_rewrites_are_verified(agent):
    sql = ("SELECT c.customer_id, c.city FROM shop.customers c WHERE c.country = 'India' "
           "AND c.customer_id NOT IN (SELECT customer_id FROM shop.support_tickets) ORDER BY 1 LIMIT 20")
    cands = agent.rewriter.rule_rewrites(sql)
    assert cands and "NOT EXISTS" in cands[0]["sql"]
    res = agent.rewriter.verify(sql, cands)
    assert res[0]["same_results"] and res[0]["accepted"], res[0]["verdict"]


def test_non_equivalent_rewrite_rejected(agent):
    sql = "SELECT count(*) FROM shop.orders WHERE status = 'delivered'"
    res = agent.rewriter.verify(sql, [{"source": "test", "sql": "SELECT count(*) FROM shop.orders"}])
    assert not res[0]["accepted"] and "NOT equivalent" in res[0]["verdict"]


def test_date_rewrites(agent):
    for sql in ["SELECT count(*) FROM shop.orders o WHERE o.order_date::date = DATE '2025-03-01'",
                "SELECT count(*) FROM shop.orders o WHERE date_trunc('month', o.order_date) = DATE '2025-03-01'",
                "SELECT count(*) FROM shop.orders o WHERE EXTRACT(YEAR FROM o.order_date) BETWEEN 2023 AND 2024"]:
        cands = agent.rewriter.rule_rewrites(sql)
        assert cands, sql
        res = agent.rewriter.verify(sql, cands)
        assert res[0]["same_results"], (sql, res[0])


def test_workload_and_health(agent):
    w = agent.workload_report(limit=5)
    assert w["available"] and "top_queries" in w
    h = agent.health_report()
    checks = {c["check"]: c for c in h["checks"]}
    assert checks["duplicate_indexes"]["status"] == "warn"      # idx_orders_status_dup
    assert checks["redundant_indexes"]["status"] == "warn"      # idx_products_brand
    assert checks["missing_fk_indexes"]["status"] == "warn"
    assert all(c["status"] != "unknown" for c in h["checks"]), [c for c in h["checks"] if c["status"] == "unknown"]


def test_full_pipeline_without_hypopg(agent, monkeypatch):
    """Windows PostgreSQL has no HypoPG: every path must work with heuristic (unverified) index advice."""
    monkeypatch.setitem(agent.db._ext_cache, "hypopg", False)
    sql = "SELECT payment_id, amount FROM shop.payments WHERE order_id = 777"
    r = agent.analyze_sql(sql)                               # includes the LLM rewrite prompt
    assert r["status"] == "ok", r.get("error")
    recs = r["tuning"]["index_advice"]["recommended"]
    assert recs and recs[0]["verified"] is False and "gain_pct_alone" not in recs[0]
    assert any(x["type"] == "index" and "not verified" in x["impact"] for x in r["recommendations"])
    w = agent.workload_report(limit=5)
    assert w["available"]
    from agent.report import render_analysis, render_workload
    assert "heuristic" in render_analysis(r) and render_workload(w)
