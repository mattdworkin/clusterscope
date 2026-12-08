"""The browsable half of a bundle: evidence.sqlite, CSV tables and a README."""

import hashlib
import json
import os
import sqlite3

DATABASE = "evidence.sqlite"
TABLES = {
    "run": "run facts as key/value pairs, including status, verdict, data source and notice",
    "samples": "client results, one row per second",
    "phases": "lifecycle phases with their times and client statistics",
    "thresholds": "declared limits and how the run measured up",
    "diagnosis": "every diagnosis rule, its outcome and the evidence behind it",
    "snapshots": "cluster snapshots, one row per node",
    "host_metrics": "real readings from the machine that ran ClusterScope",
    "operations": "workload operation aggregates, one row per second and operation",
    "artifacts": "pre-export bundle files with SHA-256 checksums (see DBEAVER.md)",
}
_NODE = ("alive", "cpu_percent", "memory_used_percent", "fsync_avg_ms", "tablet_leaders",
         "ops_per_sec")
_STATS = ("seconds", "attempts", "errors", "throughput", "error_rate_percent", "p50_ms",
          "p95_ms", "p99_ms", "connect_share")
_SAMPLE = ("timestamp", "fault_active", "t", "phase", "source", "connections", "attempts",
           "errors", "throughput", "mean_ms", "p50_ms", "p95_ms", "p99_ms", "connect_ms",
           "connect_share")


def phase_rows(manifest, analysis):
    stats = analysis["metrics"]["phases"]
    return [{"phase": p["name"], "started_at": p["started_at"], "ended_at": p["ended_at"],
             **{k: (stats.get(p["name"]) or {}).get(k) for k in _STATS},
             "simulated": manifest["simulated"]} for p in manifest["phases"]]


def threshold_rows(manifest, analysis):
    # "limit" is a reserved word in SQL.
    return [{"name": c["name"], "limit_value": c["limit"], "actual": c["actual"],
             "status": c["status"], "reason": c["reason"],
             "simulated": manifest["simulated"]} for c in analysis["thresholds"]]


def _diagnosis_rows(manifest, analysis):
    return [{"rule_id": r["id"], "title": r["title"], "status": r["status"],
             "confidence": r["confidence"], "rationale": r["rationale"],
             "evidence": json.dumps(r["evidence"]), "simulated": manifest["simulated"]}
            for r in analysis["diagnosis"]["rules"]]


def _snapshot_rows(snapshots):
    rows = []
    for when, snapshot in snapshots.items():
        # A snapshot without nodes still gets a row, so its absence is visible.
        for node in snapshot["nodes"] or [{}]:
            rows.append({"snapshot": when, "captured_at": snapshot.get("captured_at"),
                         "status": snapshot["status"], "source": snapshot.get("source"),
                         "node": node.get("name"), **{k: node.get(k) for k in _NODE},
                         "notes": "; ".join(snapshot["notes"]),
                         "simulated": snapshot["simulated"]})
    return rows


def _operation_rows(samples, simulated):
    rows = []
    for sample in samples:
        for operation, stats in (sample.get("operations") or {}).items():
            rows.append({"t": sample.get("t"), "phase": sample.get("phase"),
                         "operation": operation, **stats, "simulated": simulated})
    return rows


def _artifact_rows(out):
    rows = []
    for path in sorted(out.path.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(out.path).as_posix()
        if relative in ("manifest.json", "evidence/evidence.sqlite",
                        "evidence/artifacts.csv"):
            continue
        with open(path, "rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        rows.append({"path": relative, "sha256": digest,
                     "size_bytes": path.stat().st_size})
    return rows


def _run_rows(manifest, analysis):
    facts = {**manifest, "verdict": analysis["verdict"],
             "diagnosis_summary": analysis["diagnosis"]["summary"]}
    return [{"key": k, "value": v if isinstance(v, str) or v is None else json.dumps(v)}
            for k, v in facts.items()]


def _type(values):
    values = [v for v in values if v is not None]
    if values and all(isinstance(v, int) for v in values):  # bool included
        return "INTEGER"
    if values and all(isinstance(v, (int, float)) for v in values):
        return "REAL"
    return "TEXT" if values else "NUMERIC"


def _insert(db, table, rows, columns):
    columns = list(rows[0]) if rows else list(columns)
    names = [f'"{c}"' for c in columns]
    kinds = [_type([r[c] for r in rows]) for c in columns]
    db.execute(f'CREATE TABLE "{table}" ({", ".join(map(" ".join, zip(names, kinds)))})')
    db.executemany(f'INSERT INTO "{table}" VALUES ({", ".join("?" * len(columns))})',
                   [[r[c] for c in columns] for r in rows])


def _write_database(path, tables):
    temporary = path.with_name(path.name + ".partial")
    db = sqlite3.connect(temporary)
    try:
        with db:
            for name, (rows, columns) in tables.items():
                _insert(db, name, rows, columns)
    finally:
        db.close()
    os.replace(temporary, path)


def _readme(manifest, tables):
    simulated = manifest["simulated"]
    label = "> **WARNING: " if simulated else "> **"
    listing = "\n".join(f"| `{name}` | {TABLES[name]} |" for name in tables)
    query = ("SELECT phase, throughput, p99_ms, error_rate_percent, simulated\n"
             "FROM phases ORDER BY started_at;")
    return f"""# ClusterScope evidence: {manifest["run_id"]}

{label}{manifest["notice"]}**

Run status: {manifest["status"]}. For a summary, open `report.html` in a browser.

## Browse it in DBeaver

1. Work on a copy of `{DATABASE}`. Editing the original breaks the bundle's checksums.
2. In DBeaver, choose **New Connection > SQLite**.
3. Set the path to the copied `{DATABASE}`, then finish. No user or password is needed.

| Table | Contents |
|---|---|
{listing}

`simulated` is 1 for rows that came from a model rather than from a database.

```sql
{query}
```

The same samples, phases and thresholds are in `samples.csv`, `phases.csv` and, if declared,
`thresholds.csv`. Check the bundle with `python3 -m clusterscope verify <this directory>`.
"""


QUERIES = """-- Example queries for evidence.sqlite (open a copy in DBeaver).
SELECT phase, throughput, p99_ms, error_rate_percent, simulated
FROM phases ORDER BY started_at;

SELECT rule_id, status, confidence FROM diagnosis;

SELECT name, limit_value, actual, status FROM thresholds;

SELECT phase, operation, SUM(attempts) AS attempts, SUM(errors) AS errors,
       SUM(throughput) AS successes
FROM operations GROUP BY phase, operation ORDER BY phase, operation;

SELECT path, sha256, size_bytes FROM artifacts ORDER BY path;
"""


def export_evidence(out, manifest, analysis, data, host):
    """Add evidence/ (database, CSVs, DBeaver notes) to an unsealed bundle."""
    samples, snapshots = data["samples"], data["snapshots"]
    host_samples = host["samples"]
    phases = phase_rows(manifest, analysis)
    thresholds = threshold_rows(manifest, analysis)
    tables = {
        "run": (_run_rows(manifest, analysis), ()),
        "samples": ([{k: s.get(k) for k in _SAMPLE} | {"simulated": manifest["simulated"]}
                      for s in samples],
                    (*_SAMPLE, "simulated")),
        "phases": (phases, ("phase", "started_at", "ended_at", *_STATS, "simulated")),
        "thresholds": (thresholds, ("name", "limit_value", "actual", "status", "reason",
                                    "simulated")),
        "diagnosis": (_diagnosis_rows(manifest, analysis), ()),
        "snapshots": (_snapshot_rows(snapshots),
                      ("snapshot", "captured_at", "status", "source", "node", *_NODE,
                       "notes", "simulated")),
    }
    if host_samples:
        tables["host_metrics"] = (host_samples, ())
    operations = _operation_rows(samples, manifest["simulated"])
    tables["operations"] = (operations, ("t", "phase", "operation", "attempts", "errors",
                                         "throughput", "error_rate_percent", "mean_ms",
                                         "p50_ms", "p95_ms", "p99_ms", "simulated"))
    (out.path / "evidence").mkdir(parents=True, exist_ok=True)
    out.write_csv("evidence/phases.csv", phases)
    out.write_csv("evidence/thresholds.csv", thresholds)
    out.write_csv("evidence/samples.csv", tables["samples"][0])
    out.write_csv("evidence/operations.csv", operations)
    out.write_text("evidence/DBEAVER.md", _readme(manifest, {**tables, "artifacts": ()}))
    out.write_text("evidence/queries.sql", QUERIES)
    artifacts = _artifact_rows(out)
    tables["artifacts"] = (artifacts, ("path", "sha256", "size_bytes"))
    out.write_csv("evidence/artifacts.csv", artifacts)
    _write_database(out.path / "evidence" / DATABASE, tables)
    return {"database": f"evidence/{DATABASE}", "tables": sorted(tables),
            "dbeaver_instructions": "evidence/DBEAVER.md"}
