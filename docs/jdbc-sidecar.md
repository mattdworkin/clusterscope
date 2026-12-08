# JDBC sidecar: design

**Status: design only. Nothing here is built.** `clusterscope/jdbc_sidecar.py` holds the
interface; its methods raise `NotImplementedError`, and no scenario setting reaches it.

## Why it might be wanted

ClusterScope's own client speaks the PostgreSQL simple query protocol. Some questions need the
driver that an application really uses:

- prepared statements and server-side plan caching
- the YugabyteDB smart driver's topology-aware load balancing
- connection pool behavior (HikariCP) during a fault
- client-side cost and garbage collection pauses in the JVM

## Gate

Build it only when at least one real user has an experiment that the built-in client cannot
answer for one of those reasons. Until then it would add a JVM, a build toolchain and
third-party jars to a project that needs nothing installed.

## Shape

A separate, optional process started by ClusterScope. The core stays standard library only.

```
orchestrator -- JSON lines over stdin/stdout -- java -jar sidecar.jar -- JDBC -- cluster
```

| Message | Direction | Contents |
|---|---|---|
| `start` | to sidecar | `SidecarTarget`, `SidecarRequest` |
| `ready` | from sidecar | driver name and version, server version, statement that will run |
| `sample` | both | request for second `t`; reply with `SidecarSample` |
| `error` | from sidecar | message and SQLSTATE; never dropped |
| `close` | to sidecar | stop, disconnect, exit |

No network listener: pipes avoid an unauthenticated local port.

## Rules it must keep

- **Labels.** Results have the source `jdbc`. Runs from different sources are already refused
  by `compare`. A sidecar that cannot start refuses the run; it never falls back to simulation.
- **Passwords.** Only from `CLUSTERSCOPE_PG_PASSWORD` in the environment: never in messages,
  arguments, JDBC URLs or bundles.
- **Writes.** The same `cluster.allow_writes` gate and the same `clusterscope_probe` table,
  checked by the orchestrator *and* by the sidecar.
- **Caps.** The limits in `catalog.py` apply unchanged.
- **Lifetime.** Exits when stdin closes, and has its own deadline, like `fault_worker`.
- **Jars.** Supplied by the user. ClusterScope does not download code.

## Open questions

- Whether to record latencies in the JVM as a histogram, to keep message sizes bounded.
- How to separate pool wait time from query time in the bundle.
- Whether a warm-up is needed before the baseline, so that JIT compilation is not measured.
