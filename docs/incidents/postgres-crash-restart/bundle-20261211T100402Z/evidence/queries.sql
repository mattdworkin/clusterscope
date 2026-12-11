-- Example queries for evidence.sqlite (open a copy in DBeaver).
SELECT phase, throughput, p99_ms, error_rate_percent, simulated
FROM phases ORDER BY started_at;

SELECT rule_id, status, confidence FROM diagnosis;

SELECT name, limit_value, actual, status FROM thresholds;

SELECT phase, operation, SUM(attempts) AS attempts, SUM(errors) AS errors,
       SUM(throughput) AS successes
FROM operations GROUP BY phase, operation ORDER BY phase, operation;

SELECT path, sha256, size_bytes FROM artifacts ORDER BY path;
