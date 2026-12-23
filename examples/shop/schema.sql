-- A small shop, for trying out the pull-request review. Change a query in models/ and run
--   tupleproof review --base main --schema examples/shop/schema.sql examples/shop/models

CREATE TABLE customers (
  id     INT PRIMARY KEY,
  name   TEXT NOT NULL,
  region TEXT
);

CREATE TABLE orders (
  id          INT PRIMARY KEY,
  customer_id INT REFERENCES customers (id),  -- NULL for guest checkouts
  amount      DECIMAL(10, 2) NOT NULL,
  status      TEXT,
  created_at  TIMESTAMP NOT NULL
);

CREATE TABLE refunds (
  id       INT PRIMARY KEY,
  order_id INT NOT NULL REFERENCES orders (id),
  amount   DECIMAL(10, 2) NOT NULL
);
