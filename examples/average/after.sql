WITH averages AS (
  SELECT product, AVG(stars) AS average
  FROM reviews
  GROUP BY product
)
SELECT product, CAST(average AS SIGNED) AS stars
FROM averages
