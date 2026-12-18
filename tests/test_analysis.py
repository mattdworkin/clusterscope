"""Diagnosis, thresholds, report and compare, on hand-built evidence."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from clusterscope import analyzer, compare, report
from clusterscope.bundle import Bundle
from clusterscope.workload import Histogram, SimulatedEngine
from helpers import spec


def stats(p99=10.0, throughput=1000.0, errors=0.0, connect_share=0.0):
    return {"seconds": 3, "attempts": 3000, "errors": 0, "throughput": throughput,
            "error_rate_percent": errors, "p50_ms": p99 / 3, "p95_ms": p99 / 2, "p99_ms": p99,
            "connect_share": connect_share}


def snapshot(**first_node):
    nodes = [{"name": f"node-{i}", "alive": True, "cpu_percent": 40, "memory_used_percent": 55,
              "fsync_avg_ms": 1.5, "tablet_leaders": 8, "ops_per_sec": 100} for i in (1, 2, 3)]
    nodes[0].update(first_node)
    return {"nodes": nodes, "statements": [
        {"query": "a", "mean_ms": 4.0, "total_ms": 900.0},
        {"query": "b", "mean_ms": 2.0, "total_ms": 100.0}]}


def evidence(during=None, p99=30.0, **changes):
    data = {
        "scenario": spec(), "source": "simulated", "status": "completed",
        "client": {"phases": {"baseline": stats(10.0), "perturb": stats(p99)},
                   "overall": stats(p99)},
        "samples": [], "host_summary": {}, "host_is_database": False,
        "snapshots": {"before": snapshot(), "during": during or snapshot()},
        "fault": {"type": "memory-pressure", "executed": True},
    }
    data.update(changes)
    return data


def outcome(data, rule_id):
    return next(r for r in analyzer.analyze(data)["diagnosis"]["rules"] if r["id"] == rule_id)


class RuleTests(unittest.TestCase):
    def assertRule(self, status, rule_id, data):
        result = outcome(data, rule_id)
        self.assertEqual(result["status"], status, result["rationale"])
        return result

    def test_memory_pressure_fires_with_evidence(self):
        hot = snapshot(memory_used_percent=88)
        result = self.assertRule("fired", "memory-pressure", evidence(hot))
        pointers = [(e["file"], e["pointer"], e["value"]) for e in result["evidence"]]
        self.assertIn(("snapshots/during/cluster.json", "/nodes/0/memory_used_percent", 88), pointers)
        alone = outcome(evidence(hot, fault=None), "memory-pressure")
        self.assertGreater(result["confidence"], alone["confidence"])

    def test_conflicting_signals_are_inconclusive(self):
        result = self.assertRule("inconclusive", "memory-pressure",
                                 evidence(snapshot(memory_used_percent=88), p99=10.0))
        self.assertIn("Conflicting", result["rationale"])

    def test_missing_data_is_inconclusive(self):
        result = analyzer.analyze(evidence(
            snapshots={}, source="tcp-probe",
            client={"phases": {}, "overall": {**stats(), "connect_share": None}}))
        self.assertEqual(result["diagnosis"]["status"], "inconclusive")
        for rule in result["diagnosis"]["rules"]:
            self.assertEqual(rule["status"], "inconclusive", rule["id"])

    def test_quiet_cluster_has_no_candidate(self):
        result = analyzer.analyze(evidence(p99=10.0))
        self.assertEqual(result["diagnosis"]["status"], "no_candidate")

    def test_cpu(self):
        self.assertRule("fired", "cpu-saturation", evidence(snapshot(cpu_percent=96)))

    def test_fsync(self):
        slow = snapshot(fsync_avg_ms=14)
        self.assertRule("fired", "wal-fsync-latency", evidence(slow))
        self.assertRule("not_fired", "wal-fsync-latency", evidence(
            slow, scenario=spec(workload={"type": "ysql-point-select"})))

    def test_hotspot_needs_both_signals(self):
        self.assertRule("fired", "tablet-hotspot",
                        evidence(snapshot(ops_per_sec=900, tablet_leaders=40)))
        self.assertRule("inconclusive", "tablet-hotspot", evidence(snapshot(ops_per_sec=900)))

    def test_hotspot_ignores_dead_nodes(self):
        self.assertRule("not_fired", "tablet-hotspot",
                        evidence(snapshot(alive=False, ops_per_sec=0, tablet_leaders=0)))

    def test_connection_overhead(self):
        client = {"phases": {}, "overall": stats(connect_share=0.8)}
        self.assertRule("fired", "connection-overhead", evidence(
            client=client, scenario=spec(workload={"type": "connection-churn"})))

    def test_hot_query_needs_a_selective_slowdown(self):
        during = snapshot()
        during["statements"][0].update(mean_ms=20.0, total_ms=4500.0)
        self.assertRule("fired", "hot-query", evidence(during))
        during["statements"][1].update(mean_ms=10.0, total_ms=500.0)
        self.assertRule("not_fired", "hot-query", evidence(during))

    def test_candidates_are_ranked(self):
        result = analyzer.analyze(evidence(snapshot(memory_used_percent=88, cpu_percent=96)))
        self.assertEqual(result["diagnosis"]["candidates"], ["memory-pressure", "cpu-saturation"])

    def test_client_host_metrics_are_not_blamed_on_the_database(self):
        host = {"baseline": {"cpu_percent": 10}, "perturb": {"cpu_percent": 99}}
        blind = {"before": {"nodes": []}, "during": {"nodes": []}}
        self.assertRule("inconclusive", "cpu-saturation",
                        evidence(snapshots=blind, host_summary=host))
        self.assertRule("fired", "cpu-saturation",
                        evidence(snapshots=blind, host_summary=host, host_is_database=True))


class ThresholdTests(unittest.TestCase):
    def verdict(self, **kwargs):
        return analyzer.analyze(evidence(**kwargs))["verdict"]

    def test_outcomes(self):
        self.assertEqual(self.verdict(p99=10.0), "pass")
        self.assertEqual(self.verdict(p99=30.0), "fail")
        self.assertEqual(self.verdict(p99=10.0, status="aborted"), "inconclusive")
        self.assertEqual(self.verdict(p99=10.0, source="tcp-probe"), "inconclusive")
        self.assertEqual(self.verdict(p99=10.0, scenario=spec(thresholds=None)), "inconclusive")
        self.assertEqual(self.verdict(
            p99=10.0, fault={"type": "node-stop", "executed": False}), "inconclusive")

    def test_recovery(self):
        def rows(*values):
            return [{"phase": "recover", "p99_ms": v} for v in values]

        def result(*values):
            return analyzer.analyze(evidence(samples=rows(*values)))["metrics"]["recovery"]

        self.assertEqual(result(40, 11, 30, 11, 12), {"status": "recovered", "seconds": 3})
        self.assertEqual(result(40, None, 30)["status"], "not_recovered")


class EngineTests(unittest.TestCase):
    def test_fault_degrades_then_recovers(self):
        engine = SimulatedEngine(spec())
        before = engine.sample(2, "baseline", False)
        during = engine.sample(3, "perturb", True)
        for t in range(4, 14):
            after = engine.sample(t, "recover", False)
        self.assertGreater(during["p99_ms"], 2 * before["p99_ms"])
        self.assertLess(during["throughput"], before["throughput"])
        self.assertLess(after["p99_ms"], 1.5 * before["p99_ms"])
        self.assertEqual(before["source"], "simulated")

    def test_histogram_quantiles(self):
        histogram = Histogram()
        for ms in range(1, 1001):
            histogram.add(ms)
        self.assertAlmostEqual(histogram.quantile(0.5), 500, delta=30)
        self.assertAlmostEqual(histogram.quantile(0.99), 990, delta=55)
        self.assertIsNone(Histogram().quantile(0.5))


class ReportTests(unittest.TestCase):
    def render(self, **changes):
        data = evidence(snapshot(memory_used_percent=88))
        data["samples"] = [
            {"t": t, "phase": "perturb" if t in (2, 3) else "baseline", "throughput": 100,
             "errors": 0, "p50_ms": 3.0, "p95_ms": 8.0, "p99_ms": 12.0 if t != 4 else None}
            for t in range(6)]
        manifest = {
            "run_id": "r1", "status": "completed", "error": None, "simulated": True,
            "notice": analyzer.SIMULATED_NOTICE, "scenario": data["scenario"], "fault": None,
            "phases": [{"name": "baseline", "started_at": "a", "ended_at": "b"}], **changes}
        return report.render(manifest, analyzer.analyze(data), data, {"samples": []})

    def test_contents(self):
        html = self.render()
        for text in ("SIMULATED DATA", "Verdict", "FAIL", "p99_latency_ms", "Memory pressure",
                     "fault window", "snapshots/during/cluster.json"):
            self.assertIn(text, html)
        # Table headers are marked as column headers for assistive tech.
        self.assertIn('<thead><tr><th scope="col">', html)
        self.assertNotIn("<th>", html)

    def test_is_offline(self):
        self.assertIsNone(re.search(r"https?://|(src|href)=\"//|@import|url\(", self.render()))

    def test_escapes_and_embeds_valid_json(self):
        html = self.render(error="</script><script>alert(1)</script>",
                           notice="</script><b>x")
        self.assertNotIn("<script>alert", html)
        embedded = re.search(r'id="run-data">(.*?)</script>', html, re.S).group(1)
        self.assertEqual(json.loads(embedded)["notice"], "</script><b>x")

    def test_escapes_sample_phase_timestamps_and_target_node(self):
        # Every other value interpolated into the report is escaped; these three
        # were not, so a hostile phase, timestamp or target node broke out of
        # its table cell as raw HTML.
        hostile = "</td><script>alert(1)</script>"
        data = evidence(snapshot(memory_used_percent=88))
        data["samples"] = [{"t": 0, "phase": hostile, "throughput": 100, "errors": 0,
                            "p50_ms": 3.0, "p95_ms": 8.0, "p99_ms": 12.0}]
        fault = {"type": "memory-pressure", "target_node": hostile, "scope": "x",
                 "status": "completed", "executed": True, "cleaned_up": True,
                 "detail": "", "measurements": {}}
        data["fault"] = fault
        manifest = {"run_id": "r1", "status": "completed", "error": None, "simulated": True,
                    "notice": analyzer.SIMULATED_NOTICE, "scenario": data["scenario"],
                    "fault": fault,
                    "phases": [{"name": "baseline", "started_at": hostile, "ended_at": "b"}]}
        html = report.render(manifest, analyzer.analyze(data), data, {"samples": []})
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert", html)


class CompareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)

    def bundle(self, recovery=3, source="simulated", status="completed", **values):
        made = Bundle(self.out, "run")
        made.write_json("analysis.json", {"metrics": {
            "overall": stats(**values),
            "recovery": {"status": "recovered" if recovery is not None else "not_recovered",
                         "seconds": recovery}}})
        made.seal({"run_id": made.run_id, "status": status, "simulated": source == "simulated",
                   "data_source": source, "scenario": spec(), "fault": {"executed": True}})
        return made.path

    def statuses(self, b):
        result = compare.compare(self.bundle(), b)
        return result, {m["metric"]: m["status"] for m in result["metrics"]}

    def test_identical_is_ok(self):
        result, _ = self.statuses(self.bundle())
        self.assertEqual(result["verdict"], "ok")
        self.assertIn("(SIMULATED)", compare.to_text(result))

    def test_regressions(self):
        result, found = self.statuses(self.bundle(p99=15.0, throughput=800.0, errors=2.0, recovery=9))
        self.assertEqual(result["verdict"], "regression")
        self.assertEqual(set(found.values()), {"regression"})
        p99 = next(m for m in result["metrics"] if m["metric"] == "p99 latency")
        self.assertEqual((p99["delta"], p99["delta_percent"]), (5.0, 50.0))

    def test_improvement_is_ok(self):
        result, _ = self.statuses(self.bundle(p99=5.0, throughput=2000.0, recovery=0))
        self.assertEqual(result["verdict"], "ok")

    def test_no_longer_recovering_is_a_regression(self):
        _, found = self.statuses(self.bundle(recovery=None))
        self.assertEqual(found["recovery"], "regression")

    def test_unlike_or_partial_runs_are_not_compared(self):
        for bad in (self.bundle(source="tcp-probe", p99=99.0), self.bundle(status="aborted", p99=99.0)):
            result, _ = self.statuses(bad)
            self.assertEqual(result["verdict"], "inconclusive")
            self.assertTrue(result["not_comparable_because"])

    def test_tampering_is_reported(self):
        path = self.bundle()
        with open(path / "analysis.json", "a") as handle:
            handle.write("\n")
        result, _ = self.statuses(path)
        self.assertTrue(any("checksum mismatch" in w for w in result["warnings"]))

    def test_invalid_limits_raise_compare_error(self):
        # CLI floats accept nan/inf/negatives: a NaN or infinite limit
        # would let a real regression verdict "ok" (every comparison
        # against NaN is False), and a negative limit flags improvements.
        a, regressed = self.bundle(), self.bundle(p99=15.0, throughput=800.0,
                                                  errors=2.0, recovery=9)
        defaults = [10.0, 20.0, 0.5, 2.0]
        for index in range(len(defaults)):
            for bad in (float("nan"), float("inf"), -1.0, "10", True, None):
                limits = list(defaults); limits[index] = bad
                with self.assertRaises(compare.CompareError):
                    compare.compare(a, regressed, *limits)
        # Zero limits are valid: identical bundles still pass.
        self.assertEqual(compare.compare(a, self.bundle(), 0, 0, 0, 0)["verdict"], "ok")

    def test_malformed_bundles_raise_compare_error(self):
        # A hand-edited bundle must be a clean CompareError, not a traceback
        # from deep in compare() — and a NaN metric (json.loads accepts the
        # literal) must not sail through as verdict "ok", since every
        # regression comparison against NaN is False.
        def raw(analysis_text, **manifest_changes):
            made = Bundle(self.out, "run")
            made.write_text("analysis.json", analysis_text)
            manifest = {"run_id": made.run_id, "status": "completed", "simulated": True,
                        "data_source": "simulated", "scenario": spec(),
                        "fault": {"executed": True}}
            manifest.update(manifest_changes)
            made.seal(manifest)
            return made.path

        good = json.dumps({"metrics": {"overall": stats(),
                                       "recovery": {"status": "recovered", "seconds": 3}}})
        bad_bundles = [
            raw('{"metrics": {"overall": {"throughput": NaN, "p99_ms": 10,'
                ' "error_rate_percent": 0},'
                ' "recovery": {"status": "recovered", "seconds": 3}}}'),
            raw(json.dumps({"metrics": {"overall": stats(throughput="1000"),
                                        "recovery": {"status": "recovered", "seconds": 3}}})),
            raw(json.dumps({"metrics": {"overall": stats(),
                                        "recovery": {"status": "recovered"}}})),
            raw(good, simulated=None),
            raw(good, fault="memory-pressure"),
            raw(good, scenario={"workload": {}, "fault": {}}),
            # Finite but impossible measurements: negative throughput/
            # p99/recovery or an error rate outside 0-100 must not
            # compare as an improvement (verdict "ok").
            self.bundle(throughput=-1.0),
            self.bundle(p99=-5.0),
            self.bundle(errors=101.0),
            self.bundle(errors=-0.1),
            self.bundle(recovery=-1),
        ]
        for bad in bad_bundles:
            with self.assertRaises(compare.CompareError):
                compare.compare(self.bundle(), bad)


if __name__ == "__main__":
    unittest.main()
