-- One query per line. Each heading names the dialects that the lines below it are tried in, on their real engines.
-- See test_features.py for the two tables.

-- postgres mysql sqlite duckdb
SELECT g, COUNT(DISTINCT x) c, SUM(DISTINCT x) s, AVG(DISTINCT x) a FROM t GROUP BY g;
SELECT g, SUM(x) s, SUM(SUM(x)) OVER (ORDER BY g) r, RANK() OVER (ORDER BY SUM(x)) k FROM t GROUP BY g;
SELECT g, COUNT(*) c, SUM(COUNT(*)) OVER () tot, MAX(COUNT(*)) OVER (PARTITION BY g) m FROM t GROUP BY g HAVING COUNT(*) > 1;
SELECT id, SUM(x) OVER (PARTITION BY g ORDER BY x) s FROM t;
SELECT id, SUM(x) OVER (ORDER BY g ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) s FROM t;
SELECT id, SUM(x) OVER (ORDER BY g RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) s FROM t;
SELECT id, COUNT(*) OVER (ORDER BY g ROWS BETWEEN 1 FOLLOWING AND 2 FOLLOWING) s FROM t;
SELECT id, SUM(x) OVER (ORDER BY id ROWS BETWEEN 2 PRECEDING AND 1 PRECEDING) s FROM t;
SELECT id, FIRST_VALUE(x) OVER (PARTITION BY g ORDER BY x, id) a, LAST_VALUE(x) OVER (PARTITION BY g ORDER BY x, id) b FROM t;
SELECT id, LAST_VALUE(id) OVER (ORDER BY g RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) b FROM t;
SELECT id, NTH_VALUE(x, 2) OVER (ORDER BY id) a, NTILE(2) OVER (ORDER BY id) b, PERCENT_RANK() OVER (ORDER BY g) c, CUME_DIST() OVER (ORDER BY g) e FROM t;
SELECT id, LAG(x, 2, 7) OVER (ORDER BY id) a, LEAD(x, 1, id) OVER (PARTITION BY g ORDER BY id) b, LAG(x, 0) OVER (ORDER BY id) c FROM t;
SELECT id, DENSE_RANK() OVER (ORDER BY g DESC) a, RANK() OVER (PARTITION BY f ORDER BY x) b, ROW_NUMBER() OVER (ORDER BY id DESC) c FROM t;
SELECT t.id, u.id FROM t JOIN u USING (g);
SELECT g, t.id, u.id FROM t LEFT JOIN u USING (g);
SELECT t.id FROM t NATURAL JOIN u;
SELECT id FROM t NATURAL LEFT JOIN (SELECT id, x FROM u) q;
SELECT x FROM t EXCEPT SELECT x FROM u;
SELECT x FROM t INTERSECT SELECT z FROM u;
SELECT x FROM t UNION SELECT d FROM t;
SELECT x FROM t UNION ALL SELECT y FROM t;
SELECT x, g FROM t UNION SELECT x, g FROM u;
SELECT x FROM t UNION ALL SELECT x FROM u EXCEPT SELECT z FROM u;
SELECT x FROM t EXCEPT SELECT x FROM u UNION ALL SELECT z FROM u;
WITH a AS (SELECT x FROM t), b AS (WITH a AS (SELECT z AS x FROM u) SELECT x FROM a) SELECT a.x, b.x FROM a CROSS JOIN b;
WITH u AS (SELECT x FROM t) SELECT (SELECT COUNT(*) FROM u) a, (SELECT COUNT(*) FROM (WITH u AS (SELECT g FROM t WHERE g = 1) SELECT * FROM u) q) b;
SELECT id FROM t WHERE x = (SELECT MAX(x) FROM u WHERE u.g = t.g);
SELECT id FROM t WHERE x NOT IN (SELECT x FROM u WHERE u.g = t.g);
SELECT id FROM t WHERE (g, x) IN (SELECT g, x FROM u);
SELECT id FROM t WHERE (g, x) NOT IN (SELECT g, x FROM u);
SELECT id FROM t WHERE (g, x) NOT IN ((1, 2), (2, 1));
SELECT id FROM t WHERE (g, x) <> (1, 2);
SELECT id, (SELECT u.x FROM u WHERE u.g = t.g ORDER BY u.x, u.id LIMIT 1) v FROM t;
SELECT id, (SELECT u.x FROM u WHERE u.g = t.g ORDER BY u.id LIMIT 1 OFFSET 1) v FROM t;
SELECT q.id FROM (SELECT id FROM t ORDER BY x DESC, id LIMIT 2) q;
SELECT q.id FROM (SELECT id, x FROM t ORDER BY id LIMIT 3) q ORDER BY q.x, q.id LIMIT 1;
SELECT g, id FROM (SELECT g, id, ROW_NUMBER() OVER (PARTITION BY g ORDER BY x DESC, id) rn FROM t) q WHERE rn = 1;
SELECT COALESCE(SUM(x), 0) a, SUM(COALESCE(x, 0)) b, COUNT(*) c FROM t WHERE x > 5;
SELECT CASE WHEN x > 1 THEN 'a' WHEN x IS NULL THEN 'b' END c, COUNT(*) n FROM t GROUP BY CASE WHEN x > 1 THEN 'a' WHEN x IS NULL THEN 'b' END;
SELECT x + g AS s, COUNT(*) FROM t GROUP BY x + g;
SELECT x / 2 a, x % 2 b, -x / 2 c, y / 2 e FROM t;
SELECT SUM(x) / 2 a, SUM(y) / 2 b, SUM(x) / COUNT(*) c FROM t;
SELECT AVG(x) a, AVG(d) b, SUM(d) / 3 c, AVG(x) * 2 e FROM t;
SELECT ROUND(d, 1) a, ROUND(d) b, FLOOR(d) c, CEIL(d) e, ABS(d) f FROM t;
SELECT ROUND(-d, 0) a, ROUND(d / 2, 1) b, ROUND(x / 2.0, 0) c FROM t;
SELECT t.id, u.id FROM t LEFT JOIN u ON t.g = u.g WHERE u.x IS NULL;
SELECT t.id FROM t LEFT JOIN u ON t.g = u.g AND u.x = 1 GROUP BY t.id HAVING COUNT(u.id) = 0;
SELECT DISTINCT g, f FROM t ORDER BY g, f LIMIT 2;
SELECT DISTINCT x > 1 b FROM t;
SELECT id FROM t ORDER BY x DESC, id LIMIT 2 OFFSET 1;
SELECT id FROM t WHERE NOT (x > 1 AND g IS NOT NULL);
SELECT id FROM t WHERE (x > 1) IS NOT TRUE;
SELECT id FROM t WHERE (x > 1) IS FALSE OR f;
SELECT id FROM t WHERE x BETWEEN g AND 2;
SELECT id FROM t WHERE CASE x WHEN 1 THEN f WHEN 2 THEN NOT f ELSE NULL END;
SELECT id FROM t WHERE EXISTS (SELECT COUNT(*) FROM u WHERE u.g = t.g);
SELECT id, (SELECT COUNT(*) FROM u WHERE u.g = t.g AND u.x > (SELECT AVG(x) FROM t t2 WHERE t2.g = u.g)) v FROM t;
SELECT g, SUM(CASE WHEN f THEN 1 ELSE 0 END) * 1.0 / COUNT(*) r FROM t GROUP BY g;
SELECT q.v, COUNT(*) FROM (SELECT x v FROM t UNION ALL SELECT x FROM u) q GROUP BY q.v;
SELECT id, x FROM t WHERE x IN (SELECT q.v FROM (SELECT x v FROM u ORDER BY id LIMIT 1) q);
SELECT MIN(x) + MAX(x) a, COUNT(x) - COUNT(DISTINCT x) b FROM t HAVING COUNT(*) > 0;
SELECT g, MAX(x) m FROM t GROUP BY g ORDER BY m DESC, g LIMIT 1;
SELECT t.g, SUM(u.x) FROM t, u WHERE t.g = u.g GROUP BY t.g;
SELECT t.id FROM t WHERE t.x > (SELECT AVG(q.x) FROM (SELECT x FROM t UNION SELECT x FROM u) q);
SELECT id FROM t WHERE f = (x > 1);
SELECT f, x > 1 b, f AND x > 1 a, f OR x > 1 o FROM t;
SELECT -x AS x, id FROM t ORDER BY x, id LIMIT 2;
SELECT -x AS x, id FROM t WHERE x IS NOT NULL ORDER BY x + 0, id LIMIT 2;
SELECT COALESCE(x, 0) AS x, id FROM t ORDER BY x IS NULL, id LIMIT 1;
SELECT g AS k, SUM(x) AS x FROM t GROUP BY g ORDER BY SUM(x) DESC, g LIMIT 1;
SELECT id, SUM(x) OVER (w ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) s FROM t WINDOW w AS (ORDER BY id);
SELECT id, SUM(x) OVER w s, COUNT(*) OVER (w ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING) c FROM t WINDOW w AS (PARTITION BY g ORDER BY id);
SELECT q.v / 2 h FROM (SELECT x AS v FROM t UNION ALL SELECT y FROM t) q;
SELECT SUM(q.v) / 2 h, AVG(q.v) a FROM (SELECT 1 AS k, x AS v FROM t UNION ALL SELECT 2 AS k, y FROM t) q WHERE q.k = 1;
SELECT SUM(COUNT(*)) OVER () / 2 h, g FROM t GROUP BY g;
SELECT id, CASE WHEN x > 1 THEN 1.5 WHEN x = 1 THEN 2 END / 2 h FROM t;
SELECT COALESCE(x, 1.5) / 2 h FROM t;
SELECT DISTINCT g + 1 AS k FROM t ORDER BY g + 1 LIMIT 1;
SELECT t.id FROM t WHERE t.x IN (7, (SELECT MAX(u.x) FROM u));
SELECT t.id, ((SELECT MIN(u.x) FROM u WHERE u.g = t.g)) v FROM t;
SELECT t.id FROM t WHERE t.x IN ((SELECT u.x FROM u));
SELECT id, (x > 1) <= f a, (x > 1) < f b, f >= (g > 1) c, f > (g > 1) e FROM t;

-- postgres mysql duckdb
SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.g = t.g HAVING COUNT(*) > 1);
WITH t AS (SELECT id, x FROM t WHERE x > 0) SELECT COUNT(*) FROM t;
SELECT id FROM t WHERE x > ALL (SELECT x FROM u WHERE u.g = t.g);
SELECT id FROM t WHERE x <> ALL (SELECT x FROM u);
SELECT id FROM t WHERE x = ANY (SELECT x FROM u WHERE u.z = 1);
SELECT f, COUNT(f) c, MIN(day) a, MAX(tm) b FROM t GROUP BY f;
SELECT id FROM t WHERE tm > '12:00:00' OR tm IS NULL;
SELECT id FROM t WHERE tm BETWEEN '00:00:00' AND '12:00:00';
SELECT NULLIF(x, g) a, GREATEST(x, g) b, LEAST(x, g, 1) c, COALESCE(x, g, 0) e FROM t;
SELECT x FROM t EXCEPT ALL SELECT x FROM u;
SELECT g, ANY_VALUE(g) a FROM t GROUP BY g;

-- postgres sqlite duckdb
SELECT COUNT(*) FILTER (WHERE x > 1) a, SUM(x) FILTER (WHERE x > 1) b FROM t;
SELECT t.id, u.id FROM t FULL JOIN u ON t.g = u.g AND t.x > 0;
SELECT CAST(d AS INTEGER) a, CAST(x AS DECIMAL(6,1)) / 4 b, CAST(f AS INTEGER) c FROM t;
SELECT SUM(CAST(f AS INTEGER)) a FROM t;

-- postgres duckdb
SELECT day + INTERVAL '1 day' a FROM t;
SELECT g, f, SUM(x) s, GROUPING(g) a, GROUPING(f) b FROM t GROUP BY ROLLUP (g, f);
SELECT g, f, COUNT(*) c FROM t GROUP BY GROUPING SETS ((g), (f), ());
SELECT g, f, COUNT(*) c FROM t GROUP BY g, CUBE (f);
SELECT g, COUNT(*) c FROM t GROUP BY GROUPING SETS ((g), (g));
SELECT g, SUM(x) s, SUM(SUM(x)) OVER (PARTITION BY GROUPING(g)) r FROM t GROUP BY ROLLUP (g);
SELECT DISTINCT ON (g) g, id FROM t ORDER BY g, x DESC NULLS LAST, id;
SELECT id FROM t ORDER BY x NULLS FIRST, id LIMIT 2;
SELECT id FROM t ORDER BY x DESC NULLS LAST, id LIMIT 2;
SELECT t.id, q.x FROM t LEFT JOIN LATERAL (SELECT u.x FROM u WHERE u.g = t.g ORDER BY u.x, u.id LIMIT 1) q ON TRUE;
SELECT t.id, q.n FROM t CROSS JOIN LATERAL (SELECT COUNT(*) n FROM u WHERE u.g = t.g) q;
SELECT t.id, q.v FROM t, LATERAL (SELECT t.x + 1 v UNION ALL SELECT t.g) q;
SELECT t.id, v.a, v.b FROM t JOIN (VALUES (1, 'x'), (2, NULL)) v(a, b) ON v.a = t.g;
SELECT x FROM t INTERSECT ALL SELECT x FROM u;
SELECT id FROM t WHERE x IS DISTINCT FROM g;
SELECT id, COUNT(*) FILTER (WHERE f) OVER (ORDER BY id) c FROM t;
SELECT id, day - day a, day + 1 b FROM t;
SELECT id FROM t WHERE x BETWEEN SYMMETRIC 2 AND 1;
SELECT id FROM t WHERE x >= ALL (SELECT x FROM u WHERE x IS NOT NULL);
SELECT v.x / 2 h FROM (VALUES (1), (2.5), (NULL)) v(x);
SELECT t.id, v.b FROM t JOIN (VALUES (1, 1.5), (2, 3)) v(a, b) ON v.a = t.g;
SELECT x FROM t ORDER BY x + 1 NULLS LAST, id LIMIT 2;

-- duckdb
SELECT id FROM t WHERE STRFTIME(day, '%Y-%m') = '2024-01';
SELECT id, g FROM t QUALIFY ROW_NUMBER() OVER (PARTITION BY g ORDER BY x, id) = 1;
SELECT g, SUM(x) s FROM t GROUP BY g QUALIFY RANK() OVER (ORDER BY SUM(x)) = 1;
SELECT t.id FROM t SEMI JOIN u ON t.g = u.g;
SELECT t.id FROM t ANTI JOIN u ON t.g = u.g;
SELECT g, ALL_X FROM (SELECT g, COUNT(*) ALL_X FROM t GROUP BY ALL) q;

-- mysql
SELECT CAST(d AS SIGNED) a, d DIV 1 b, x DIV 2 c FROM t;
SELECT IF(x > 1, g, NULL) a, IFNULL(x, 0) b, x <=> g c FROM t;
SELECT id FROM t WHERE x XOR f;
SELECT g, id FROM t GROUP BY g;
SELECT COUNT(DISTINCT g, x) c FROM t;
SELECT COUNT(DISTINCT g, x, f) c FROM t;
SELECT id FROM t WHERE f = 1;
SELECT SUM(f) a, AVG(f) b, SUM(x > 1) c FROM t;
SELECT TIMESTAMPDIFF(MINUTE, '2024-01-01 00:00:00', day) a FROM t;
SELECT id FROM t WHERE NOT x;
SELECT id FROM t WHERE x;
SELECT id FROM t WHERE x IN (SELECT ROW_NUMBER() OVER (ORDER BY g) FROM u GROUP BY g);
SELECT id FROM t WHERE x IN (SELECT x FROM u GROUP BY g UNION ALL SELECT 0);
SELECT id FROM t WHERE x NOT IN (SELECT x FROM u WHERE x IS NOT NULL GROUP BY g);
SELECT day + INTERVAL 1 DAY a, day + INTERVAL 1 MONTH b, day + INTERVAL 1 HOUR c FROM t;
SELECT g, COUNT(*) c FROM t GROUP BY g ORDER BY c DESC, g LIMIT 1;
SELECT id FROM t WHERE DATE_FORMAT(day, '%Y-%m') = '2024-01';
SELECT id, DATE_FORMAT(day, '%Y') = '2023' a, DATE_FORMAT(day, '%Y-%m-%d') = '2024-02-29' b FROM t;
SELECT YEAR(day) y, MONTH(day) m, DAY(day) d, QUARTER(day) q, DATEDIFF(day, '2024-01-01') n, LAST_DAY(day) l FROM t;
SELECT DAYOFWEEK(day) a, DAYOFYEAR(day) b FROM t;
SELECT ADDDATE(day, 1) a, SUBDATE(day, 1) b, ADDDATE(day, INTERVAL 1 MONTH) c, SUBDATE(day, INTERVAL 1 MONTH) d FROM t;
SELECT id FROM t WHERE '2024-01-31' + INTERVAL 1 DAY > day;

-- postgres
SELECT BOOL_AND(f) a, BOOL_OR(f) b, EVERY(x > 0) c FROM t;
SELECT id FROM t WHERE TO_CHAR(day, 'YYYY-MM') = '2024-01';
SELECT id FROM t WHERE TO_CHAR(day, 'YYYY-MM') IN ('2023-12', '2024-02');
SELECT id, TO_CHAR(day, 'YYYY') = '2023' a, TO_CHAR(day, 'YYYY-MM-DD') = '2024-02-29' b FROM t;
SELECT id FROM t WHERE DATE_TRUNC('month', day) = DATE '2024-02-01';
SELECT EXTRACT(YEAR FROM day) y, EXTRACT(MONTH FROM day) m, EXTRACT(DAY FROM day) d, EXTRACT(QUARTER FROM day) q FROM t;
SELECT EXTRACT(DOW FROM day) a, EXTRACT(ISODOW FROM day) b, EXTRACT(DOY FROM day) c FROM t;
SELECT EXTRACT(HOUR FROM tm) a, EXTRACT(MINUTE FROM tm) b, EXTRACT(SECOND FROM tm) c FROM t;
SELECT id FROM t WHERE EXTRACT(DOW FROM day) IN (0, 6);
SELECT day + INTERVAL '1 month' a, day - INTERVAL '1 year' b, day + INTERVAL '36 hours' c FROM t;
SELECT DATE_TRUNC('week', day) a, DATE_TRUNC('quarter', day) b, DATE_TRUNC('year', day) c FROM t;

-- sqlite
SELECT MAX(x, g) a, MIN(x, g) b FROM t;
SELECT id FROM t WHERE STRFTIME('%Y-%m', day) = '2024-01';
SELECT STRFTIME('%Y', day) = '2023' a, STRFTIME('%Y-%m-%d', day) = '2024-02-29' b FROM t;
SELECT g, x FROM t GROUP BY g;
SELECT id FROM t WHERE x IS g;
SELECT id FROM t WHERE f;
SELECT id FROM t ORDER BY x NULLS LAST, id LIMIT 2;
SELECT CAST(d AS INTEGER) a, x / 2 b, x / 2.0 c FROM t;
SELECT SUM(y) / 2 h FROM t;
SELECT SUM(q.n) / 2 h FROM (SELECT COUNT(*) n FROM t GROUP BY g) q;
SELECT t.id, (SELECT u.x FROM u ORDER BY u.x, u.id) v FROM t;
SELECT t.id, (SELECT u.x FROM u ORDER BY u.id DESC LIMIT 2) v FROM t;
SELECT t.id FROM t WHERE t.x IN (7, (SELECT u.x FROM u ORDER BY u.id));

-- postgres mysql sqlite duckdb
SELECT id, LOWER(s) a, UPPER(s) b FROM t;
SELECT id FROM t WHERE LOWER(s) = 'ab';
SELECT id FROM t WHERE UPPER(s) IN ('AB', 'B');
SELECT id, LENGTH(s) n FROM t WHERE LENGTH(s) > 1;
SELECT id, TRIM(s) a, REPLACE(s, 'a', 'b') b FROM t;
SELECT id, SUBSTRING(s, 1, 1) a, SUBSTRING(s, 2) b FROM t;
SELECT id FROM t WHERE SUBSTRING(s, 1, 1) = 'a';
SELECT id FROM t WHERE s LIKE 'a%';
SELECT id FROM t WHERE s LIKE '%b%';
SELECT id FROM t WHERE s LIKE 'a!_%' ESCAPE '!';
SELECT id FROM t WHERE s LIKE 'ab' OR s NOT LIKE 'a%';
SELECT id, CONCAT(s, '-', x) a FROM t;
SELECT id FROM t WHERE COALESCE(s, 'none') = 'none';
SELECT MIN(s) a, MAX(s) b, COUNT(DISTINCT s) c FROM t;
SELECT s, COUNT(*) n FROM t WHERE s >= 'ab' GROUP BY s;
SELECT id FROM t WHERE s < 'b' ORDER BY s, id LIMIT 2;
SELECT id, CASE s WHEN 'ab' THEN 1 WHEN '' THEN 2 END v FROM t;
SELECT id, POWER(x, 2) a, SQRT(ABS(x)) b FROM t;
SELECT id, LN(x) a, EXP(x) b FROM t WHERE x > 0;
SELECT t.id FROM t JOIN u ON t.x = u.x AND t.s <> 'b';

-- postgres mysql duckdb
SELECT id, LEFT(s, 1) a, RIGHT(s, 1) b FROM t;
SELECT id FROM t WHERE LEFT(s, 2) = 'ab';
SELECT id, REVERSE(s) a, LPAD(s, 3, '*') b, RPAD(s, 3, '*') c FROM t;
SELECT id, EXTRACT(YEAR FROM ts) a, EXTRACT(MONTH FROM ts) b, EXTRACT(HOUR FROM ts) c, EXTRACT(MINUTE FROM ts) e FROM t;
SELECT id, CAST(ts AS DATE) a FROM t WHERE ts >= '2024-01-31';
SELECT id FROM t WHERE ts < '2024-01-31 23:45:00' OR CAST(ts AS DATE) = day;
SELECT id, MOD(x, 2) a, MOD(d, 1) b FROM t;

-- postgres sqlite duckdb
SELECT id, s || '-' || id a FROM t;
SELECT id, CAST(x AS VARCHAR(10)) a, CAST(x AS TEXT) = '1' b FROM t;

-- postgres duckdb
SELECT id, DATE_TRUNC('hour', ts) a, DATE_TRUNC('day', ts) b, DATE_TRUNC('month', ts) c FROM t;
SELECT id, ts + INTERVAL '90 minutes' a, ts - INTERVAL '1 day' b, ts + INTERVAL '1 month' c FROM t;
SELECT id, TRUNC(d, 1) a, TRUNC(d) b FROM t;
SELECT id, SPLIT_PART(s, '_', 1) a FROM t WHERE s <> '';
SELECT id, NULLIF(s, '') a, GREATEST(s, 'b') b FROM t;
SELECT id FROM t WHERE s ILIKE 'AB%';

-- postgres
SELECT id, INITCAP(s) a FROM t;
SELECT id FROM t WHERE s ~ '^a';
SELECT id, TO_CHAR(ts, 'YYYY-MM') = '2024-01' a, TO_CHAR(ts, 'HH24:MI') b, TO_CHAR(day, 'HH24:MI') c, TO_CHAR(day, 'DD Mon') d FROM t;
SELECT id, ts::date - day a, EXTRACT(SECOND FROM ts) b FROM t;
SELECT STRING_AGG(s, ',' ORDER BY id) a FROM t;

-- mysql
SELECT id, CAST(x AS CHAR) a, CAST(x AS CHAR) = '1' b FROM t;
SELECT id, HOUR(ts) a, DATE(ts) b, TIMESTAMPDIFF(HOUR, ts, '2024-03-01') c, DATEDIFF(ts, day) e FROM t;
SELECT id, ts + INTERVAL 90 MINUTE a, ts - INTERVAL 1 DAY b, DATE_ADD(ts, INTERVAL 1 MONTH) c FROM t;
SELECT id, TRUNCATE(d, 1) a, TRUNCATE(d, 0) b FROM t;
SELECT id FROM t WHERE s REGEXP '^a';
SELECT id, CAST('2024-01-31' AS DATE) = day a FROM t;
SELECT id, DATE_FORMAT(ts, '%H:%i') a, DATE_FORMAT(ts, '%Y-%m-%d') b, DATE_FORMAT(ts, '%d/%m/%Y') c, DATE_FORMAT(day, '%H:%i') d FROM t;

-- duckdb
SELECT id, DATEDIFF('month', day, DATE '2024-03-01') a, DATEDIFF('year', day, DATE '2024-03-01') b FROM t;
SELECT id FROM t WHERE REGEXP_MATCHES(s, '^a');
SELECT id, STRFTIME(ts, '%H:%M') a, STRFTIME(ts, '%Y-%m-%d') b, STRFTIME(day, '%H:%M') c FROM t;
SELECT id, day::TIMESTAMP = ts a, TRY_CAST(s AS INTEGER) b FROM t;

-- sqlite
SELECT id, STRFTIME('%Y', day) a, DATE(day) b FROM t;
SELECT id, s || x a, INSTR(s, 'b') b FROM t;

-- mysql
SELECT id, LENGTH(d) a, LENGTH(d * 1.0) b, LENGTH(d / 3) c, LENGTH(x) e, LENGTH(x + 0.0) g, LENGTH(f) h FROM t;
SELECT id, LEFT(day, 7) a, LEFT(ts, 10) b, SUBSTRING(ts, 12, 5) c, RIGHT(d, 2) e, RIGHT(d * 1.0, 2) g FROM t;
SELECT id FROM t WHERE LEFT(day, 7) = '2024-01';
SELECT id, REPLACE(d, '.', ',') a, LOCATE('5', d) b, REVERSE(x) c, TRIM(d + 0.000) e, LPAD(x, 4, '0') g FROM t;
SELECT id, LENGTH(e) a, CONCAT(e, '') b, CONCAT(d, '') c, CONCAT(f, '') g, CONCAT(day, '') h, CONCAT(ts, '') i FROM t;
SELECT id FROM t WHERE d REGEXP '0$';
SELECT id FROM t WHERE ts REGEXP '00$' AND day REGEXP '^2024';
SELECT GROUP_CONCAT(d ORDER BY id) a FROM t;
SELECT MAX(id) FROM t HAVING GROUP_CONCAT(d) = '1.50' OR GROUP_CONCAT(d * 1.0) = '1.500';
SELECT id, CAST(fine AS DATETIME) a, CAST(fine AS DATETIME(3)) b, CAST(fine AS DATETIME(6)) c, CAST(ts AS DATETIME) e FROM t;
SELECT id FROM t WHERE CAST(fine AS DATETIME) = '2024-01-31 10:00:01' OR CAST(fine AS DATETIME) = '2000-01-01';
SELECT id, CAST(tm AS TIME) a, CAST(day AS DATETIME) b, LEFT(CAST(day AS DATETIME), 13) c FROM t;
SELECT id, CAST(e AS CHAR) a, CAST(e AS DECIMAL(6, 1)) b, CAST(e AS SIGNED) c, CAST(d AS CHAR(3)) g, CAST(x AS UNSIGNED) h FROM t;
SELECT id, MD5(x) a, MD5(d) b, CHAR_LENGTH(s) g, SUBSTRING_INDEX(s, '_', 1) h, SUBSTRING_INDEX(s, 'b', -1) i FROM t;

-- sqlite
SELECT id, LENGTH(x) a, LENGTH(e) b, LENGTH(day) c, SUBSTR(day, 1, 7) g, SUBSTR(x, 1, 1) h, REPLACE(x, '1', '2') i FROM t;
SELECT id FROM t WHERE SUBSTR(day, 1, 7) = '2024-01';
SELECT id, CAST(e AS TEXT) a, CAST(e AS INTEGER) b, CAST(s AS INTEGER) c FROM t;

-- postgres
SELECT id, fine::timestamp(0) a, fine::timestamp(3) b, fine::date c, fine::timestamp e FROM t;
SELECT id FROM t WHERE fine::timestamp(0) = '2024-01-31 10:00:01' OR fine::timestamp(0) = '1999-12-31 23:59:59';
SELECT id, e::text a, d::text b, (d * 1.0)::text c, x::text g, day::text h, f::text i, tm::text j, ts::text k, fine::text l FROM t;
SELECT id, LENGTH(d::text) a, CONCAT(d, e, x, f, day, tm, fine) b FROM t;
SELECT id, e::numeric a, e::int b, d::int c, d::numeric(6, 1) g, x::float8 / 2 h, s::varchar(2) i FROM t;
SELECT STRING_AGG(d::text, ',') a FROM t WHERE id = 1;
SELECT id, POSITION('b' IN s) a, STRPOS(s, 'c') b, MD5(s) c, STARTS_WITH(s, 'a') e, CHAR_LENGTH(s) g FROM t;
SELECT id, CONCAT(f, 'x') a, f || 'x' b, x || 'x' c, d || 'x' g FROM t;
SELECT id, EXTRACT(SECOND FROM fine) a, DATE_TRUNC('second', fine) b, DATE_TRUNC('minute', fine) c FROM t;

-- duckdb
SELECT id, fine::DATE a, e::VARCHAR b, d::VARCHAR c, (d * 1.0)::VARCHAR g, x::VARCHAR h, f::VARCHAR i, day::VARCHAR j FROM t;
SELECT id, e::INTEGER a, d::INTEGER b, d::DECIMAL(6, 1) c, x::DOUBLE / 2 g, CONCAT(d, x, f, day) h FROM t;
SELECT id, EXTRACT(SECOND FROM fine) a, DATE_TRUNC('second', fine) b, STARTS_WITH(s, 'a') c, CONTAINS(s, 'b') g FROM t;
SELECT MAX(id) FROM t HAVING STRING_AGG(d, ',') = '1.50' OR STRING_AGG(d * 1.0, ',') = '1.500';

-- postgres mysql sqlite duckdb
SELECT id, SIGN(x) a, SIGN(d) b, SIGN(x - 1) * 2 c FROM t;
SELECT id, LOG(2, x) a, LOG(10, x) b FROM t WHERE x > 0;

-- postgres duckdb
SELECT id, CBRT(x) a, LOG(x) b FROM t WHERE x > 0;
SELECT id, CURRENT_DATE - day a, day < CURRENT_DATE b, ts < CURRENT_TIMESTAMP c FROM t;

-- mysql
SELECT id, LOG(x) a, LOG10(x) b, LOG2(x) c FROM t WHERE x > 0;
SELECT id, MINUTE(ts) a, SECOND(ts) b, DAYOFMONTH(day) c, TIMESTAMP(day) e, HOUR(tm) g FROM t;
SELECT id, day < CURRENT_DATE a, ts < NOW() b, DATEDIFF(CURDATE(), day) c FROM t;

-- duckdb
SELECT id, MINUTE(ts) a, SECOND(ts) b, ISODOW(day) c, DAYOFWEEK(day) d, ENDS_WITH(s, 'b') e, UNICODE(s) g FROM t;

-- sqlite
SELECT id, UNICODE(s) a, LOG(x) b FROM t WHERE x > 0;

-- mysql
SELECT id, CAST(s AS SIGNED) a, CAST(s AS DECIMAL(6, 2)) b FROM t;
SELECT id, day + 0 a, ts > day b, day = '2024-01-31' c, x = '1' e FROM t;
SELECT id, COALESCE(d, x) a, IF(x > 1, d, x) b, CONCAT(COALESCE(d, x), '') c, CONCAT(IF(x > 1, d, x), '') e FROM t;
SELECT id, CONCAT(ROUND(d, 1), '') a, CONCAT(ROUND(d), '') b, CONCAT(d * d, '') c, CONCAT(x / 2, '') e, CONCAT(d / 3, '') g FROM t;
SELECT CONCAT(SUM(d), '') a, CONCAT(AVG(d), '') b, CONCAT(SUM(x), '') c, CONCAT(AVG(x), '') e, CONCAT(MAX(d), '') g FROM t;

-- postgres
SELECT id, CONCAT(COALESCE(d, x), '') a, CONCAT(CASE WHEN x > 1 THEN d ELSE x END, '') b, (d + x)::text c FROM t;
SELECT id, ROUND(d, 1)::text a, ROUND(d)::text b, (d * d)::text c, (x / 2)::text e, TRUNC(d, 1)::text g, ABS(d)::text h FROM t;
SELECT id, TRUNC(x, 1)::text a, ROUND(x, 1)::text b, TRUNC(x)::text c, SIGN(d)::text e, (d % 1)::text g, (-d)::text h FROM t;
SELECT SUM(d)::text a, SUM(x)::text b, MAX(d)::text c, MIN(ts)::text e, COUNT(*)::text g FROM t;
SELECT (UPPER(s) || d)::text a, (id::text || x)::text b FROM t;

-- duckdb
SELECT id, ROUND(d, 1)::VARCHAR a, (d + x)::VARCHAR b, (x / 2)::VARCHAR c, ABS(d)::VARCHAR e FROM t;

-- mysql
SELECT id, CONCAT(fine, '') a, LEFT(fine, 23) b, LENGTH(fine) c, CAST(fine AS CHAR) e, CONCAT(tm, 'x') g, CONCAT(ts) h FROM t;
SELECT id, CONCAT(CAST(fine AS DATETIME(2)), '') a, CONCAT(TIMESTAMP '2024-01-31 10:00:00.50', '') b FROM t;
SELECT id FROM t WHERE fine <= TIMESTAMP '2024-01-31 10:00:00.5' OR fine = TIMESTAMP '1999-12-31 23:59:59.500';
SELECT GROUP_CONCAT(fine ORDER BY id) a, MAX(CONCAT(fine, '')) b FROM t;

-- postgres
SELECT id, CONCAT(fine) a, CONCAT(fine::timestamp(3), 'x') b, fine::timestamp(1)::text c, CONCAT(f) e, CONCAT(d) g FROM t;

-- postgres mysql
SELECT id, CONCAT(x) a, CONCAT(s) b, CONCAT(day) c FROM t;

-- postgres duckdb
SELECT g, STRING_AGG(s, ',' ORDER BY id) a, STRING_AGG(s, '-' ORDER BY x DESC NULLS LAST, id) b FROM t GROUP BY g;
SELECT STRING_AGG(DISTINCT s, ',' ORDER BY s) a, STRING_AGG(s, ',' ORDER BY id) FILTER (WHERE x > 1) b FROM t;

-- mysql
SELECT g, GROUP_CONCAT(s ORDER BY id) a, GROUP_CONCAT(x ORDER BY x DESC, id SEPARATOR '-') b FROM t GROUP BY g;
SELECT g, GROUP_CONCAT(d ORDER BY x, id) a, GROUP_CONCAT(day ORDER BY day, id SEPARATOR ' ') b FROM t GROUP BY g;

-- sqlite
SELECT g, GROUP_CONCAT(s, ',' ORDER BY id) a, GROUP_CONCAT(s, '-' ORDER BY x DESC, id) b FROM t GROUP BY g;

-- postgres duckdb
SELECT id, REGEXP_REPLACE(s, 'b', 'x') a, REGEXP_REPLACE(s, '[^a-z]', '', 'g') b, REPEAT(s, 2) c, TRANSLATE(s, 'ab', 'xy') e FROM t;

-- postgres
SELECT id, REGEXP_SUBSTR(s, '[a-z]+') a, REGEXP_REPLACE(s, 'A', 'x', 'gi') b, s ~ '^[a-z]+$' c, s ~* 'B' e, REGEXP_LIKE(s, 'B', 'i') g FROM t;

-- duckdb
SELECT id, REGEXP_EXTRACT(s, '[a-z]+') a, REGEXP_EXTRACT(s, '(a)(b)', 2) b FROM t;

-- mysql
SELECT id, REGEXP_REPLACE(s, 'b', 'x') a, REGEXP_SUBSTR(s, '[a-z]+') b, REPEAT(s, 2) c, FIND_IN_SET(s, 'abc,ab,b') e FROM t;
SELECT id, s REGEXP '^[a-z]+$' a, LOCATE('B', s) b, CHAR_LENGTH(s) c, SUBSTRING_INDEX(s, '', 1) e FROM t;
SELECT id FROM t ORDER BY FIELD(g, 2, 1, 3), FIELD(s, 'b', 'ab') DESC, id;
SELECT id, WEEKDAY(day) a, DAYOFWEEK(day) b, TIME(ts) c, TIME(fine) e FROM t;
SELECT id FROM t WHERE TIME(ts) >= '12:00' AND WEEKDAY(ts) < 5;

-- postgres duckdb
SELECT id, ts::time a, fine::time b, ts::time >= '12:00' c FROM t;

-- mysql
SELECT id FROM t WHERE TIME(ts) >= '12:00' OR TIME(ts) < '12:00:00';
SELECT id, TIME(fine) > '10:00:00' a, COALESCE(tm, tm) = '12:00' b, tm = '12:00' c, TIME(ts) IN ('12:00', '00:00:00') e FROM t;
SELECT id, TIME(ts) BETWEEN '09:00' AND '12:00:00' a, TIME(ts) = tm b, x FROM (SELECT id, ts, tm, tm AS x FROM t) q WHERE x >= '12:00';
SELECT g, MAX(tm) a FROM t GROUP BY g HAVING MAX(tm) = '12:00' OR MAX(tm) = '23:59:59';

-- One inside another. The translation to DuckDB replaces parts of a query, and has to reach what is inside a part.
-- mysql
SELECT id, ROUND(ROUND(e) / 2) a, ROUND(ROUND(e, 1)) b, CAST(CAST(e AS SIGNED) / 2.0 AS SIGNED) c FROM t;
SELECT g, ROUND(SUM(f = (x > 1)) / COUNT(*) * 100, 2) a, SUM(x = 1) / 4 b, (MAX(x = 1) + MAX(x = 2)) / 3 * 100 c FROM t GROUP BY g;
SELECT id, d <= (e = (x > 1)) a, (x = 1) + ((x = 2) + 1) b, (x = 1) / 4 * 100 c, -(x = 1) * 0.5 k FROM t;
SELECT id, COALESCE(x = 1, 0.5) * 10 a, IF(x = 1, x = 2, 0.25) * 100 b, FLOOR(x = 1) c, ROUND(x = 1, 1) k FROM t;
SELECT id, (d DIV 2) DIV 2.0 a, (d DIV 1) * (d DIV 1) b, SQRT(SQRT(x)) c, LN(LN(x) + 1) k FROM t;
SELECT id, CONCAT(x, CONCAT(x = 1, day)) a, CONCAT(day, CONCAT(day, d)) b, LEFT(CONCAT(day, LEFT(day, 7)), 12) c FROM t;
SELECT id, SUBSTRING(SUBSTRING(s, x), x) a, LENGTH(CONCAT(day, LENGTH(day))) b, CAST(CONCAT(CAST(x AS SIGNED), 'x') AS SIGNED) c FROM t;
SELECT id, FIND_IN_SET(s, CONCAT(s, ',', FIND_IN_SET(s, 'ab,b'))) a, SUBSTRING_INDEX(SUBSTRING_INDEX(CONCAT(ROUND(e), 'b1b'), 'b', 2), 'b', -1) b FROM t;
SELECT id FROM t WHERE (s LIKE 'A%') = (s LIKE '%b') OR s LIKE CONCAT(s LIKE 'A%', '%');
SELECT id, CAST(CAST(fine AS DATETIME) AS DATETIME) a, CAST(-1 * CAST(x AS SIGNED) AS UNSIGNED) b FROM t;
-- sqlite
SELECT id, ROUND(ROUND(e) / 2) a, CAST(CAST(e AS INTEGER) / 2.0 AS INTEGER) b, (x = 1) + ((x = 2) + 1) c, (x = 1) / 4.0 * 100 k FROM t;
SELECT id, COALESCE(x = 1, 0.5) * 10 a, (x > 1) || (x > 0) b, CAST(CAST(s AS INTEGER) || 'x' AS INTEGER) c FROM t;
SELECT g, SUM(x = 1) * 1.0 / COUNT(*) * 100 a, SUM(x = 1) || '%' b FROM t GROUP BY g;
-- postgres
SELECT id, ROUND(ROUND(e) / 2) a, CAST(CAST(e AS INTEGER) / 2.0 AS INTEGER) b, CAST(CAST(CAST(e AS INTEGER) AS DOUBLE PRECISION) / 4 AS INTEGER) c FROM t;
SELECT id, CONCAT(x, CONCAT(x = 1, day)) a, CONCAT(day, CONCAT(day, d)) b, SUBSTRING(SUBSTRING(s, x), x) c FROM t;
SELECT id, CAST(CAST(fine AS TIMESTAMP(0)) AS TIMESTAMP(0)) a, x / (CASE WHEN x / 2 = 0 THEN 1 ELSE x / 2 END) b FROM t;
SELECT id, SPLIT_PART(SPLIT_PART(s, 'c', 1), 'b', 1) a, EXTRACT(DOW FROM day) + EXTRACT(DOW FROM DATE '2024-01-31') b FROM t;

-- Whole rows, where something may be NULL.
-- postgres mysql sqlite
SELECT id, (g, x) > (1, 2) a, (g, x) >= (1, 2) b, (g, x) < (x, g) c, (g, x) <= (2, 1) e, (g, x, id) >= (1, 1, 2) k FROM t;
SELECT id FROM t WHERE (g, x) > (1, 1) OR (x, g, id) <= (2, 1, 3);
SELECT id FROM t WHERE NOT (g, x) > (1, 1) ORDER BY id LIMIT 2;
SELECT a.id, b.id FROM t a JOIN t b ON (a.day, a.id) < (b.day, b.id);
-- mysql
SELECT id, (day, id) < ('2024-01-31 12:00:00', 1) a, (day, id) = ('2024-01-31 12:00:00', 2) b, (d, s) >= ('1.5', 'AB') c FROM t;

-- A date beside a moment, and whole months between two of them.
-- mysql
SELECT id, day < '2024-01-31 12:00:00' a, day = '2024-01-31 12:00' b, day >= '2024-01-31 00:00:00' c, '2023-12-31 00:00:01' > day e FROM t;
SELECT id FROM t WHERE day BETWEEN '2023-12-31 12:00:00' AND '2024-01-31 23:59:59';
SELECT id, day IN ('2024-01-31 00:00:00', '2023-12-31 09:00:00') a, CASE day WHEN '2024-01-31 12:00:00' THEN 1 WHEN '2024-02-29 00:00:00' THEN 2 END b FROM t;
SELECT id, DATE(ts) <= '2024-01-30 23:59:59' a, NULLIF(day, '2024-01-31 12:00:00') IS NULL b, NULLIF(day, '2024-01-31 00:00:00') IS NULL c FROM t;
SELECT id, TIMESTAMPDIFF(YEAR, day, '2025-02-28') a, TIMESTAMPDIFF(YEAR, '2025-02-28', day) b, TIMESTAMPDIFF(YEAR, day, '2025-12-31') c FROM t;
SELECT id, TIMESTAMPDIFF(MONTH, day, ts) a, TIMESTAMPDIFF(MONTH, ts, day) b, TIMESTAMPDIFF(MONTH, fine, '2024-03-31 10:00:00') c, TIMESTAMPDIFF(MONTH, '2024-03-30', day) e FROM t;
SELECT id, TIMESTAMPDIFF(QUARTER, ts, '2024-10-31') a, TIMESTAMPDIFF(QUARTER, '2024-10-30 12:00:01', ts) b, TIMESTAMPDIFF(MONTH, day, day + INTERVAL 1 MONTH) c FROM t;
SELECT COUNT(*) a FROM t WHERE TIMESTAMPDIFF(YEAR, day, ts) >= 1 OR TIMESTAMPDIFF(MONTH, ts, day) >= 1;
