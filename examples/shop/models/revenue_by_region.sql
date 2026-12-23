SELECT c.region, COUNT(*) AS orders, SUM(o.amount) AS revenue
FROM {{ ref('orders') }} o
JOIN {{ ref('customers') }} c ON c.id = o.customer_id
WHERE o.status = 'paid'
GROUP BY c.region
