WITH refunded AS (
  SELECT order_id, SUM(amount) AS amount
  FROM {{ ref('refunds') }}
  GROUP BY order_id
)
SELECT o.customer_id, SUM(o.amount - COALESCE(r.amount, 0)) AS net
FROM {{ ref('orders') }} o
LEFT JOIN refunded r ON r.order_id = o.id
GROUP BY o.customer_id
