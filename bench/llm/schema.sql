CREATE TABLE customers (
  id         INT PRIMARY KEY,
  email      TEXT,
  region     TEXT,
  signed_up  DATE NOT NULL,
  referred_by INT REFERENCES customers (id)
);

CREATE TABLE products (
  id       INT PRIMARY KEY,
  name     TEXT NOT NULL,
  category TEXT,
  price    INT NOT NULL
);

CREATE TABLE orders (
  id          INT PRIMARY KEY,
  customer_id INT REFERENCES customers (id),
  status      TEXT,
  created_at  TIMESTAMP NOT NULL,
  shipped_at  TIMESTAMP,
  discount    INT
);

CREATE TABLE order_items (
  id         INT PRIMARY KEY,
  order_id   INT NOT NULL REFERENCES orders (id),
  product_id INT REFERENCES products (id),
  quantity   INT NOT NULL
);

CREATE TABLE payments (
  id       INT PRIMARY KEY,
  order_id INT REFERENCES orders (id),
  amount   INT NOT NULL,
  paid_at  TIMESTAMP
);
