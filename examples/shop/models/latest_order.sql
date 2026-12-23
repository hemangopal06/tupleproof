SELECT customer_id, id AS order_id, amount
FROM (
  SELECT
    o.*,
    ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY created_at DESC, id DESC) AS place
  FROM {{ ref('orders') }} o
  WHERE customer_id IS NOT NULL
) ranked
WHERE place = 1
