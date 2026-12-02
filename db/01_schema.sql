-- =====================================================================
-- shopdb : sample e-commerce database for the AI DB Tuning Agent
-- Run as a superuser / DB owner, connected to the target database.
--
-- NOTE: Several useful indexes are deliberately MISSING (and a couple of
-- redundant ones are deliberately PRESENT) so the agent has realistic
-- performance problems to find and fix.
-- =====================================================================

-- Optional extensions: created when available (HypoPG has no ready-made Windows build; without it
-- the index advisor still works but its suggestions are heuristic instead of planner-verified).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_stat_statements') THEN
    CREATE EXTENSION IF NOT EXISTS pg_stat_statements;   -- workload analysis
  ELSE
    RAISE NOTICE 'pg_stat_statements not available - workload analysis will be disabled';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'hypopg') THEN
    CREATE EXTENSION IF NOT EXISTS hypopg;               -- hypothetical (what-if) indexes
  ELSE
    RAISE NOTICE 'hypopg not available - index advice will be heuristic (not planner-verified)';
  END IF;
END $$;

CREATE SCHEMA IF NOT EXISTS shop;
SET search_path = shop, public;

CREATE TABLE regions (
    region_id   smallint PRIMARY KEY,
    name        text NOT NULL UNIQUE
);
COMMENT ON TABLE regions IS 'Sales regions (APAC, EMEA, ...)';

CREATE TABLE customers (
    customer_id  bigint PRIMARY KEY,
    first_name   text NOT NULL,
    last_name    text NOT NULL,
    email        text NOT NULL,            -- no index on purpose
    phone        text,
    city         text NOT NULL,
    country      text NOT NULL,
    region_id    smallint NOT NULL REFERENCES regions(region_id),
    segment      text NOT NULL CHECK (segment IN ('consumer','corporate','small_business')),
    loyalty_tier text NOT NULL CHECK (loyalty_tier IN ('none','silver','gold','platinum')),
    created_at   timestamptz NOT NULL,
    is_active    boolean NOT NULL DEFAULT true
);
COMMENT ON TABLE customers IS 'Registered customers';
COMMENT ON COLUMN customers.segment IS 'consumer | corporate | small_business';
COMMENT ON COLUMN customers.loyalty_tier IS 'none | silver | gold | platinum';

CREATE TABLE categories (
    category_id  integer PRIMARY KEY,
    name         text NOT NULL,
    parent_id    integer REFERENCES categories(category_id)
);
COMMENT ON TABLE categories IS 'Product category tree (parent_id NULL = top level)';

CREATE TABLE products (
    product_id      integer PRIMARY KEY,
    sku             text NOT NULL UNIQUE,
    name            text NOT NULL,
    category_id     integer NOT NULL REFERENCES categories(category_id),
    brand           text NOT NULL,
    unit_price      numeric(10,2) NOT NULL,
    unit_cost       numeric(10,2) NOT NULL,
    is_discontinued boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL
);
COMMENT ON TABLE products IS 'Product catalogue';

CREATE TABLE warehouses (
    warehouse_id smallint PRIMARY KEY,
    name         text NOT NULL,
    city         text NOT NULL,
    country      text NOT NULL
);

CREATE TABLE inventory (
    warehouse_id smallint NOT NULL REFERENCES warehouses(warehouse_id),
    product_id   integer  NOT NULL REFERENCES products(product_id),
    quantity     integer  NOT NULL,
    updated_at   timestamptz NOT NULL,
    PRIMARY KEY (warehouse_id, product_id)
);
COMMENT ON TABLE inventory IS 'Stock on hand per warehouse and product';

CREATE TABLE orders (
    order_id         bigint PRIMARY KEY,
    customer_id      bigint NOT NULL REFERENCES customers(customer_id),  -- FK without index on purpose
    order_date       timestamptz NOT NULL,                               -- no index on purpose
    status           text NOT NULL CHECK (status IN ('pending','paid','shipped','delivered','cancelled','returned')),
    channel          text NOT NULL CHECK (channel IN ('web','mobile','store','partner')),
    shipping_country text NOT NULL,
    total_amount     numeric(12,2) NOT NULL,
    discount_amount  numeric(12,2) NOT NULL DEFAULT 0
);
COMMENT ON TABLE orders IS 'Customer orders (header). total_amount is after discount.';
COMMENT ON COLUMN orders.status IS 'pending | paid | shipped | delivered | cancelled | returned';
COMMENT ON COLUMN orders.channel IS 'web | mobile | store | partner';

CREATE TABLE order_items (
    order_item_id bigint PRIMARY KEY,
    order_id      bigint  NOT NULL REFERENCES orders(order_id),
    product_id    integer NOT NULL REFERENCES products(product_id),     -- FK without index on purpose
    quantity      integer NOT NULL CHECK (quantity > 0),
    unit_price    numeric(10,2) NOT NULL,
    discount_pct  numeric(5,2) NOT NULL DEFAULT 0
);
COMMENT ON TABLE order_items IS 'Order lines. Line revenue = quantity * unit_price * (1 - discount_pct/100)';

CREATE TABLE payments (
    payment_id  bigint PRIMARY KEY,
    order_id    bigint NOT NULL REFERENCES orders(order_id),            -- FK without index on purpose
    method      text NOT NULL CHECK (method IN ('card','upi','paypal','bank_transfer','cod','gift_card')),
    amount      numeric(12,2) NOT NULL,
    status      text NOT NULL CHECK (status IN ('authorized','captured','failed','refunded')),
    paid_at     timestamptz NOT NULL
);

CREATE TABLE reviews (
    review_id   bigint PRIMARY KEY,
    product_id  integer NOT NULL REFERENCES products(product_id),       -- FK without index on purpose
    customer_id bigint  NOT NULL REFERENCES customers(customer_id),
    rating      smallint NOT NULL CHECK (rating BETWEEN 1 AND 5),
    title       text,
    created_at  timestamptz NOT NULL
);

CREATE TABLE support_tickets (
    ticket_id   bigint PRIMARY KEY,
    customer_id bigint NOT NULL REFERENCES customers(customer_id),
    order_id    bigint REFERENCES orders(order_id),
    priority    text NOT NULL CHECK (priority IN ('low','medium','high','urgent')),
    status      text NOT NULL CHECK (status IN ('open','in_progress','resolved','closed')),
    subject     text NOT NULL,
    opened_at   timestamptz NOT NULL,
    closed_at   timestamptz
);

-- ---------------------------------------------------------------------
-- Indexes that DO exist (some intentionally redundant / low value)
-- ---------------------------------------------------------------------
CREATE INDEX idx_order_items_order_id   ON order_items (order_id);
CREATE INDEX idx_orders_status          ON orders (status);              -- low selectivity
CREATE INDEX idx_orders_status_dup      ON orders (status);              -- exact duplicate (on purpose)
CREATE INDEX idx_products_brand         ON products (brand);             -- redundant: prefix of next one
CREATE INDEX idx_products_brand_name    ON products (brand, name);
CREATE INDEX idx_tickets_customer       ON support_tickets (customer_id);
