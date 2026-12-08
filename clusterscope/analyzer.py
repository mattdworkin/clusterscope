"""Rule-based diagnosis and threshold checks over collected evidence.

Each rule has one primary signal and some corroborating ones. A signal is True,
False or None (no data):

    primary False                  -> not_fired
    primary True, all others True  -> fired
    anything else                  -> inconclusive (missing or conflicting data)

Every signal names the bundle file and JSON pointer its value came from.
"""

from .catalog import WRITE_WORKLOADS
from .workload import SIMULATED, TCP_PROBE, YSQL

DEGRADED_RATIO = 1.5
RECOVERED_RATIO = 1.25
SUMMARY = "client/summary.json"
HOST = "host/metrics.json"

SIMULATED_NOTICE = ("SIMULATED DATA: client latency and cluster snapshots come from a model, "
                    "not from a database. They say nothing about any real cluster.")
PROBE_NOTICE = ("TCP PROBE ONLY: latencies are real TCP connect times. No SQL was executed, "
                "so this is not a database workload result.")
YSQL_NOTICE = ("REAL SQL: latencies and errors come from PostgreSQL/YSQL statements "
              "executed by the built-in wire-protocol client. Snapshots and host metrics may still "
              "be unavailable or describe only the ClusterScope host.")


def notice(source):
    return {SIMULATED: SIMULATED_NOTICE, TCP_PROBE: PROBE_NOTICE, YSQL: YSQL_NOTICE}[source]


def ref(file, pointer, value):
    return {"file": file, "pointer": pointer, "value": value}


def signal(text, state, *evidence):
    return {"text": text, "state": state, "evidence": list(evidence)}


def rule(rule_id, title, primary, others=(), confidence=0.7, bonus=()):
    """`bonus` signals raise confidence when True, but never decide the outcome."""
    signals = [primary, *others]
    if primary["state"] is False:
        status, why = "not_fired", f"Not observed: {primary['text']}."
    elif any(s["state"] is None for s in signals):
        status = "inconclusive"
        why = "Missing data: " + "; ".join(s["text"] for s in signals if s["state"] is None) + "."
    elif all(s["state"] for s in signals):
        status, why = "fired", "Signals align: " + "; ".join(s["text"] for s in signals) + "."
    else:
        status = "inconclusive"
        why = (f"Conflicting: {primary['text']}, but not: "
               + "; ".join(s["text"] for s in signals if not s["state"]) + ".")
    if status == "fired":
        supporting = [s for s in bonus if s["state"]]
        confidence = round(min(0.95, confidence + 0.1 * len(supporting)), 2)
        signals += supporting
    return {"id": rule_id, "title": title, "status": status,
            "confidence": confidence if status == "fired" else None,
            "rationale": why, "signals": signals,
            "evidence": [e for s in signals for e in s["evidence"]]}


class Evidence:
    """Uniform access to what was collected. See orchestrator._evidence for the shape."""

    def __init__(self, data):
        self.workload = data["scenario"]["workload"]["type"]
        self.source, self.status = data["source"], data["status"]
        self.thresholds = data["scenario"]["thresholds"]
        self.client, self.samples = data["client"], data["samples"]
        self.fault = data["fault"]
        self.snapshots = data["snapshots"]
        # Host metrics describe the ClusterScope host. They are only evidence about
        # the database when it runs on that same host.
        self.host = data["host_summary"] if data["host_is_database"] else {}

    def phase(self, name, key):
        return (self.client["phases"].get(name) or {}).get(key)

    def nodes(self, when, key):
        """[(node index, value)] for live nodes that reported `key`."""
        snapshot = self.snapshots.get(when) or {}
        return [(i, n[key]) for i, n in enumerate(snapshot.get("nodes", []))
                if n.get("alive") is not False and n.get(key) is not None]

    def node_ref(self, when, index, key):
        return ref(f"snapshots/{when}/cluster.json", f"/nodes/{index}/{key}",
                   self.snapshots[when]["nodes"][index][key])

    def host_metric(self, phase, key):
        return (self.host.get(phase) or {}).get(key)

    def host_ref(self, phase, key):
        return ref(HOST, f"/summary/{phase}/{key}", self.host[phase][key])

    def degraded(self):
        text = f"client p99 rose at least {DEGRADED_RATIO}x from baseline to fault window"
        before, during = self.phase("baseline", "p99_ms"), self.phase("perturb", "p99_ms")
        if not before or not during:
            return signal(text, None)
        return signal(text, during >= DEGRADED_RATIO * before,
                      ref(SUMMARY, "/phases/baseline/p99_ms", before),
                      ref(SUMMARY, "/phases/perturb/p99_ms", during))

    def fault_ran(self, kind):
        return signal(f"a {kind} fault was executed during the run",
                      bool(self.fault and self.fault["type"] == kind and self.fault["executed"]),
                      ref("fault.json", "/executed", True))


def cpu_saturation(ev):
    text = "CPU use reached 85% during the fault window"
    nodes = ev.nodes("during", "cpu_percent")
    host = ev.host_metric("perturb", "cpu_percent")
    if nodes:
        index, value = max(nodes, key=lambda n: n[1])
        primary = signal(text, value >= 85, ev.node_ref("during", index, "cpu_percent"))
    elif host is not None:
        primary = signal(text, host >= 85, ev.host_ref("perturb", "cpu_percent"))
    else:
        primary = signal(text, None)
    return rule("cpu-saturation", "CPU saturation", primary, [ev.degraded()])


def memory_pressure(ev):
    text = "a node's memory use rose 15+ points, or passed 90% having been below it"
    before, states = dict(ev.nodes("before", "memory_used_percent")), []
    for index, during in ev.nodes("during", "memory_used_percent"):
        if index in before:
            rose = during - before[index]
            states.append((rose >= 15 or (during >= 90 > before[index]), rose, index))
    start = ev.host_metric("baseline", "memory_available_percent")
    during = ev.host_metric("perturb", "memory_available_percent")
    if states:
        hit, _, index = max(states)
        primary = signal(text, hit, ev.node_ref("before", index, "memory_used_percent"),
                         ev.node_ref("during", index, "memory_used_percent"))
    elif None not in (start, during):
        primary = signal("host available memory fell 15+ points, or below 10%",
                         start - during >= 15 or during < 10 <= start,
                         ev.host_ref("baseline", "memory_available_percent"),
                         ev.host_ref("perturb", "memory_available_percent"))
    else:
        primary = signal(text, None)
    return rule("memory-pressure", "Memory pressure", primary, [ev.degraded()],
                bonus=[ev.fault_ran("memory-pressure")])


def wal_fsync(ev):
    title = "WAL / fsync latency"
    if ev.workload not in WRITE_WORKLOADS:
        return rule("wal-fsync-latency", title,
                    signal(f"a write workload ran (this was {ev.workload})", False))
    text = "storage sync latency at least doubled, to 5 ms or more"
    before, found = dict(ev.nodes("before", "fsync_avg_ms")), []
    for index, during in ev.nodes("during", "fsync_avg_ms"):
        if index in before:
            found.append((during >= max(5, 2 * before[index]), during, index))
    start = ev.host_metric("baseline", "write_await_ms")
    during = ev.host_metric("perturb", "write_await_ms")
    if found:
        hit, _, index = max(found)
        primary = signal(text, hit, ev.node_ref("before", index, "fsync_avg_ms"),
                         ev.node_ref("during", index, "fsync_avg_ms"))
    elif None not in (start, during):
        primary = signal(text, during >= max(5, 2 * start),
                         ev.host_ref("baseline", "write_await_ms"),
                         ev.host_ref("perturb", "write_await_ms"))
    else:
        primary = signal(text, None)
    return rule("wal-fsync-latency", title, primary, [ev.degraded()],
                bonus=[ev.fault_ran("storage-sync")])


def tablet_hotspot(ev):
    when = "during" if ev.snapshots.get("during") else "before"

    def imbalance(key, label):
        text = f"one node has at least 1.5x the mean {label}"
        values = ev.nodes(when, key)
        mean = sum(v for _, v in values) / len(values) if values else 0
        if len(values) < 2 or not mean:
            return signal(text, None)
        index, top = max(values, key=lambda n: n[1])
        return signal(text, top >= 1.5 * mean, ev.node_ref(when, index, key))

    return rule("tablet-hotspot", "Tablet hotspot / imbalance",
                imbalance("ops_per_sec", "operations"),
                [imbalance("tablet_leaders", "tablet leaders")])


def connection_overhead(ev):
    share = (ev.client["overall"] or {}).get("connect_share")
    churn = signal("the workload reconnects for every operation", ev.workload == "connection-churn")
    text = "connecting took at least half of client latency"
    if share is None:
        return rule("connection-overhead", "Connection overhead", signal(text, None), [churn])
    return rule("connection-overhead", "Connection overhead",
                signal(text, share >= 0.5, ref(SUMMARY, "/overall/connect_share", share)),
                [churn], confidence=0.8)


def hot_query(ev):
    title, text = "Hot query", "one statement takes 60%+ of time and slowed 2x"
    before = {s["query"]: s["mean_ms"] for s in (ev.snapshots.get("before") or {}).get("statements", [])}
    statements = (ev.snapshots.get("during") or {}).get("statements", [])
    total = sum(s["total_ms"] for s in statements)
    common = [(i, s, s["mean_ms"] / before[s["query"]]) for i, s in enumerate(statements)
              if before.get(s["query"])]
    if len(common) < 2 or not total:
        return rule("hot-query", title, signal(text, None))
    index, top, growth = max(common, key=lambda c: c[1]["total_ms"])
    others = [g for i, _, g in common if i != index]
    # A uniform slowdown has a shared cause, so it does not indict the statement.
    primary = signal(
        text + ", while the others did not",
        top["total_ms"] / total >= 0.6 and growth >= 2 and max(others) < 1.5,
        ref("snapshots/during/cluster.json", f"/statements/{index}/mean_ms", top["mean_ms"]))
    return rule("hot-query", title, primary)


RULES = (cpu_saturation, memory_pressure, wal_fsync, tablet_hotspot, connection_overhead, hot_query)


def recovery(ev):
    """Seconds from fault end until p99 is back within 1.25x baseline for 2 seconds."""
    baseline = ev.phase("baseline", "p99_ms")
    rows = [s for s in ev.samples if s["phase"] == "recover"]
    if not ev.fault or not ev.fault["executed"]:
        return {"status": "not_applicable", "seconds": None}
    if not rows or not baseline:
        return {"status": "inconclusive", "seconds": None}
    good = [s["p99_ms"] is not None and s["p99_ms"] <= RECOVERED_RATIO * baseline for s in rows]
    for i in range(len(good) - 1):
        if good[i] and good[i + 1]:
            return {"status": "recovered", "seconds": i}
    return {"status": "not_recovered", "seconds": None}


def check_thresholds(ev):
    checks = []
    for key, metric in (("p99_latency_ms", "p99_ms"), ("error_rate_percent", "error_rate_percent")):
        limit = ev.thresholds[key]
        if limit is None:
            continue
        actual, reason = (ev.client["overall"] or {}).get(metric), ""
        if ev.source == TCP_PROBE:
            status, reason = "inconclusive", "no SQL was executed"
        elif actual is None:
            status, reason = "inconclusive", "no data"
        elif actual > limit:
            status = "fail"
        elif ev.status != "completed":
            status, reason = "inconclusive", f"the run was {ev.status}"
        elif ev.fault and not ev.fault["executed"]:
            status, reason = "inconclusive", "the declared fault was not executed"
        else:
            status = "pass"
        checks.append({"name": key, "limit": limit, "actual": actual, "status": status,
                       "reason": reason,
                       "evidence": [ref(SUMMARY, f"/overall/{metric}", actual)] if ev.client["overall"] else []})
    states = {c["status"] for c in checks}
    verdict = ("fail" if "fail" in states else
               "pass" if states == {"pass"} else "inconclusive")
    return checks, verdict


def analyze(data):
    ev = Evidence(data)
    results = [r(ev) for r in RULES]
    fired = sorted((r for r in results if r["status"] == "fired"),
                   key=lambda r: -r["confidence"])
    unsure = [r["title"] for r in results if r["status"] == "inconclusive"]
    if fired:
        status = "candidates"
        text = f"Most likely: {fired[0]['title']} (confidence {fired[0]['confidence']:.2f})."
    elif unsure:
        status = "inconclusive"
        text = "Inconclusive: no rule fired, and data was missing or conflicting for: " \
               + ", ".join(unsure) + "."
    else:
        status, text = "no_candidate", "No rule fired; every rule had the data it needed."
    checks, verdict = check_thresholds(ev)
    return {
        "simulated": ev.source == SIMULATED,
        "data_source": ev.source,
        "notice": notice(ev.source),
        "run_status": ev.status,
        "verdict": verdict,
        "thresholds": checks,
        "diagnosis": {"status": status, "summary": text,
                      "candidates": [r["id"] for r in fired],
                      "rules": fired + [r for r in results if r["status"] != "fired"]},
        "metrics": {"overall": ev.client["overall"], "phases": ev.client["phases"],
                    "recovery": recovery(ev)},
    }
