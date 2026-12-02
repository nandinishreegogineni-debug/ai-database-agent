"""The agent's database role must be unable to change anything - even if the SQL firewall were bypassed."""
import psycopg
import pytest


def test_role_report_is_read_only(agent):
    rep = agent.db.verify_readonly_role()
    assert rep["ok"], rep["problems"]
    assert rep["rolsuper"] is False and rep["db_temp"] is False


WRITES = [
    "INSERT INTO shop.regions VALUES (99, 'x')",
    "UPDATE shop.orders SET status = 'paid' WHERE order_id = 1",
    "DELETE FROM shop.orders WHERE order_id = 1",
    "TRUNCATE shop.reviews",
    "CREATE TABLE shop.evil(x int)",
    "CREATE TEMP TABLE evil(x int)",
    "CREATE INDEX ON shop.orders(status)",
    "DROP TABLE shop.orders",
    "ALTER TABLE shop.orders ADD COLUMN x int",
    "SELECT lo_create(0)",
    "SELECT nextval('shop.orders_order_id_seq')",
]


@pytest.mark.parametrize("sql", WRITES)
def test_role_cannot_write_even_in_read_write_tx(settings, sql):
    """Bypass every application layer: raw connection, explicit READ WRITE transaction."""
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        with pytest.raises(psycopg.Error):
            with conn.transaction():
                conn.execute("SET TRANSACTION READ WRITE")
                conn.execute(sql)


def test_grant_by_agent_is_a_no_op(settings):
    """PostgreSQL answers a GRANT from a non-owner with a WARNING (not an error) and grants nothing."""
    q = "SELECT relacl::text FROM pg_class WHERE oid = 'shop.orders'::regclass"
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        before = conn.execute(q).fetchone()[0]
        with conn.transaction():
            conn.execute("SET TRANSACTION READ WRITE")
            conn.execute("GRANT SELECT ON shop.orders TO PUBLIC")
        assert conn.execute(q).fetchone()[0] == before


@pytest.mark.parametrize("sql", ["DELETE FROM shop.orders WHERE order_id = 1",
                                 "SELECT set_config('transaction_read_only', 'off', true)"])
def test_db_layer_read_only_tx_blocks_writes_without_guard(agent, sql):
    """Even calling the DB layer directly (no firewall) cannot write: READ ONLY tx + role privileges."""
    with pytest.raises(psycopg.Error):
        agent.db.run_query(sql)


def test_statement_timeout_applies(agent):
    with pytest.raises(psycopg.errors.QueryCanceled):
        agent.db.run_query("SELECT count(*) FROM shop.order_items a, shop.order_items b", timeout_ms=300)


def test_data_unchanged(agent):
    n = agent.db.scalar("SELECT count(*) FROM shop.regions")
    assert n == 6
