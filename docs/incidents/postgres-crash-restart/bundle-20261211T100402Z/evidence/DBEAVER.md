# ClusterScope evidence: postgres-crash-restart-20261211T100402Z

> **REAL SQL: latencies and errors come from PostgreSQL/YSQL statements executed by the built-in wire-protocol client. Snapshots and host metrics may still be unavailable or describe only the ClusterScope host.**

Run status: completed. For a summary, open `report.html` in a browser.

## Browse it in DBeaver

1. Work on a copy of `evidence.sqlite`. Editing the original breaks the bundle's checksums.
2. In DBeaver, choose **New Connection > SQLite**.
3. Set the path to the copied `evidence.sqlite`, then finish. No user or password is needed.

| Table | Contents |
|---|---|
| `run` | run facts as key/value pairs, including status, verdict, data source and notice |
| `samples` | client results, one row per second |
| `phases` | lifecycle phases with their times and client statistics |
| `thresholds` | declared limits and how the run measured up |
| `diagnosis` | every diagnosis rule, its outcome and the evidence behind it |
| `snapshots` | cluster snapshots, one row per node |
| `host_metrics` | real readings from the machine that ran ClusterScope |
| `operations` | workload operation aggregates, one row per second and operation |
| `artifacts` | pre-export bundle files with SHA-256 checksums (see DBEAVER.md) |

`simulated` is 1 for rows that came from a model rather than from a database.

```sql
SELECT phase, throughput, p99_ms, error_rate_percent, simulated
FROM phases ORDER BY started_at;
```

The same samples, phases and thresholds are in `samples.csv`, `phases.csv` and, if declared,
`thresholds.csv`. Check the bundle with `python3 -m clusterscope verify <this directory>`.
