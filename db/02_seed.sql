-- =====================================================================
-- Synthetic data for shopdb.  Usage:
--   psql -v scale=1 -f 02_seed.sql        (scale=1 -> ~1M orders, ~3M order lines)
-- Deterministic (setseed) so results are reproducible.
-- =====================================================================
\if :{?scale}
\else
  \set scale 1
\endif

SET search_path = shop, public;
SET session_replication_role = replica;      -- skip FK triggers during bulk load (superuser)
SELECT setseed(0.42);

INSERT INTO regions VALUES
 (1,'North America'),(2,'LATAM'),(3,'EMEA'),(4,'APAC'),(5,'Middle East'),(6,'Africa');

-- country -> region lookup used by the generators
CREATE TEMP TABLE geo(idx int, country text, region_id smallint, cities text[]);
INSERT INTO geo VALUES
 (0,'United States',1,'{New York,Chicago,Austin,Seattle,Denver}'),
 (1,'Canada',1,'{Toronto,Vancouver,Montreal}'),
 (2,'Brazil',2,'{Sao Paulo,Rio de Janeiro,Curitiba}'),
 (3,'Mexico',2,'{Mexico City,Guadalajara,Monterrey}'),
 (4,'United Kingdom',3,'{London,Manchester,Leeds}'),
 (5,'Germany',3,'{Berlin,Munich,Hamburg}'),
 (6,'France',3,'{Paris,Lyon,Marseille}'),
 (7,'India',4,'{Mumbai,Bengaluru,Delhi,Pune,Hyderabad,Chennai}'),
 (8,'Japan',4,'{Tokyo,Osaka,Nagoya}'),
 (9,'Australia',4,'{Sydney,Melbourne,Brisbane}'),
 (10,'Singapore',4,'{Singapore}'),
 (11,'United Arab Emirates',5,'{Dubai,Abu Dhabi}'),
 (12,'Saudi Arabia',5,'{Riyadh,Jeddah}'),
 (13,'South Africa',6,'{Johannesburg,Cape Town}'),
 (14,'Nigeria',6,'{Lagos,Abuja}');

-- ---------------------------------------------------------------- customers
INSERT INTO customers
SELECT g,
       (ARRAY['Aarav','Priya','John','Maria','Wei','Fatima','Lucas','Emma','Kenji','Olivia','Rahul','Sofia','Ahmed','Chloe','Diego','Ananya','Liam','Yuki','Noah','Zara'])[1+floor(random()*20)],
       (ARRAY['Sharma','Smith','Garcia','Chen','Khan','Muller','Silva','Tanaka','Patel','Brown','Martin','Rossi','Iyer','Wilson','Lopez','Kim','Ali','Nguyen','Dubois','Okafor'])[1+floor(random()*20)],
       'user' || g || '@example.com',
       '+' || (10000000000 + floor(random()*8999999999))::bigint,
       geo.cities[1+floor(random()*array_length(geo.cities,1))],
       geo.country, geo.region_id,
       (ARRAY['consumer','consumer','consumer','corporate','small_business'])[1+floor(random()*5)],
       (ARRAY['none','none','none','none','silver','silver','gold','platinum'])[1+floor(random()*8)],
       timestamptz '2019-01-01' + random() * (timestamptz '2026-11-01' - timestamptz '2019-01-01'),
       random() > 0.07
FROM generate_series(1, 100000 * :scale) g
JOIN geo ON geo.idx = (g * 7919) % 15;

-- ---------------------------------------------------------------- catalogue
INSERT INTO categories VALUES
 (1,'Electronics',NULL),(2,'Home & Kitchen',NULL),(3,'Fashion',NULL),(4,'Sports',NULL),(5,'Books',NULL),
 (6,'Beauty',NULL),(7,'Toys',NULL),(8,'Grocery',NULL),(9,'Automotive',NULL),(10,'Office',NULL);
INSERT INTO categories
SELECT 10 + g, (SELECT name FROM categories c WHERE c.category_id = 1 + (g-1) % 10) || ' / Sub ' || (1 + (g-1) / 10), 1 + (g-1) % 10
FROM generate_series(1, 40) g;

INSERT INTO products
SELECT g,
       'SKU-' || lpad(g::text, 6, '0'),
       (ARRAY['Ultra','Pro','Lite','Max','Eco','Smart','Classic','Prime','Nano','Flex'])[1+floor(random()*10)] || ' ' ||
       (ARRAY['Phone','Blender','Jacket','Racket','Novel','Serum','Robot','Coffee','Wiper','Chair','Laptop','Kettle','Shoes','Mat','Atlas'])[1+floor(random()*15)] || ' ' || g,
       11 + floor(random()*40)::int,
       'Brand' || lpad((1 + floor(random()*60))::text, 2, '0'),
       p.price, round((p.price * (0.45 + random()*0.35))::numeric, 2),
       random() < 0.08,
       timestamptz '2018-06-01' + random() * (timestamptz '2026-10-01' - timestamptz '2018-06-01')
FROM generate_series(1, 10000) g
CROSS JOIN LATERAL (SELECT round((5 + power(random(), 3) * 1995)::numeric, 2) + 0 * g AS price) p;

INSERT INTO warehouses VALUES
 (1,'WH-Newark','Newark','United States'),(2,'WH-Reno','Reno','United States'),(3,'WH-Rotterdam','Rotterdam','Netherlands'),
 (4,'WH-Bhiwandi','Bhiwandi','India'),(5,'WH-Singapore','Singapore','Singapore'),(6,'WH-Dubai','Dubai','United Arab Emirates'),
 (7,'WH-Sao Paulo','Sao Paulo','Brazil'),(8,'WH-Sydney','Sydney','Australia');

INSERT INTO inventory
SELECT w, p, floor(random()*500)::int, timestamptz '2026-11-01' + random() * interval '29 days'
FROM generate_series(1,8) w, generate_series(1,10000) p
WHERE random() < 0.85;

-- ---------------------------------------------------------------- orders
-- customer_id is skewed (power-law) so some customers order a lot.
INSERT INTO orders (order_id, customer_id, order_date, status, channel, shipping_country, total_amount, discount_amount)
SELECT g,
       1 + floor(power(random(), 2.2) * (100000 * :scale))::bigint,
       -- growth over time: more recent dates are more likely
       timestamptz '2021-01-01' + sqrt(random()) * (timestamptz '2026-11-30' - timestamptz '2021-01-01'),
       (ARRAY['delivered','delivered','delivered','delivered','delivered','delivered','delivered','delivered','delivered','delivered','delivered','delivered',
              'shipped','shipped','paid','paid','pending','cancelled','cancelled','returned'])[1+floor(random()*20)],
       (ARRAY['web','web','web','mobile','mobile','mobile','store','partner'])[1+floor(random()*8)],
       'TBD', 0, 0
FROM generate_series(1, 1000000 * :scale) g;

UPDATE orders o SET shipping_country = c.country FROM customers c WHERE c.customer_id = o.customer_id;

-- ---------------------------------------------------------------- order lines (1..6 per order)
INSERT INTO order_items (order_item_id, order_id, product_id, quantity, unit_price, discount_pct)
SELECT row_number() OVER (), o.order_id, pr.product_id,
       1 + floor(power(random(), 3) * 5)::int,
       pr.unit_price,
       (ARRAY[0,0,0,0,0,5,10,15,20])[1+floor(random()*9)]
FROM orders o
CROSS JOIN LATERAL generate_series(1, 1 + floor(power(random(), 2) * 6)::int + 0 * o.order_id) li(n)
CROSS JOIN LATERAL (SELECT 1 + floor(power(random(), 1.6) * 10000)::int + 0 * li.n AS pid) pick
JOIN products pr ON pr.product_id = pick.pid;

UPDATE orders o
SET total_amount    = s.net,
    discount_amount = s.gross - s.net
FROM (SELECT order_id,
             round(sum(quantity * unit_price), 2)                            AS gross,
             round(sum(quantity * unit_price * (1 - discount_pct/100.0)), 2) AS net
      FROM order_items GROUP BY order_id) s
WHERE s.order_id = o.order_id;

-- ---------------------------------------------------------------- payments
INSERT INTO payments
SELECT row_number() OVER (), o.order_id,
       (ARRAY['card','card','card','upi','upi','paypal','bank_transfer','cod','gift_card'])[1+floor(random()*9)],
       o.total_amount,
       CASE o.status WHEN 'cancelled' THEN 'refunded' WHEN 'returned' THEN 'refunded'
                     ELSE (ARRAY['captured','captured','captured','captured','captured','captured','captured','captured','captured','failed'])[1+floor(random()*10)] END,
       o.order_date + random() * interval '2 hours'
FROM orders o
WHERE o.status <> 'pending';

-- ---------------------------------------------------------------- reviews
INSERT INTO reviews
SELECT g,
       1 + floor(power(random(), 1.6) * 10000)::int,
       1 + floor(random() * (100000 * :scale))::bigint,
       (ARRAY[1,2,3,3,4,4,4,5,5,5,5])[1+floor(random()*11)],
       (ARRAY['Great value','Not as described','Works fine','Excellent!','Broke after a week','Would buy again','Average','Fast delivery'])[1+floor(random()*8)],
       timestamptz '2021-02-01' + random() * (timestamptz '2026-11-30' - timestamptz '2021-02-01')
FROM generate_series(1, 300000 * :scale) g;

-- ---------------------------------------------------------------- support tickets
INSERT INTO support_tickets
SELECT g,
       1 + floor(random() * (100000 * :scale))::bigint,
       CASE WHEN random() < 0.7 THEN 1 + floor(random() * (1000000 * :scale))::bigint END,
       (ARRAY['low','low','medium','medium','medium','high','urgent'])[1+floor(random()*7)],
       s.status,
       (ARRAY['Late delivery','Refund request','Damaged item','Wrong item','Payment issue','Account access','Warranty claim'])[1+floor(random()*7)],
       s.opened,
       CASE WHEN s.status IN ('resolved','closed') THEN s.opened + random() * interval '10 days' END
FROM generate_series(1, 50000 * :scale) g
CROSS JOIN LATERAL (SELECT (ARRAY['open','in_progress','resolved','closed','closed','closed'])[1+floor(random()*6)] || '' || left(g::text,0) AS status,
                           timestamptz '2021-03-01' + random() * (timestamptz '2026-11-29' - timestamptz '2021-03-01') AS opened) s;

SET session_replication_role = origin;
VACUUM ANALYZE;
