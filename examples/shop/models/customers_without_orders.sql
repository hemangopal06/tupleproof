SELECT c.id, c.name
FROM {{ ref('customers') }} c
WHERE NOT EXISTS (
  SELECT 1
  FROM {{ ref('orders') }} o
  WHERE o.customer_id = c.id
)
