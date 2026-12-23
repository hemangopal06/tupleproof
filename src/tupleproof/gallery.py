"""Rewrites people really make, about half of them wrong. They feed the web gallery and the tests."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from inspect import cleandoc as sql
from typing import Any

_CUSTOMERS = """CREATE TABLE customers (
  id     INT PRIMARY KEY,
  name   TEXT NOT NULL,
  region TEXT
);
"""
_ORDERS = """CREATE TABLE orders (
  id          INT PRIMARY KEY,
  customer_id INT REFERENCES customers (id),
  amount      DECIMAL(10, 2),
  status      TEXT,
  created_at  TIMESTAMP
);
"""
_ITEMS = """CREATE TABLE items (
  id       INT PRIMARY KEY,
  order_id INT NOT NULL REFERENCES orders (id),
  qty      INT NOT NULL,
  is_gift  BOOLEAN NOT NULL
);
"""
_STAFF = """CREATE TABLE staff (
  id     INT PRIMARY KEY,
  name   TEXT NOT NULL,
  salary INT
);
"""
_REVIEWS = """CREATE TABLE reviews (
  id      INT PRIMARY KEY,
  product INT NOT NULL,
  stars   INT NOT NULL
);
"""
_VISITS = """CREATE TABLE visits (
  id  INT PRIMARY KEY,
  day DATE
);
"""
_SALES = """CREATE TABLE sales (
  day   DATE PRIMARY KEY,
  total INT NOT NULL
);
"""
_LOGINS = """CREATE TABLE logins (
  player INT,
  day    DATE,
  PRIMARY KEY (player, day)
);
"""


@dataclass(frozen=True)
class Example:
    id: str
    title: str
    #: What the author of the rewrite thought they were doing.
    claim: str
    schema: str
    a: str
    b: str
    same: bool
    trap: str | None = None
    dialect: str = "postgres"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


EXAMPLES: tuple[Example, ...] = (
    Example(
        id="no-orders",
        title="Customers who never ordered",
        claim="NOT EXISTS is just a faster NOT IN.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM customers
            WHERE id NOT IN (
              SELECT customer_id FROM orders
            )
        """),
        b=sql("""
            SELECT c.id
            FROM customers c
            WHERE NOT EXISTS (
              SELECT 1 FROM orders o
              WHERE o.customer_id = c.id
            )
        """),
        same=False,
        trap="not-in-null",
    ),
    Example(
        id="count-paid",
        title="How many orders are paid?",
        claim="Counting matches and adding up ones and zeros are the same thing.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT COUNT(*) FILTER (
              WHERE status = 'paid'
            ) AS paid
            FROM orders
        """),
        b=sql("""
            SELECT SUM(
              CASE WHEN status = 'paid' THEN 1 ELSE 0 END
            ) AS paid
            FROM orders
        """),
        same=False,
        trap="sum-of-nothing",
    ),
    Example(
        id="count-paid-by-customer",
        title="Paid orders per customer",
        claim="The same swap as before, but with a GROUP BY.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT customer_id,
              COUNT(*) FILTER (WHERE status = 'paid') AS paid
            FROM orders
            GROUP BY customer_id
        """),
        b=sql("""
            SELECT customer_id,
              SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) AS paid
            FROM orders
            GROUP BY customer_id
        """),
        same=True,
    ),
    Example(
        id="gift-revenue",
        title="Revenue from orders with a gift",
        claim="A join reads better than EXISTS.",
        schema=_CUSTOMERS + _ORDERS + _ITEMS,
        a=sql("""
            SELECT SUM(o.amount) AS revenue
            FROM orders o
            WHERE EXISTS (
              SELECT 1 FROM items i
              WHERE i.order_id = o.id AND i.is_gift
            )
        """),
        b=sql("""
            SELECT SUM(o.amount) AS revenue
            FROM orders o
            JOIN items i ON i.order_id = o.id
            WHERE i.is_gift
        """),
        same=False,
        trap="join-fan-out",
    ),
    Example(
        id="january",
        title="Orders placed in January",
        claim="BETWEEN covers the whole month.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM orders
            WHERE created_at >= '2024-01-01'
              AND created_at <  '2024-02-01'
        """),
        b=sql("""
            SELECT id
            FROM orders
            WHERE created_at
              BETWEEN '2024-01-01' AND '2024-01-31'
        """),
        same=False,
        trap="date-range-end",
    ),
    Example(
        id="de-morgan",
        title="Everything except big paid orders",
        claim="Push the NOT inwards. NULLs will surely break this one.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM orders
            WHERE NOT (status = 'paid' AND amount > 100)
        """),
        b=sql("""
            SELECT id
            FROM orders
            WHERE status <> 'paid'
               OR amount <= 100
        """),
        same=True,
    ),
    Example(
        id="paid-only",
        title="Paid orders for every customer",
        claim="It does not matter where the filter goes.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT c.id, o.amount
            FROM customers c
            LEFT JOIN orders o
              ON o.customer_id = c.id
              AND o.status = 'paid'
        """),
        b=sql("""
            SELECT c.id, o.amount
            FROM customers c
            LEFT JOIN orders o
              ON o.customer_id = c.id
            WHERE o.status = 'paid'
        """),
        same=False,
        trap="left-join-where",
    ),
    Example(
        id="latest-order",
        title="Date of each customer's latest order",
        claim="ROW_NUMBER is the modern way to write MAX.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT customer_id, MAX(created_at) AS latest
            FROM orders
            GROUP BY customer_id
        """),
        b=sql("""
            SELECT customer_id, created_at AS latest
            FROM (
              SELECT customer_id, created_at,
                ROW_NUMBER() OVER (
                  PARTITION BY customer_id
                  ORDER BY created_at DESC
                ) AS n
              FROM orders
            ) ranked
            WHERE n = 1
        """),
        same=False,
        trap="nulls-first-desc",
    ),
    Example(
        id="latest-order-fixed",
        title="The latest order, second attempt",
        claim="NULLS LAST fixes the previous rewrite.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT customer_id, MAX(created_at) AS latest
            FROM orders
            GROUP BY customer_id
        """),
        b=sql("""
            SELECT customer_id, created_at AS latest
            FROM (
              SELECT customer_id, created_at,
                ROW_NUMBER() OVER (
                  PARTITION BY customer_id
                  ORDER BY created_at DESC NULLS LAST
                ) AS n
              FROM orders
            ) ranked
            WHERE n = 1
        """),
        same=True,
    ),
    Example(
        id="customer-totals",
        title="Total spent by every customer",
        claim="One join beats running a subquery per customer.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT c.id, COALESCE((
              SELECT SUM(o.amount) FROM orders o
              WHERE o.customer_id = c.id
            ), 0) AS total
            FROM customers c
        """),
        b=sql("""
            SELECT c.id, COALESCE(SUM(o.amount), 0) AS total
            FROM customers c
            LEFT JOIN orders o ON o.customer_id = c.id
            GROUP BY c.id
        """),
        same=True,
    ),
    Example(
        id="average-quantity",
        title="Average quantity per line",
        claim="An average is a sum divided by a count.",
        schema=_CUSTOMERS + _ORDERS + _ITEMS,
        a=sql("""
            SELECT AVG(qty) AS average
            FROM items
        """),
        b=sql("""
            SELECT SUM(qty) / COUNT(*) AS average
            FROM items
        """),
        same=False,
        trap="integer-division",
    ),
    Example(
        id="newest-order",
        title="The newest order",
        claim="Nobody needs the id in that ORDER BY.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM orders
            ORDER BY created_at DESC NULLS LAST, id
            LIMIT 1
        """),
        b=sql("""
            SELECT id
            FROM orders
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
        """),
        same=False,
        trap="lost-tie-breaker",
    ),
    Example(
        id="newest-order-stable",
        title="The newest order, made stable",
        claim="Adding the id to ORDER BY cannot hurt.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM orders
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
        """),
        b=sql("""
            SELECT id
            FROM orders
            ORDER BY created_at DESC NULLS LAST, id
            LIMIT 1
        """),
        same=True,
    ),
    Example(
        id="top-order",
        title="Each customer's largest order",
        claim="Swap a window function for LATERAL to use an index.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT customer_id, id
            FROM (
              SELECT customer_id, id,
                ROW_NUMBER() OVER (
                  PARTITION BY customer_id
                  ORDER BY amount DESC NULLS LAST, id
                ) AS n
              FROM orders
              WHERE customer_id IS NOT NULL
            ) ranked
            WHERE n = 1
        """),
        b=sql("""
            SELECT c.id, t.id
            FROM customers c
            CROSS JOIN LATERAL (
              SELECT o.id FROM orders o
              WHERE o.customer_id = c.id
              ORDER BY o.amount DESC NULLS LAST, o.id
              LIMIT 1
            ) t
        """),
        same=True,
    ),
    Example(
        id="next-day",
        title="Players who came back the next day",
        claim="A date plus 1 is tomorrow.",
        schema=_LOGINS,
        a=sql("""
            SELECT DISTINCT x.player
            FROM logins x
            JOIN logins y ON y.player = x.player
              AND y.day = x.day + INTERVAL 1 DAY
        """),
        b=sql("""
            SELECT DISTINCT x.player
            FROM logins x
            JOIN logins y ON y.player = x.player
              AND y.day = x.day + 1
        """),
        same=False,
        trap="date-plus-number",
        dialect="mysql",
    ),
    Example(
        id="average-stars",
        title="Average stars, as a whole number",
        claim="Work out the average first, then round it. Same numbers.",
        schema=_REVIEWS,
        a=sql("""
            SELECT product, CAST(AVG(stars) AS SIGNED) AS stars
            FROM reviews
            GROUP BY product
        """),
        b=sql("""
            WITH averages AS (
              SELECT product, AVG(stars) AS average
              FROM reviews
              GROUP BY product
            )
            SELECT product, CAST(average AS SIGNED) AS stars
            FROM averages
        """),
        same=False,
        trap="average-cast",
        dialect="mysql",
    ),
    Example(
        id="average-stars-postgres",
        title="Average stars, in PostgreSQL",
        claim="The same change in another database.",
        schema=_REVIEWS,
        a=sql("""
            SELECT product, CAST(AVG(stars) AS INT) AS stars
            FROM reviews
            GROUP BY product
        """),
        b=sql("""
            WITH averages AS (
              SELECT product, AVG(stars) AS average
              FROM reviews
              GROUP BY product
            )
            SELECT product, CAST(average AS INT) AS stars
            FROM averages
        """),
        same=True,
    ),
    Example(
        id="short-names",
        title="Names that are too short",
        claim="Both functions count the letters of a name.",
        schema=_STAFF,
        a=sql("""
            SELECT id, name
            FROM staff
            WHERE LENGTH(name) < 3
        """),
        b=sql("""
            SELECT id, name
            FROM staff
            WHERE CHAR_LENGTH(name) < 3
        """),
        same=False,
        trap="length-in-bytes",
        dialect="mysql",
    ),
    Example(
        id="moving-average",
        title="A 30-day moving average",
        claim="Thirty days, so 30 PRECEDING.",
        schema=_SALES,
        a=sql("""
            SELECT day, AVG(total) OVER (
              ORDER BY day
              ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
            ) AS average
            FROM sales
        """),
        b=sql("""
            SELECT day, AVG(total) OVER (
              ORDER BY day
              ROWS BETWEEN 30 PRECEDING AND CURRENT ROW
            ) AS average
            FROM sales
        """),
        same=False,
        trap="one-constant",
    ),
    Example(
        id="latest-hundred",
        title="Paid orders among the latest 100",
        claim="Filter first, so there is less to sort.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id, amount
            FROM (
              SELECT id, amount, status
              FROM orders
              ORDER BY id DESC
              LIMIT 100
            ) latest
            WHERE status = 'paid'
        """),
        b=sql("""
            SELECT id, amount
            FROM orders
            WHERE status = 'paid'
            ORDER BY id DESC
            LIMIT 100
        """),
        same=False,
        trap="filter-and-limit",
    ),
    Example(
        id="has-ordered",
        title="Customers with at least one order",
        claim="Shorter names, same query.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT c.name
            FROM customers c
            WHERE EXISTS (
              SELECT 1 FROM orders o
              WHERE o.customer_id = c.id
            )
        """),
        b=sql("""
            SELECT name
            FROM customers
            WHERE EXISTS (
              SELECT 1 FROM orders
              WHERE customer_id = id
            )
        """),
        same=False,
        trap="captured-column",
    ),
    Example(
        id="second-salary",
        title="The second-highest salary",
        claim="The classic interview question, answered two ways.",
        schema=_STAFF,
        a=sql("""
            SELECT MAX(salary) AS salary
            FROM staff
            WHERE salary < (
              SELECT MAX(salary) FROM staff
            )
        """),
        b=sql("""
            SELECT salary
            FROM (
              SELECT salary, DENSE_RANK() OVER (
                ORDER BY salary DESC NULLS LAST
              ) AS place
              FROM staff
            ) ranked
            WHERE place = 2
        """),
        same=False,
        trap="aggregate-of-nothing",
    ),
    Example(
        id="not-paid",
        title="Orders that are not paid",
        claim="Two ways to include the ones with no status.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id
            FROM orders
            WHERE COALESCE(status, '') <> 'paid'
        """),
        b=sql("""
            SELECT id
            FROM orders
            WHERE status IS DISTINCT FROM 'paid'
        """),
        same=True,
    ),
    Example(
        id="january-dates",
        title="January again, on a date column",
        claim="Taking the date apart gives the same rows as a range.",
        schema=_VISITS,
        a=sql("""
            SELECT id
            FROM visits
            WHERE day BETWEEN '2024-01-01' AND '2024-01-31'
        """),
        b=sql("""
            SELECT id
            FROM visits
            WHERE EXTRACT(YEAR FROM day) = 2024
              AND EXTRACT(MONTH FROM day) = 1
        """),
        same=True,
    ),
    Example(
        id="three-way-split",
        title="Large, small and unknown amounts",
        claim="Three filters that cover everything add up to no filter.",
        schema=_CUSTOMERS + _ORDERS,
        a=sql("""
            SELECT id FROM orders WHERE amount > 100
            UNION ALL
            SELECT id FROM orders WHERE amount <= 100
            UNION ALL
            SELECT id FROM orders WHERE amount IS NULL
        """),
        b=sql("""
            SELECT id
            FROM orders
        """),
        same=True,
    ),
)
