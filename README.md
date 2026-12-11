# ClusterScope

**Reproduce a database incident on purpose, and keep the evidence.**

Something went wrong in production: a p99 spike, a burst of failed writes, a node that
restarted. The monitoring shows the symptom, but you can't reproduce it, can't tell whether
your fix helped, and can't hand anyone the evidence. ClusterScope is a flight recorder and
experiment runner for PostgreSQL-compatible databases, aimed first at YugabyteDB labs. One
scenario file declares the workload, the fault and the thresholds. ClusterScope runs
*baseline → fault → recovery* against a lab and leaves a portable evidence bundle: an offline
HTML report, per-second samples, the SQL errors the client saw, a rule-based diagnosis, and a
SQLite file you can open in DBeaver.

```sh
python3 -m clusterscope validate incident.yaml                              # what will it do?
python3 -m clusterscope run incident.yaml --i-understand-this-is-a-lab      # do it, record it
python3 -m clusterscope compare bundles/<before-fix> bundles/<after-fix>    # did the fix help?
```

Python 3.11+ standard library only: nothing to pip install.

> **Every bundle says what ran:** real PostgreSQL/YSQL statements, TCP connect timing only,
> or a simulation. Simulated and TCP-only data are never labelled as SQL. See [Limits](#limits).

## Quickstart: one command, real SQL

```sh
make quickstart              # or: scripts/quickstart.sh
```

This starts a throwaway **PostgreSQL 16** on `127.0.0.1:5433` (user `yugabyte`, database
`yugabyte`, lab password `clusterscope-lab`). Then it runs
[`examples/quickstart.yaml`](examples/quickstart.yaml): 60 s of real single-row `INSERT`s
over 4 connections, with no fault.

- **With Docker** (`make quickstart-docker`): [`docker-compose.yml`](docker-compose.yml)
  starts `postgres:16` and runs ClusterScope from the [`Dockerfile`](Dockerfile)
  (`python:3.12-slim`, no extra packages).
- **Without Docker** (`make quickstart-local`): [`scripts/local-pg.sh`](scripts/local-pg.sh)
  runs `initdb` and starts PostgreSQL from your own install (`apt install postgresql`, or set
  `PG_BIN`), with no root needed. The data lives in `.quickstart/`. Remove it with
  `make lab-down`.

`make quickstart` picks Docker when `docker compose` works, and the local path otherwise.
**The local path is the one verified so far.** The output below comes from it, on a machine
without Docker. The Docker path has not been run yet.

This is PostgreSQL, not YugabyteDB. The same scenario runs unchanged against a YugabyteDB
YSQL endpoint, because the engine speaks the PostgreSQL wire protocol, but that has not been
run against a live YugabyteDB cluster yet.

Real output of `make quickstart` (from a fresh checkout, 61.6 s including `initdb`; the repo
path is shortened to `.`):

```
==> Starting a local PostgreSQL lab on 127.0.0.1:5433 (scripts/local-pg.sh)
local-pg: postgres (PostgreSQL) 16.16 (Ubuntu 16.16-0ubuntu0.24.04.1) on 127.0.0.1:5433, data in ./.quickstart/pgdata
==> Running examples/quickstart.yaml (real SQL, about 70 s)
Mode: ysql. REAL SQL: latencies and errors come from PostgreSQL/YSQL statements executed by the built-in wire-protocol client. Snapshots and host metrics may still be unavailable or describe only the ClusterScope host.
Phase: ramp
Phase: baseline
Phase: analyze

Run: completed
Verdict: PASS
  p99_latency_ms: 1.896 (limit 50) pass
  error_rate_percent: 0.0 (limit 1.0) pass
Diagnosis: Inconclusive: no rule fired, and data was missing or conflicting for: CPU saturation, Memory pressure, WAL / fsync latency, Tablet hotspot / imbalance, Hot query.
Bundle: bundles/quickstart-20261211T100607Z
Report: bundles/quickstart-20261211T100607Z/report.html
```

That run averaged 8,861 inserts/s with p50 0.222 ms and p99 1.896 ms. The diagnosis is
"inconclusive" because with no fault there is no fault window to compare against. Tail
latency depends on your host. An earlier run on the same machine with 8 connections, while
the host was under heavy CPU pressure (PSI cpu "some" about 76 %), ended **FAIL** at
p99 57.69 ms against the 50 ms limit. The Python client's threads count towards that tail.

## Demo: a real database crash, recorded

[`docs/incidents/postgres-crash-restart.md`](docs/incidents/postgres-crash-restart.md) is a
real incident reproduction on **PostgreSQL 16.16 (not YugabyteDB)**. PostgreSQL is killed with
`pg_ctl -m immediate` in the middle of an `INSERT` workload, then restarted with WAL crash
recovery. The evidence bundle and a server-log excerpt are committed with it.

![Throughput during the real crash, from the bundle's report](docs/images/crash-restart-throughput.svg)

What the bundle showed:

- **Writes were unavailable for about 15.9 s** by the server log, and for 15 whole seconds of
  zero successful inserts in the client samples. Crash recovery itself took 0.94 s.
- **The client saw exact errors:** 296 × connection refused, then 20 × SQLSTATE `57P03`
  ("not yet accepting connections" / "starting up") during recovery.
- **The verdict said PASS, and that is a limitation of ClusterScope.** The overall error rate
  (0.0531 %) is attempt-weighted, so 15 dead seconds are diluted by about 600,000 healthy
  attempts. p99 (1.806 ms) counts successes only. The fault window alone shows a 31.65 % error
  rate. An availability threshold is the [next roadmap item](docs/roadmap.md).
- **No diagnosis rule fired.** None of the six rules models availability loss, and the
  write-up explains why each one stayed quiet.

```sh
make incident     # needs PostgreSQL binaries (local path); crashes only the local lab
```

## Why not just pg_stat_statements / DBeaver / pgBadger?

Use them. ClusterScope answers a different question. Those tools **observe** a database that
is already doing something. ClusterScope **causes** a declared workload and fault on a lab,
and **records** what the client saw, phase by phase.

| | Answers | Can't tell you |
|---|---|---|
| **pg_stat_statements** | Which statements are expensive: calls, total and mean time, rows, buffers, cumulative since the last reset | Client-side percentiles, a per-second timeline, or errors that never became a statement. In the demo, the 296 refused connections and the 57P03 rejections never reached it |
| **pgBadger** | What the server *logged*: slow statements, errors, checkpoints, connections, from logs you already have | Anything that was not logged, or the client's view. It can't replay the incident or check a fix |
| **DBeaver** | Interactive SQL, schema, sessions and locks while you look | It is not a load or fault tool, so there is no baseline, no fault window and no verdict |
| **ClusterScope** | "Under *this* workload, when *this* happens, what did clients see, and is it better after the fix?", as a checksummed bundle | Production monitoring, statement-level server internals, or high-rate load. The Python client is modest |

They fit together: the demo keeps the PostgreSQL server log, which is what pgBadger reads, next
to the bundle. The bundle's `evidence/evidence.sqlite` opens in DBeaver.

## More examples

```sh
python3 -m clusterscope catalog

# About 26 s. SIMULATED workload; the memory fault is real and allocates up to 128 MB here.
python3 -m clusterscope run examples/memory-pressure.yaml --i-understand-this-is-a-lab

# About 12 s. SIMULATED workload, no fault.
python3 -m clusterscope run examples/connection-churn.yaml

# Real SQL against your own lab (password only from the environment):
CLUSTERSCOPE_PG_PASSWORD=... python3 -m clusterscope run examples/real-ysql.yaml

# DBeaver connection profiles (passwords are never imported or exported):
python3 -m clusterscope profiles import ~/.local/share/DBeaverData/workspace6/General/.dbeaver/data-sources.json
python3 -m clusterscope profiles export profiles/lab.json /tmp/data-sources.json

python3 -m clusterscope verify  bundles/<run>
python3 -m clusterscope compare bundles/<reference> bundles/<candidate>

make test         # python3 -m unittest discover -s tests
```

The memory-pressure example is expected to end in verdict FAIL: its p99 limit is set so that
the fault breaks it. Host metrics and the memory fault need Linux.

Exit codes: `0` success, `1` regression, failed run, failed cleanup or failed verification,
`2` invalid or refused, `130` aborted. A threshold FAIL is a finding, so `run` still exits `0`.

## Scenario format

```yaml
scenario: memory-pressure     # becomes the bundle name
cluster:
  mode: simulate              # local-lab | attach | simulate
  nodes: 3
  version: "2024.2"           # optional; must be quoted
  hosts: [10.0.0.1:5433]      # for local-lab and attach; never credentials
  user: yugabyte              # real SQL user (or CLUSTERSCOPE_PG_USER / profile)
  database: yugabyte          # optional
  profile: profiles/lab.json  # optional connection profile; no passwords in it
  allow_writes: true          # required for insert/update workloads
  sslmode: prefer             # disable | prefer | require | verify-ca | verify-full
  sslrootcert: certs/ca.pem   # verify modes only: trusted CA(s), PEM; relative to this file
workload:
  type: ysql-insert           # see `catalog`
  engine: auto                # auto | ysql | tcp-probe | simulate
  connections: 24
  duration: 10m               # whole run; whole seconds: 30s, 10m, 1m30s
  ramp: 30s                   # optional; excluded from results
  seed: 42                    # optional; simulation only
fault:                        # optional section
  type: memory-pressure       # memory-pressure | storage-sync | node-stop
  target_node: 2
  start_after: 2m
  duration: 5m
  allocate_percent: 60        # memory-pressure: share of *available* memory, 80 at most
  max_mb: 128                 # memory-pressure: optional absolute limit
  # size_mb: 64               # storage-sync: scratch file size, 1024 at most
  # stop_command: "..."       # node-stop: declare both commands, or neither
  # start_command: "..."
capture:
  snapshots: [before, during, after]   # or true / false
  host_metrics: true                   # or a list from: cpu, memory, disk, pressure
  stack_sampling: false
thresholds:                   # checked over the whole run except the ramp
  p99_latency_ms: 25
  error_rate_percent: 1.0
```

The parser accepts a YAML subset: nested maps, lists of scalars, quotes and comments.
Everything else is an error.

| `cluster.mode` | What a run does |
|---|---|
| `simulate`, or any mode with `--simulate` | Simulated client and snapshots. **Faults are still real.** |
| `local-lab` / `attach`, engine `ysql` or auto with a user/profile | Real SQL; host metrics count as database evidence only for local-lab or loopback attach |
| `local-lab` / `attach`, engine `tcp-probe` | TCP connect timing only; thresholds stay inconclusive |
| `local-lab` / `attach`, auto with hosts but no user | Refuses rather than silently downgrading to TCP |
| no reachable SQL/TCP target | Refuses to run |

## Evidence bundle

```
manifest.json     scenario, versions, phase timeline, simulated flag, SHA-256 checksums
report.html       self-contained; works offline
analysis.json     verdict, thresholds, ranked diagnosis
fault.json        what the fault did, and whether it was cleaned up
client/           latency.csv, latency.json, histogram.json,
                  summary.json (incl. distinct SQL errors: SQLSTATE, message, count)
snapshots/        before/ during/ after/ cluster.json
host/             metrics.json, metrics.csv, optional wait-channels.json
evidence/         evidence.sqlite, CSV tables, DBEAVER.md, queries.sql
```

Open a copy of `evidence/evidence.sqlite` in DBeaver as a SQLite connection; see
`evidence/DBEAVER.md` in the bundle. Tables cover the run, phases, per-second samples,
thresholds, diagnosis, snapshots and host metrics.

Checksums detect accidental or casual changes. The manifest is not signed, so they do not
prove who wrote it.

## Diagnosis

Six rules: CPU saturation, memory pressure, WAL/fsync latency, tablet hotspot, connection
overhead and hot query. A rule fires only when all its signals align. Missing or conflicting
data makes it *inconclusive*. Each signal cites a bundle file and JSON pointer. Confidence is
a fixed heuristic score for ranking, not a probability. A threshold never passes if the run
was cut short, its declared fault did not execute, or no SQL was run.

No rule models availability loss (a down node or database). The overall error rate is
attempt-weighted and p99 counts successes only, so a short outage can still PASS. See the
[crash incident](docs/incidents/postgres-crash-restart.md). Check the per-phase numbers.

In simulate mode the model generates the signals that the rules then read. That demonstrates
the pipeline; it is not a finding.

## Safety

- Every fault needs `--i-understand-this-is-a-lab`, including in simulate mode.
- Fixed caps: 80% of available memory, 15 minute faults, 1 GB scratch file, one target node.
- Faults run in a child process with its own deadline, which dies with its parent. The memory
  fault keeps 10% of memory free and volunteers as the OOM killer's first victim.
- Ctrl-C, SIGTERM, SIGHUP and internal errors all end the fault and seal a partial bundle.
- `node-stop` runs only your commands, without a shell. Without commands it records "not
  executed". If the start command fails, the run says so and exits 1.
- Command text and output are never stored, and hosts with embedded credentials are rejected.
- TLS follows libpq's `sslmode`. `prefer` and `require` encrypt but do not check who the server
  is. `verify-ca` checks the certificate chain against `sslrootcert` (or, without it, the system
  trust store); `verify-full` also checks the host name, so use it before sending a password
  over an untrusted network. Verification happens before authentication, and the manifest's
  `connection` records `sslmode`, `tls` and `tls_verified`. `validate` says which applies.
- Database passwords come only from `CLUSTERSCOPE_PG_PASSWORD`; profiles, scenarios, bundles,
  reports and logs never store them. Write workloads require `cluster.allow_writes: true` and
  use only the `clusterscope_probe` table.

`kill -9` on ClusterScope itself still ends the memory and storage faults, but **a node
stopped by `node-stop` stays stopped**.

## Architecture

| Module | Role | Idea inspired by |
|---|---|---|
| `scenario`, `miniyaml`, `catalog` | Scenario parsing, validation, caps | vagrant-yugabyte (declared labs) |
| `orchestrator` | Lifecycle, signals, sealing | |
| `workload`, `pgwire` | Simulated, TCP probe and real SQL engines | ysql-bench, ybio, connection-profiler |
| `evidence`, `profiles` | SQLite/CSV evidence and DBeaver profile exchange | |
| `faults`, `fault_worker` | Fault injection | eatmemory-rust, benchmark (storage sync) |
| `collectors` | Host metrics, wait channels | nodetop, dsar, ybstacksampler, linux_perf_probe_tserver |
| `snapshots` | Cluster state before, during, after | yb_stats, ybtop, yb_overview |
| `analyzer`, `report`, `bundle`, `compare` | Diagnosis and evidence | yb_stats (snapshot differences) |

## Limits

- **Built-in SQL client, not psycopg/JDBC.** The stdlib wire client supports trust, cleartext,
  MD5 and SCRAM-SHA-256 auth, TLS (`prefer`/`require` unverified, `verify-ca`/`verify-full`
  verified), and the simple query protocol. It does not support prepared statements, COPY,
  binary results, channel binding, GSSAPI, client certificates or certificate revocation lists.
  TLS 1.2 is the minimum. DBeaver profile import does not carry SSL settings; set `sslmode` and
  `sslrootcert` in the scenario. The simulation model is illustrative and not calibrated.
- **DBeaver is an interoperability target, not a dependency.** Profile import/export covers the
  verified `data-sources.json` subset for PostgreSQL/YugabyteDB and omits passwords. A DBeaver
  plugin is deferred until ClusterScope has real users; see `docs/roadmap.md`.
- **JDBC sidecar is design-only.** It is gated on real multi-database/JDBC-specific demand;
  see `docs/jdbc-sidecar.md`.
- **Minimal lab provisioning.** `scripts/local-pg.sh` and `docker-compose.yml` start a
  single PostgreSQL 16 node for the quickstart. Otherwise `local-lab` expects a cluster that
  is already running. Nothing provisions YugabyteDB.
- **Faults act on the ClusterScope host.** `target_node` is a label, except for whatever your
  own `node-stop` commands do.
- **Attached snapshots** use yb-master's `/api/v1/tablet-servers` on port 7000. This has not
  been tested against a live cluster, and gives no node CPU, memory, session or statement data.
- **Stack sampling** records kernel wait channels of local database threads, not full stacks.
- **Python instead of Rust.** The spec prefers Rust. The v1 build environment had no Rust
  toolchain and no package installs, so v1 uses only the Python standard library. The cost is
  that it would not suit high-rate load generation, which v1 does not do. The bundle format is
  plain JSON and CSV, so a Rust engine can replace the workload layer later.

## Credits

The concept comes from [Frits Hoogland](https://github.com/fritshoogland-yugabyte)'s public
YugabyteDB tooling. No upstream code was copied; see [NOTICE](NOTICE). ClusterScope is not
affiliated with or endorsed by Frits Hoogland or Yugabyte.
