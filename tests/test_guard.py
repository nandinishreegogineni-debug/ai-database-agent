"""SQL firewall unit tests (no database needed)."""
import pytest

from agent.guard import SQLGuard

KNOWN = {"shop.orders", "shop.customers", "shop.order_items", "shop.products"}
g = SQLGuard(["shop"], KNOWN)

ALLOWED = [
    "SELECT order_id FROM shop.orders WHERE status = 'delivered' LIMIT 10;",
    "WITH t AS (SELECT customer_id, sum(total_amount) s FROM orders GROUP BY 1) SELECT customer_id, s FROM t ORDER BY s DESC LIMIT 5",
    "SELECT 'a;b' AS x FROM shop.orders",
    "select $$;drop table x$$ as x from shop.orders",
    "SELECT o.order_id FROM shop.orders o JOIN shop.customers c ON c.customer_id = o.customer_id UNION ALL SELECT 1",
    "select x from generate_series(1, 10) x",
    "SELECT count(*) FILTER (WHERE status = 'paid') FROM shop.orders -- trailing comment; DROP TABLE x",
]

BLOCKED = {
    "SELECT 1; DROP TABLE shop.orders": "multiple statements",
    "DELETE FROM shop.orders": "only read queries",
    "UPDATE shop.orders SET status = 'x'": "only read queries",
    "INSERT INTO shop.orders VALUES (1)": "only read queries",
    "WITH d AS (DELETE FROM shop.orders RETURNING *) SELECT * FROM d": "DELETE",
    "SELECT * INTO newtab FROM shop.orders": "INTO",
    "SELECT * FROM shop.orders FOR UPDATE": "row locking",
    "SELECT pg_sleep(100)": "pg_sleep",
    "SELECT query_to_xml('delete from shop.orders', true, true, '')": "query_to_xml",
    "SELECT * FROM pg_catalog.pg_authid": "schema 'pg_catalog'",
    "SELECT * FROM pg_stat_activity": "non-permitted table",
    "SELECT * FROM shop.secret_table": "non-permitted table",
    "SELECT lo_import('/etc/passwd')": "lo_import",
    "SELECT dblink_exec('x', 'drop table y')": "dblink_exec",
    "SELECT set_config('default_transaction_read_only', 'off', false)": "set_config",
    "SELECT nextval('shop.seq')": "nextval",
    "COPY shop.orders TO '/tmp/x'": "only read queries",
    "BEGIN; UPDATE shop.orders SET status='x'; COMMIT": "multiple statements",
    "VACUUM shop.orders": "only read queries",
    "EXPLAIN ANALYZE DELETE FROM shop.orders": "only read queries",
    "SELECT pg_advisory_lock(1)": "pg_advisory_lock",
    "select txid_current()": "txid_current",
    "SELECT pg_read_file('/etc/passwd')": "pg_read_file",
    "SELECT hypopg_create_index('create index on shop.orders(status)')": "hypopg",
    "": "empty",
}


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    r = g.check(sql)
    assert r.ok, r.errors


@pytest.mark.parametrize("sql,why", BLOCKED.items())
def test_blocked(sql, why):
    r = g.check(sql)
    assert not r.ok
    assert any(why.lower() in e.lower() for e in r.errors), r.errors


def test_select_star_warning():
    r = g.check("SELECT * FROM shop.orders LIMIT 1")
    assert r.ok and any("SELECT *" in w for w in r.warnings)


def test_tables_reported():
    r = g.check("SELECT 1 FROM shop.orders o JOIN customers c ON true")
    assert r.tables == ["shop.customers", "shop.orders"]
