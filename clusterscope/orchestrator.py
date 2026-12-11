"""Run lifecycle: validate -> baseline -> perturb -> recover -> analyze -> seal."""

import ipaddress
import os
import platform
import signal
import threading
import time

from . import __version__, analyzer, bundle, collectors, evidence, faults, profiles, report, \
    scenario as scenarios, snapshots, workload


class RunError(RuntimeError):
    """The run was refused before anything started."""


class Orchestrator:
    def __init__(self, scenario, out, acknowledged=False, simulate=False, log=print,
                 profile_path=None, environ=None):
        self.scenario, self.out, self.log = scenario, out, log
        self.profile_path = profile_path
        self.environ = environ
        self.simulate = simulate or scenario["cluster"]["mode"] == "simulate"
        if scenario["fault"] and not acknowledged:
            raise RunError(f"fault {scenario['fault']['type']!r} is destructive; "
                           "pass --i-understand-this-is-a-lab to run it")
        self.abort = threading.Event()
        self.samples, self.timeline, self.captured, self.threads = [], [], {}, []
        self.status, self.error = "completed", None
        self.bundle = self.engine = self.fault = self.host = None

    def run(self):
        """Run everything and return the sealed bundle's path."""
        self.engine = self._engine()
        capture = self.scenario["capture"]
        try:
            self.bundle = bundle.Bundle(self.out, self.scenario["scenario"])
        except OSError as exc:
            self.engine.close()
            raise RunError(f"cannot create a bundle in {self.out}: {exc.strerror}") from None
        self.fault = faults.create(self.scenario["fault"], self.bundle.tmp)
        self.host = collectors.HostSampler(capture["host_metrics"], capture["stack_sampling"])
        self.started_at = bundle.utc_now()
        previous = self._install_signals()
        try:
            self.log(f"Mode: {self.engine.source}. {analyzer.notice(self.engine.source)}")
            try:
                if capture["host_metrics"] or capture["stack_sampling"]:
                    self.host.start()
                self._loop()
            except Exception as exc:  # seal what we have, whatever went wrong
                self.status, self.error = "failed", f"{type(exc).__name__}: {exc}"
            finally:
                if self.abort.is_set() and self.status == "completed":
                    self.status = "aborted"
                self._close_phase()
                if self.fault and not self.fault.cleanup():
                    self.log(f"FAULT CLEANUP FAILED: {self.fault.record['detail']}")
                self.host.stop()
                for thread in self.threads:
                    thread.join(10)
                self.engine.close()
            return self._seal()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)

    @property
    def cleaned_up(self):
        return self.fault is None or self.fault.record["cleaned_up"]

    def _engine(self):
        if self.simulate:
            return workload.SimulatedEngine(self.scenario)
        requested = self.scenario["workload"].get("engine", "auto")
        cluster = self.scenario["cluster"]
        profile_path = self.profile_path or cluster.get("profile")
        wants_sql = requested == "ysql" or (requested == "auto" and (
            profile_path or cluster.get("user")
            or (os.environ if self.environ is None else self.environ).get(
                "CLUSTERSCOPE_PG_USER")))
        if wants_sql:
            try:
                profile = profiles.load(profile_path) if profile_path else None
                engine = workload.YsqlEngine(self.scenario, profile=profile,
                                             environ=self.environ)
                engine.prepare()
            except (profiles.ProfileError, ValueError, workload.PgError) as exc:
                raise RunError(str(exc)) from None
            return engine
        if requested == "auto" and cluster.get("hosts"):
            # Hosts alone do not say who to log in as; refuse rather than
            # silently downgrading a database workload to TCP timings.
            raise RunError("cluster.hosts is set but no SQL user is configured; set "
                           "CLUSTERSCOPE_PG_USER or cluster.user for real SQL, or "
                           "workload.engine: tcp-probe for TCP connect timing only")
        mode = cluster["mode"]
        if not cluster["hosts"]:
            raise RunError(f"cluster.mode is {mode} but cluster.hosts is empty; declare hosts "
                           "and a user for real SQL, or pass --simulate")
        engine = workload.TcpProbeEngine(self.scenario)
        if not engine.reachable():
            engine.close()
            raise RunError("none of cluster.hosts accepts TCP connections; nothing was run")
        return engine

    def _install_signals(self):
        if threading.current_thread() is not threading.main_thread():
            return {}

        # The handler only sets a flag, so a second Ctrl-C cannot interrupt cleanup.
        def handler(number, frame):
            self.abort.set()

        return {number: signal.signal(number, handler)
                for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}

    def _phase_at(self, t):
        fault = self.scenario["fault"]
        if t < self.scenario["workload"]["ramp"]:
            return "ramp"
        if not fault or t < fault["start_after"]:
            return "baseline"
        return "perturb" if t < fault["start_after"] + fault["duration"] else "recover"

    def _enter_phase(self, name):
        self._close_phase()
        self.timeline.append({"name": name, "started_at": bundle.utc_now(), "ended_at": None})
        self.host.phase = name
        self.log(f"Phase: {name}")

    def _close_phase(self):
        if self.timeline and self.timeline[-1]["ended_at"] is None:
            self.timeline[-1]["ended_at"] = bundle.utc_now()

    def _snapshot_times(self):
        spec, total = self.scenario["fault"], self.scenario["workload"]["duration"]
        if spec:
            begin = spec["start_after"]
            times = {"before": begin - 1, "during": begin + spec["duration"] // 2}
        else:
            ramp = self.scenario["workload"]["ramp"]
            times = {"before": min(ramp, total - 1), "during": (ramp + total) // 2}
        times["after"] = total - 1
        return {w: min(t, total - 1) for w, t in times.items()
                if w in self.scenario["capture"]["snapshots"]}

    def _snapshot(self, when):
        # In a thread, since a slow endpoint must not delay workload sampling.
        # The model answers instantly and is not thread-safe, so it runs inline.
        def take():
            self.captured[when] = snapshots.capture(self.scenario, self.engine, when)

        if self.simulate:
            take()
        else:
            thread = threading.Thread(target=take, daemon=True)
            thread.start()
            self.threads.append(thread)

    def _loop(self):
        times, begun = self._snapshot_times(), time.monotonic()
        for t in range(self.scenario["workload"]["duration"]):
            if self.abort.wait(max(0, begun + t - time.monotonic())):
                return
            phase = self._phase_at(t)
            if not self.timeline or self.timeline[-1]["name"] != phase:
                if phase == "perturb":
                    self.fault.start()
                elif phase == "recover":
                    self.fault.end()
                self._enter_phase(phase)
            if self.fault:
                self.fault.poll()
            active = bool(self.fault and self.fault.active and phase == "perturb")
            sample = self.engine.sample(t, phase, active)
            self.samples.append({"timestamp": bundle.utc_now(), "fault_active": active, **sample})
            for when, due in times.items():
                if due == t:
                    self._snapshot(when)
        self.abort.wait(max(0, begun + self.scenario["workload"]["duration"] - time.monotonic()))

    def _host_is_database(self):
        """Whether host metrics describe the machine the database runs on."""
        if self.simulate:
            return False
        if self.scenario["cluster"]["mode"] == "local-lab":
            return True

        def loopback(host):
            try:
                return ipaddress.ip_address(host).is_loopback
            except ValueError:
                return host == "localhost"

        hosts = self.scenario["cluster"]["hosts"]
        if not hosts and getattr(self.engine, "targets", None):
            hosts = [host for host, _port in self.engine.targets]
            return all(loopback(host) for host in hosts)
        return bool(hosts) and all(loopback(scenarios.parse_host(h)[0]) for h in hosts)

    def _evidence(self):
        return {
            "scenario": self.scenario, "source": self.engine.source, "status": self.status,
            "client": workload.summarize(self.samples, self.engine.histograms),
            "samples": self.samples, "snapshots": dict(self.captured),
            "fault": self.fault.record if self.fault else None,
            "host_summary": collectors.summarize_host(self.host.samples),
            "host_is_database": self._host_is_database(),
            "errors": self.engine.errors(),
        }

    def _seal(self):
        self.timeline.append({"name": "analyze", "started_at": bundle.utc_now(), "ended_at": None})
        self.log("Phase: analyze")
        data, out = self._evidence(), self.bundle
        analysis = analyzer.analyze(data)
        label = {"simulated": self.simulate, "data_source": self.engine.source,
                 "notice": analysis["notice"]}

        out.write_json("client/latency.json", {**label, "samples": self.samples})
        out.write_csv("client/latency.csv", self.samples)
        # Distinct SQL errors (SQLSTATE, server message, count), so that an error rate in the
        # bundle can be explained, e.g. 57P01 shutdown vs 57P03 still in crash recovery.
        out.write_json("client/summary.json", {**label, **data["client"],
                                               "errors": data["errors"]})
        out.write_json("client/histogram.json", {
            **label, "phases": {p: h.to_list() for p, h in self.engine.histograms.items()}})
        for when in self.scenario["capture"]["snapshots"]:
            out.write_json(f"snapshots/{when}/cluster.json", data["snapshots"].get(when) or {
                "when": when, "simulated": self.simulate, "status": "not_captured",
                "notes": ["the run ended before this snapshot was due"], "nodes": []})
        host = {
            "simulated": False,
            "measures": "the host running ClusterScope (real readings from /proc)",
            "describes_database_host": data["host_is_database"],
            "used_for_diagnosis": data["host_is_database"],
            "status": "not_requested" if not self.scenario["capture"]["host_metrics"] else
                      "ok" if any(v is not None for s in self.host.samples
                                  for k, v in s.items() if k not in ("t", "phase"))
                      else "unavailable",
            "summary": data["host_summary"], "samples": self.host.samples,
        }
        out.write_json("host/metrics.json", host)
        out.write_csv("host/metrics.csv", self.host.samples)
        if self.scenario["capture"]["stack_sampling"]:
            found = dict(self.host.wait_channels.most_common())
            out.write_json("host/wait-channels.json", {
                "simulated": False, "status": "ok" if found else "unavailable",
                "method": "kernel wait channels of local yb-tserver, yb-master and postgres threads",
                "counts": found})
        if data["fault"]:
            out.write_json("fault.json", data["fault"])
        out.write_json("analysis.json", analysis)
        self._close_phase()

        manifest = {
            "schema_version": 1, "run_id": out.run_id, "status": self.status, "error": self.error,
            **label,
            "data_sources": {
                "client": self.engine.source,
                "snapshots": "simulated" if self.simulate else "yb-master HTTP API, if available",
                "host": "measured on the ClusterScope host",
                "fault": "really executed or explicitly not executed; see fault.json"
                         if data["fault"] else None,
            },
            "versions": {"clusterscope": __version__, "python": platform.python_version(),
                         "platform": f"{platform.system()} {platform.machine()}",
                         "cluster_declared": self.scenario["cluster"]["version"]},
            "scenario": scenarios.redacted(self.scenario),
            "connection": getattr(self.engine, "target_summary", None),
            "started_at": self.started_at, "ended_at": bundle.utc_now(),
            "phases": self.timeline, "fault": data["fault"],
        }
        out.write_text("report.html", report.render(manifest, analysis, data, host))
        manifest["evidence"] = evidence.export_evidence(out, manifest, analysis, data, host)
        out.seal(manifest)
        return out.path
