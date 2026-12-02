"""Generate a realistic application workload on shopdb so pg_stat_statements has something to analyse.

Runs as an *application* user (not the read-only agent). Some queries are deliberately inefficient.
    python scripts/simulate_workload.py --dsn postgresql://postgres:...@localhost:5432/shopdb --seconds 60
"""
from __future__ import annotations

import argparse
import random
import time

import psycopg

QUERIES = [
    # customer order history (missing index on orders.customer_id)
    ("SELECT order_id, order_date, status, total_amount FROM shop.orders WHERE customer_id = %s "
     "ORDER BY order_date DESC LIMIT 20", lambda: (random.randint(1, 100000),), 30),
    # login lookup by email (missing index on customers.email)
    ("SELECT customer_id, first_name, loyalty_tier FROM shop.customers WHERE email = %s",
     lambda: (f"user{random.randint(1, 100000)}@example.com",), 30),
    # order detail page
    ("SELECT oi.product_id, p.name, oi.quantity, oi.unit_price FROM shop.order_items oi "
     "JOIN shop.products p ON p.product_id = oi.product_id WHERE oi.order_id = %s",
     lambda: (random.randint(1, 1000000),), 30),
    # product page reviews (missing index on reviews.product_id)
    ("SELECT rating, title, created_at FROM shop.reviews WHERE product_id = %s ORDER BY created_at DESC LIMIT 10",
     lambda: (random.randint(1, 10000),), 20),
    # payments for an order (missing index on payments.order_id)
    ("SELECT payment_id, method, amount, status FROM shop.payments WHERE order_id = %s",
     lambda: (random.randint(1, 1000000),), 15),
    # daily sales dashboard - non-sargable date predicate
    ("SELECT channel, count(*), sum(total_amount) FROM shop.orders WHERE order_date::date = %s::date GROUP BY channel",
     lambda: (f"2026-{random.randint(1, 11):02d}-{random.randint(1, 28):02d}",), 4),
    # open tickets for a customer
    ("SELECT ticket_id, subject, priority FROM shop.support_tickets WHERE customer_id = %s AND status IN ('open','in_progress')",
     lambda: (random.randint(1, 100000),), 10),
    # stock check
    ("SELECT w.name, i.quantity FROM shop.inventory i JOIN shop.warehouses w ON w.warehouse_id = i.warehouse_id "
     "WHERE i.product_id = %s", lambda: (random.randint(1, 10000),), 10),
    # monthly report, heavy
    ("SELECT c.country, date_trunc('month', o.order_date) m, sum(o.total_amount) FROM shop.orders o "
     "JOIN shop.customers c ON c.customer_id = o.customer_id WHERE o.order_date >= %s AND o.status = 'delivered' "
     "GROUP BY 1, 2", lambda: (f"2026-{random.randint(1, 10):02d}-01",), 1),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--seconds", type=int, default=45)
    a = ap.parse_args()
    random.seed(7)
    weights = [q[2] for q in QUERIES]
    n = 0
    t_end = time.time() + a.seconds
    with psycopg.connect(a.dsn, autocommit=True, application_name="shop-app-simulator") as conn:
        while time.time() < t_end:
            sql, params, _ = random.choices(QUERIES, weights=weights)[0]
            conn.execute(sql, params()).fetchall()
            n += 1
    print(f"executed {n} queries in {a.seconds}s")


if __name__ == "__main__":
    main()
