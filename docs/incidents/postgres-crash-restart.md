# Incident: the database crashed mid-write and came back, but the verdict said PASS

**Engine: PostgreSQL 16.16, single node, local. Not YugabyteDB.** Every number below comes
from a real run on 2026-12-11. Nothing in it is simulated (`"simulated": false`,
`"data_source": "ysql"` in the manifest). The run's evidence bundle is committed next to this
file: [`postgres-crash-restart/bundle-20261211T100402Z/`](postgres-crash-restart/bundle-20261211T100402Z/).
It passes `python3 -m clusterscope verify`.

## The story

The incident is a common one. A write-heavy service sees a burst of failed requests. The
database host's logs say PostgreSQL was killed and came back through crash recovery. On-call
asks three questions:

1. How long were writes actually unavailable, as the clients saw it?
2. What exactly did the clients get back? Connection refused, a shutdown error, or
   "starting up"?
3. Would our latency and error-rate alerting have caught it?

Production can't answer these after the fact. The application logs are sampled, and
`pg_stat_statements` only counts statements that ran. So we reproduce the incident on purpose.

## The scenario

[`examples/postgres-crash-restart.yaml`](../../examples/postgres-crash-restart.yaml), run with
`make incident`:

| | |
|---|---|
| Database | PostgreSQL 16.16 (Ubuntu 24.04 package), `scripts/local-pg.sh`, 127.0.0.1:5433, SCRAM auth, no TLS |
| Workload | `ysql-insert`: single-row `INSERT`s into `clusterscope_probe`, 4 persistent connections, real SQL via the built-in wire client |
| Timeline | 90 s run: 5 s ramp, baseline to t=30 s, fault t=30–45 s, recovery to t=90 s |
| Fault | `node-stop`: at t=30 `scripts/local-pg.sh crash` (`pg_ctl -m immediate`, so the postmaster SIGQUITs every backend and skips the shutdown checkpoint). At t=45 `scripts/local-pg.sh start` (`pg_ctl start -w`, so WAL crash recovery runs) |
| Thresholds | p99 ≤ 50 ms, error rate ≤ 1 % |

## What the bundle shows

Console output, verbatim:

```
Run: completed
Verdict: PASS
  p99_latency_ms: 1.806 (limit 50) pass
  error_rate_percent: 0.0531 (limit 1.0) pass
Diagnosis: Inconclusive: no rule fired, and data was missing or conflicting for: Tablet hotspot / imbalance, Hot query.
Fault: completed; cleaned up: yes
Bundle: bundles/postgres-crash-restart-20261211T100402Z
```

Per phase (`client/summary.json`):

| Phase | Seconds | Attempts | Errors | Successes/s | Error % | p50 ms | p99 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| baseline | 25 | 214,054 | 0 | 8,562 | 0.00 | 0.233 | 1.991 |
| perturb (crash) | 15 | 948 | 300 | 43 | **31.65** | 0.182 | 6.742 |
| recover | 45 | 387,325 | 20 | 8,608 | 0.005 | 0.222 | 1.720 |
| **overall** (excl. ramp) | 85 | 602,327 | 320 | 7,083 | **0.0531** | 0.222 | **1.806** |

![Throughput, real SQL](../images/crash-restart-throughput.svg)
![Errors per second, real SQL](../images/crash-restart-errors.svg)

*These charts are the bundle's own `report.html` charts, exported with `scripts/report-svg.py`.*

Per second (`client/latency.json`), the bundle records **15 consecutive seconds with zero
successful inserts**, from t=31 to t=45. During them each of the 4 workers retried every
0.2 s, which gives 20 failed attempts per second. Writes were back at t=46, at 6,932 per
second.

The client saw these errors (`client/summary.json` → `errors`, also in the report):

| SQLSTATE | Message | Count |
|---|---|---:|
| – | cannot connect: Connection refused | 296 |
| 57P03 | the database system is not yet accepting connections | 16 |
| 57P03 | the database system is starting up | 4 |
| – | connection failed: Connection reset by peer | 3 |
| – | the server closed the connection | 1 |

The server's side is in an excerpt of the PostgreSQL log for the same window,
[`postgres-crash-restart/postgres-server.log`](postgres-crash-restart/postgres-server.log):

```
10:04:32.956 LOG:  received immediate shutdown request
10:04:32.975 LOG:  database system is shut down
10:04:47.967 LOG:  starting PostgreSQL 16.16 ...
10:04:48.026 LOG:  database system was not properly shut down; automatic recovery in progress
10:04:48.028 LOG:  redo starts at 0/E7B7640
10:04:48.726 LOG:  redo done at 0/14104980 system usage: CPU: user: 0.48 s, system: 0.20 s, elapsed: 0.69 s
10:04:48.841 LOG:  checkpoint complete: wrote 8411 buffers (51.3%); ...
10:04:48.850 LOG:  database system is ready to accept connections
```

## What it found

1. **Client-visible write outage: about 15.9 s.** The server log puts it at
   32.975 → 48.850, which is 15.875 s. The bundle counts 15 whole seconds with zero
   successes. Crash recovery itself was short: 0.94 s from the start command to "ready",
   0.69 s of it WAL redo over ~94 MB. Almost all of the outage was the time the database
   was simply down.
2. **Clients first get refused connections, then 57P03.** During crash recovery PostgreSQL
   accepts the TCP connection and answers with SQLSTATE 57P03. A retry policy that treats
   57P03 as fatal will fail requests it could have retried after about a second.
3. **The threshold verdict missed the outage. This is a ClusterScope limitation.** The
   overall error rate is attempt-weighted. A healthy second has about 8,600 attempts and a
   dead second has 20, so 15 dead seconds of 85 (17.6 % of the steady window) show up as a
   0.0531 % error rate. p99 counts successful operations only, so the outage cannot raise it.
   The per-phase numbers do show the outage (31.65 % errors and 43 successes/s in the fault
   window), as do the charts and the per-second samples. The PASS verdict does not.
4. **No diagnosis rule fired, and none should have.** ClusterScope's six rules cover CPU,
   memory, WAL/fsync, tablet hotspot, connection overhead and hot query. None of them models
   availability loss. CPU, memory, WAL/fsync and connection overhead did not fire. Host CPU
   *fell* from 47 % to 13 % during the crash, and write await went from 3.5 to 3.0 ms.
   Tablet hotspot and hot query are inconclusive, because a single PostgreSQL node has no
   yb-master API and ClusterScope has no statement snapshots for it.
5. **"Recovery: 1 s" is a latency measure, not an availability measure.** It counts from the
   end of the fault window (when the start command ran) until p99 is within 1.25× baseline for
   2 seconds.

An earlier run of the same scenario, 7 minutes before, was also real and also ended PASS
(overall error rate 0.1798 %, p99 47.46 ms). The host was busier then, with baseline p99
16.2 ms, and there was more WAL to replay: redo took 4.88 s over ~172 MB, and "ready" came
6.24 s after the start command. The client-visible outage was 21.1 s by the server log and 20
zero-success seconds in that bundle. Its bundle is not committed, because it predates the
change that records error classes. Crash-recovery time grows with the WAL written since the
last checkpoint, which is the knob (`checkpoint_timeout`, `max_wal_size`) to look at.

## Real vs not

| Real | Not real, or not representative |
|---|---|
| PostgreSQL 16.16 server process, SCRAM auth, real `INSERT`s over the wire protocol | It is **PostgreSQL, not YugabyteDB**: no Raft, no tablet-leader failover. On a single node, "node stop" is a total outage |
| The crash (`pg_ctl -m immediate`) and the WAL crash recovery | **fsync was a no-op on this machine.** The sandbox's root filesystem is an overlay mounted `fsync=volatile`, so commit latency and redo speed are better than on real disks. A storage-sync incident was not attempted for this reason |
| SQLSTATEs and messages, as the client received them | The host was shared with other workloads (CPU pressure 22–30 % "some" during the run), which affects tail latency |
| Host metrics from `/proc` on the database host | Cluster snapshots are unavailable (no yb-master), and `target_node: 1` is only a label |
| PostgreSQL server log excerpt | PostgreSQL ran from the Ubuntu package extracted without root (`dpkg -x`), because neither Docker nor sudo was available |

The memory-pressure fault could not be used here either. The host had only about 8–11 % of
its memory available, below the fault worker's safety floor of 10 % free, so the worker
declines to allocate. That is the safety cap working as intended.

## Reproduce it

```sh
make incident                # scripts/local-pg.sh up + the run above (needs PostgreSQL binaries)
python3 -m clusterscope verify docs/incidents/postgres-crash-restart/bundle-20261211T100402Z
```

Your outage length will differ with your disk, your WAL volume and your host.

## Follow-up

The obvious fix is an availability threshold, for example the longest run of zero-success
seconds, or a time-weighted error rate, so that the verdict fails on an outage like this one.
It is listed in [`docs/roadmap.md`](../roadmap.md) and is not implemented yet.
