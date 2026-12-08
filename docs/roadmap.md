# Roadmap decisions

## JDBC sidecar: deferred

ClusterScope's adapter boundary is the workload engine interface: an engine reports
per-second samples with an honest `data_source`, operation aggregates, errors and a
redacted target summary. The built-in PostgreSQL wire client covers PostgreSQL/YSQL.

Build a JDBC sidecar only when real users need multi-database support beyond
PostgreSQL-compatible engines, or JDBC-specific behavior (prepared statements, smart-driver
load balancing, pool behavior) that the native client cannot answer. The design and trigger
are in `jdbc-sidecar.md`; no Java sidecar is built now.

## DBeaver plugin: deferred

DBeaver is currently an interoperability target: evidence bundles export SQLite/CSV for
DBeaver, and connection profiles import/export the verified `data-sources.json` subset
without passwords.

Build a DBeaver plugin only after ClusterScope has real users, the bundle/profile formats
are stable, real SQL evidence is in use, and users ask to launch runs or view results inside
DBeaver. Prerequisites include Eclipse/OSGi maintenance capacity and a signing/update-site
plan. No plugin is built now.
