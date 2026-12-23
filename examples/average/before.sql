SELECT product, CAST(AVG(stars) AS SIGNED) AS stars
FROM reviews
GROUP BY product
