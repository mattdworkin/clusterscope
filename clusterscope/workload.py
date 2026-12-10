"""Client-side engines.

SimulatedEngine is a model: it contacts nothing, and labels everything it emits.
TcpProbeEngine measures real TCP connect time. It runs no SQL and never claims to.
YsqlEngine executes real PostgreSQL/YSQL statements via the stdlib wire client.
"""

import math
import os
import random
import socket
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .catalog import WRITE_WORKLOADS
from .pgwire import PgConnection, PgError, tls_context
from .scenario import parse_host

SIMULATED, TCP_PROBE, YSQL = "simulated", "tcp-probe", "ysql"
OPERATION_BY_WORKLOAD = {"ysql-insert": "insert", "ysql-update": "update",
                         "ysql-point-select": "point-select",
                         "connection-churn": "connect-select"}


class Histogram:
    """Log-bucketed latency histogram; quantiles are accurate to about 5%."""

    FLOOR_MS, GROWTH = 0.01, 1.05

    def __init__(self):
        self.counts = {}
        self.total = 0

    def add(self, ms, weight=1):
        index = max(0, math.floor(math.log(max(ms, self.FLOOR_MS) / self.FLOOR_MS)
                                  / math.log(self.GROWTH)))
        self.counts[index] = self.counts.get(index, 0) + weight
        self.total += weight

    def quantile(self, q):
        if not self.total:
            return None
        seen = 0
        for index in sorted(self.counts):
            seen += self.counts[index]
            if seen >= q * self.total:
                break
        return round(self.FLOOR_MS * self.GROWTH ** (index + 0.5), 3)

    def to_list(self):
        return [{"from_ms": round(self.FLOOR_MS * self.GROWTH ** i, 4),
                 "to_ms": round(self.FLOOR_MS * self.GROWTH ** (i + 1), 4),
                 "count": round(self.counts[i], 2)} for i in sorted(self.counts)]


def percentile(ordered, q):
    """Nearest-rank percentile of an already sorted list."""
    if not ordered:
        return None
    return round(ordered[max(0, math.ceil(q * len(ordered)) - 1)], 3)


def operation_stats(attempts, errors, latencies):
    ordered = sorted(latencies)
    successes = attempts - errors
    return {
        "attempts": attempts, "errors": errors, "throughput": successes,
        "error_rate_percent": round(100 * errors / attempts, 4) if attempts else None,
        "mean_ms": round(sum(ordered) / len(ordered), 3) if ordered else None,
        "p50_ms": percentile(ordered, 0.50),
        "p95_ms": percentile(ordered, 0.95),
        "p99_ms": percentile(ordered, 0.99),
    }


class _Engine:
    source = None
    statement = None  # what was really executed, for engines that run SQL
    database = None   # facts about the real server, likewise

    def __init__(self, scenario):
        self.scenario = scenario
        self.workload = scenario["workload"]
        self.histograms = {}

    def connections_at(self, t):
        total, ramp = self.workload["connections"], self.workload["ramp"]
        return total if t >= ramp else max(1, total * (t + 1) // (ramp + 1))

    def _record(self, t, phase, latencies, attempts, errors, **extra):
        successes = attempts - errors
        if latencies and successes:
            histogram = self.histograms.setdefault(phase, Histogram())
            for ms in latencies:
                histogram.add(ms, successes / len(latencies))
        latencies = sorted(latencies) if successes else []
        extra.setdefault("operations", {})
        return {
            "t": t, "phase": phase, "source": self.source,
            "connections": self.connections_at(t),
            "attempts": attempts, "errors": errors, "throughput": successes,
            "mean_ms": round(sum(latencies) / len(latencies), 3) if latencies else None,
            "p50_ms": percentile(latencies, 0.50),
            "p95_ms": percentile(latencies, 0.95),
            "p99_ms": percentile(latencies, 0.99),
            **extra,
        }

    def errors(self):
        """Distinct error messages with counts, where the engine can tell."""
        return []

    def close(self):
        pass


class SimulatedEngine(_Engine):
    """Closed-loop model; a fault slows the share of requests hitting the target node."""

    source = SIMULATED
    BASE_MS = {"ysql-insert": 4.0, "ysql-update": 5.0,
               "ysql-point-select": 1.5, "connection-churn": 3.0}
    CONNECT_MS = 18.0
    NODE_CAPACITY = 4000  # modelled operations per second per node
    DRAWS = 400
    RECOVERY_DECAY = 0.5  # residual fault effect retained each second

    def __init__(self, scenario):
        super().__init__(scenario)
        self.random = random.Random(self.workload["seed"])
        self.fault = scenario["fault"]
        self.nodes = scenario["cluster"]["nodes"]
        self.intensity = 0.0
        self.last = None

    def slowdown(self):
        """(latency multiplier, error probability) for requests to the target node."""
        if not self.fault or self.intensity < 0.001:
            return 1.0, 0.0
        kind = self.fault["type"]
        if kind == "memory-pressure":
            severity = self.fault["allocate_percent"] / 80
            extra, errors = 8 * severity, 0.02 * severity
        elif kind == "storage-sync":
            extra, errors = (5.0 if self.workload["type"] in WRITE_WORKLOADS else 0.2), 0.0
        else:
            extra, errors = 4.0, 0.3
        return 1 + extra * self.intensity, errors * self.intensity

    def sample(self, t, phase, fault_active):
        self.intensity = 1.0 if fault_active else self.intensity * self.RECOVERY_DECAY
        multiplier, error_rate = self.slowdown()
        rng, base = self.random, self.BASE_MS[self.workload["type"]]
        churn = self.workload["type"] == "connection-churn"
        latencies, connects = [], []
        for _ in range(self.DRAWS):
            factor = multiplier if rng.random() < 1 / self.nodes else 1.0
            connect = self.CONNECT_MS * rng.lognormvariate(0, 0.3) * factor if churn else 0.0
            connects.append(connect)
            latencies.append(connect + base * rng.lognormvariate(0, 0.35) * factor)
        mean = sum(latencies) / len(latencies)
        attempts = max(1, round(min(self.connections_at(t) * 1000 / mean,
                                    self.nodes * self.NODE_CAPACITY)))
        errors = min(attempts, round(attempts * error_rate / self.nodes * rng.uniform(0.8, 1.2)))
        self.last = self._record(
            t, phase, latencies, attempts, errors,
            connect_ms=round(sum(connects) / len(connects), 3),
            connect_share=round(sum(connects) / sum(latencies), 4),
            operations={OPERATION_BY_WORKLOAD[self.workload["type"]]:
                        operation_stats(attempts, errors, latencies)})
        return self.last

    def cluster_state(self):
        """Modelled cluster snapshot, consistent with the latest sample."""
        last = self.last or {"throughput": 0, "mean_ms": None, "connections": 0}
        kind = self.fault["type"] if self.fault else None
        strength, wobble = self.intensity, self.random.uniform
        stopped = kind == "node-stop" and strength == 1.0
        alive = max(1, self.nodes - stopped)
        nodes = []
        for number in range(1, self.nodes + 1):
            target = bool(self.fault) and number == self.fault["target_node"]
            memory, cpu, fsync = 55 + wobble(-2, 2), 42 + wobble(-3, 3), 1.5 + wobble(-.2, .2)
            if target and kind == "memory-pressure":
                memory = min(97, memory + self.fault["allocate_percent"] * 0.5 * strength)
                cpu += 8 * strength
            if target and kind == "storage-sync":
                fsync += 12 * strength
            up = not (target and stopped)
            nodes.append({
                "name": f"node-{number}", "alive": up,
                "cpu_percent": round(cpu, 1) if up else None,
                "memory_used_percent": round(memory, 1) if up else None,
                "fsync_avg_ms": round(fsync, 2) if up else None,
                "tablet_leaders": round(24 / alive) if up else 0,
                "ops_per_sec": round(last["throughput"] / alive) if up else 0,
            })
        mean = last["mean_ms"]
        statements = []
        if mean:
            # The modelled fault slows all statements alike, so none is singled out.
            for label, factor, calls in (("workload statement", 1.0, last["throughput"]),
                                         ("catalog lookup", 0.4, last["throughput"] // 10)):
                statements.append({"query": label, "calls_per_sec": calls,
                                   "mean_ms": round(mean * factor, 3),
                                   "total_ms": round(mean * factor * calls, 1)})
        return {"nodes": nodes, "sessions": {"total": last["connections"]},
                "statements": statements}


class TcpProbeEngine(_Engine):
    """Real TCP connect timing against the declared hosts; no SQL is executed."""

    source = TCP_PROBE
    MAX_PROBES, TIMEOUT = 16, 0.7

    def __init__(self, scenario):
        super().__init__(scenario)
        self.pool = ThreadPoolExecutor(self.MAX_PROBES, thread_name_prefix="probe")
        self.addresses = []
        for host in scenario["cluster"]["hosts"]:
            name, port = parse_host(host)
            try:  # Resolve once, so DNS time is not counted as connect time.
                info = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)[0]
                self.addresses.append((host, info[4][:2]))
            except OSError:
                self.addresses.append((host, None))

    def _probe(self, address):
        if address is None:
            return None
        start = time.perf_counter()
        try:
            socket.create_connection(address, self.TIMEOUT).close()
        except OSError:
            return None
        return (time.perf_counter() - start) * 1000

    def reachable(self):
        return any(r is not None for r in self.pool.map(self._probe, [a for _, a in self.addresses]))

    def sample(self, t, phase, fault_active):
        count = max(len(self.addresses), min(self.connections_at(t), self.MAX_PROBES))
        # Never exceed the pool, or the time spent queueing would delay the next tick.
        count = min(count, self.MAX_PROBES)
        targets = [self.addresses[(t + i) % len(self.addresses)][1] for i in range(count)]
        results = list(self.pool.map(self._probe, targets))
        latencies = [ms for ms in results if ms is not None]
        sample = self._record(
            t, phase, latencies, count, count - len(latencies),
            connect_ms=None, connect_share=None,
            operations={"tcp-connect": operation_stats(
                count, count - len(latencies), latencies)})
        sample["connections"] = count
        sample["connect_ms"] = sample["mean_ms"]
        return sample

    def close(self):
        self.pool.shutdown(wait=True)


class YsqlEngine(_Engine):
    """Real SQL in a closed loop, timed around each client round trip.

    Worker threads run continuously, so a hung server can never delay the run's
    clock or prolong a fault. Operations count in the second they complete.
    """

    source = YSQL
    TABLE, KEYS = "clusterscope_probe", 1000
    TIMEOUT, SETUP_TIMEOUT = 5.0, 30.0
    WINDOW = 0.95     # seconds of each one-second tick spent collecting results
    BACKOFF = 0.2     # after an error, so that a failing server is not hammered
    MAX_ERROR_KINDS = 20
    PAYLOAD = "x" * 100

    def __init__(self, scenario, profile=None, environ=None):
        super().__init__(scenario)
        cluster, profile = scenario["cluster"], profile or {}
        environ = os.environ if environ is None else environ
        self.kind = self.workload["type"]
        self.writes = bool(cluster.get("allow_writes"))
        if self.kind in WRITE_WORKLOADS and not self.writes:
            raise ValueError(f"{self.kind} needs cluster.allow_writes: true, as it "
                             "writes to the clusterscope_probe table")
        self.targets = [parse_host(h) for h in cluster.get("hosts", [])]
        if not self.targets and profile.get("host"):
            self.targets = [(profile["host"], profile["port"])]
        if not self.targets:
            raise ValueError("real SQL needs cluster.hosts or a connection profile with a host")
        user = environ.get("CLUSTERSCOPE_PG_USER") or cluster.get("user") or profile.get("user")
        if not user:
            raise ValueError("real SQL needs a user: set CLUSTERSCOPE_PG_USER, "
                             "cluster.user, or a profile with a user")
        database = (environ.get("CLUSTERSCOPE_PG_DATABASE") or cluster.get("database")
                    or profile.get("database"))
        sslmode, rootcert = cluster.get("sslmode", "prefer"), cluster.get("sslrootcert")
        if sslmode != "disable":
            tls_context(sslmode, rootcert)  # an unusable CA file fails here, before the run
        self.options = {"user": user, "database": database,
                        "password": environ.get("CLUSTERSCOPE_PG_PASSWORD"),
                        "sslmode": sslmode, "sslrootcert": rootcert}
        # verify-full checks the declared name, also after targets are resolved to addresses.
        self.names = {}
        self.target_summary = {"endpoints": [f"{h}:{p}" for h, p in self.targets],
                               "user": user, "database": database,
                               "profile": profile.get("name"), "allow_writes": self.writes,
                               "sslmode": sslmode, "sslrootcert": rootcert}
        self.probe_table = False
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.threads, self.active, self.drained, self.crash = [], 0, None, None
        self.results, self.failed = [], 0
        self.error_counts = Counter()

    # Preparation

    def prepare(self):
        """Open a session on each host and set up, or raise PgError before anything is run."""
        session, problems = None, []
        try:
            for i, (host, port) in enumerate(self.targets):
                try:
                    made = self._connect((host, port))
                except PgError as exc:
                    problems.append(f"{host}:{port}: {exc}")
                    continue
                # Resolve once, so DNS time is not counted as connect time.
                self.targets[i] = (made.sock.getpeername()[0], port)
                self.names[self.targets[i]] = host
                if session is None:
                    session = made
                else:
                    made.close()
            if session is None:
                raise PgError("no declared host accepted a SQL session; nothing was run: "
                              + "; ".join(problems))
            self._set_up(session)
            self.database = {"server_version": session.parameters.get("server_version"),
                             "tls": session.encrypted, "tls_verified": session.verified,
                             "hosts_refused": problems}
            self.target_summary.update(statement=self.statement, **self.database)
        finally:
            if session:
                session.close()

    def _connect(self, target):
        return PgConnection(*target, **self.options, server_hostname=self.names.get(target),
                            connect_timeout=self.TIMEOUT,
                            query_timeout=self.TIMEOUT + 1)  # the server's own timeout goes first

    def _session(self, target):
        session = self._connect(target)
        try:
            session.query(f"SET statement_timeout = {int(self.TIMEOUT * 1000)}")
            if not self.writes:
                session.query("SET default_transaction_read_only = on")
        except BaseException:
            session.close()
            raise
        return session

    def _set_up(self, session):
        table = self.TABLE

        def query(sql):
            return session.query(sql, self.SETUP_TIMEOUT)

        if self.kind == "connection-churn":
            self.statement = "connect, SELECT 1, disconnect"
            return
        if self.writes:
            query(f"CREATE TABLE IF NOT EXISTS {table} "
                  "(id bigint PRIMARY KEY, payload text, counter bigint NOT NULL DEFAULT 0)")
        elif query(f"SELECT to_regclass('{table}')").rows == [(None,)]:
            self.statement = (f"SELECT 1 (no table was read, as {table} does not exist; "
                              "this is not a primary-key lookup)")
            return
        try:  # An unrelated table could have the same name; do not write to that.
            query(f"SELECT id, payload, counter FROM {table} LIMIT 0")
        except PgError as exc:
            raise PgError(f"cannot use the existing table {table}: {exc}") from None
        self.probe_table = True
        if self.writes:
            query(f"INSERT INTO {table} (id, payload) SELECT n, '{self.PAYLOAD}' "
                  f"FROM generate_series(1, {self.KEYS}) AS n ON CONFLICT (id) DO NOTHING")
        self.statement = {
            "ysql-insert": f"INSERT of one row into {table}",
            "ysql-update": f"UPDATE of one row in {table} by primary key",
            "ysql-point-select": f"SELECT of one row from {table} by primary key",
        }[self.kind]
        if not self.writes:
            seeded = query(f"SELECT id FROM {table} WHERE id IN (1, {self.KEYS})").rows
            if len(seeded) != 2:
                self.statement += " (its seed rows are missing, so lookups may find nothing)"

    # Execution

    def _execute(self, session):
        table, key = self.TABLE, random.randint(1, self.KEYS)
        if self.kind == "ysql-insert":
            # Random keys above the seeded range do not collide in practice.
            key = random.randrange(self.KEYS + 1, 2**62)
            session.query(f"INSERT INTO {table} (id, payload) VALUES ({key}, '{self.PAYLOAD}')")
        elif self.kind == "ysql-update":
            tag = session.query(f"UPDATE {table} SET counter = counter + 1 WHERE id = {key}").tag
            if tag != "UPDATE 1":
                raise PgError(f"the update changed no row ({tag})")
        elif self.probe_table:
            session.query(f"SELECT payload FROM {table} WHERE id = {key}")
        else:
            session.query("SELECT 1")

    def _churn(self, target):
        """Connect, query, disconnect -> milliseconds spent connecting."""
        start = time.perf_counter()
        with self._connect(target) as session:
            connected = time.perf_counter()
            session.query("SELECT 1")
        return (connected - start) * 1000

    def _work(self, index):
        target, session = self.targets[index % len(self.targets)], None
        try:
            while not self.stop.is_set():
                if index >= self.active:
                    self.stop.wait(0.05)
                    continue
                try:
                    connect = 0.0
                    if self.kind == "connection-churn":
                        start = time.perf_counter()
                        connect = self._churn(target)
                    else:
                        session = session or self._session(target)
                        start = time.perf_counter()
                        self._execute(session)
                    took = (time.perf_counter() - start) * 1000
                except PgError as exc:
                    self._count_error(exc)
                    if session and session.closed:
                        session = None
                    self.stop.wait(self.BACKOFF)
                else:
                    with self.lock:
                        self.results.append((took, connect))
        except Exception as exc:  # a bug in ClusterScope: sample() fails the run with it
            self.crash = exc
        finally:
            if session:
                session.close()

    def _count_error(self, exc):
        with self.lock:
            self.failed += 1
            kind = (exc.sqlstate, exc.message)
            if kind not in self.error_counts and len(self.error_counts) >= self.MAX_ERROR_KINDS:
                kind = (None, "other errors")
            self.error_counts[kind] += 1

    def errors(self):
        with self.lock:
            return [{"sqlstate": state, "message": message, "count": count}
                    for (state, message), count in self.error_counts.most_common()]

    def sample(self, t, phase, fault_active):
        begun = time.monotonic()
        if self.drained is None:
            self.drained = begun
        self.active = self.connections_at(t)
        while len(self.threads) < self.active:
            thread = threading.Thread(target=self._work, args=(len(self.threads),), daemon=True,
                                      name="ysql")
            thread.start()
            self.threads.append(thread)
        self.stop.wait(self.WINDOW)
        if self.crash:
            raise self.crash
        with self.lock:
            results, self.results = self.results, []
            failed, self.failed = self.failed, 0
        now = time.monotonic()
        elapsed, self.drained = now - self.drained, now
        took, connects = [r[0] for r in results], [r[1] for r in results]
        operation = OPERATION_BY_WORKLOAD[self.kind]
        return self._record(
            t, phase, took, len(took) + failed, failed,
            throughput=round(len(took) / elapsed, 2),
            connect_ms=round(sum(connects) / len(connects), 3) if connects else None,
            connect_share=round(sum(connects) / sum(took), 4) if took else None,
            operations={operation: operation_stats(len(took) + failed, failed, took)})

    def close(self):
        self.stop.set()
        deadline = time.monotonic() + self.TIMEOUT + 2
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))


def summarize(samples, histograms):
    """Per-phase and overall statistics. 'overall' excludes the ramp."""

    def stats(rows, hists):
        merged = Histogram()
        for hist in hists:
            for index, count in hist.counts.items():
                merged.counts[index] = merged.counts.get(index, 0) + count
                merged.total += count
        attempts, errors = sum(r["attempts"] for r in rows), sum(r["errors"] for r in rows)
        shares = [r["connect_share"] for r in rows if r["connect_share"] is not None]
        operations = {}
        for row in rows:
            for name, stats in (row.get("operations") or {}).items():
                total = operations.setdefault(name, {"attempts": 0, "errors": 0,
                                                     "throughput": 0})
                for key in total:
                    total[key] += stats.get(key, 0)
        for stats in operations.values():
            stats["throughput"] = round(stats["throughput"] / len(rows), 2) if rows else 0
            stats["error_rate_percent"] = (
                round(100 * stats["errors"] / stats["attempts"], 4)
                if stats["attempts"] else None)
        return {
            "seconds": len(rows), "attempts": attempts, "errors": errors,
            "throughput": round(sum(r["throughput"] for r in rows) / len(rows), 2),
            "error_rate_percent": round(100 * errors / attempts, 4) if attempts else None,
            "p50_ms": merged.quantile(0.50), "p95_ms": merged.quantile(0.95),
            "p99_ms": merged.quantile(0.99),
            "connect_share": round(sum(shares) / len(shares), 4) if shares else None,
            "operations": operations,
        }

    phases = {}
    for phase in ("ramp", "baseline", "perturb", "recover"):
        rows = [s for s in samples if s["phase"] == phase]
        if rows:
            phases[phase] = stats(rows, [histograms[phase]] if phase in histograms else [])
    steady = [s for s in samples if s["phase"] != "ramp"]
    overall = stats(steady, [h for p, h in histograms.items() if p != "ramp"]) if steady else None
    return {"phases": phases, "overall": overall}
