"""Real-time runs: simulated workload, real (tiny) faults."""

import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from clusterscope import bundle, cli
from clusterscope.orchestrator import Orchestrator, RunError
from helpers import quiet, raw, spec

ROOT = Path(__file__).resolve().parent.parent
LINUX = unittest.skipUnless(Path("/proc/meminfo").exists(), "needs /proc")
SHORT = {"duration": "6s", "ramp": 0}
SHORT_FAULT = {"start_after": "2s", "duration": "2s", "allocate_percent": None, "max_mb": None}


def read(path, name):
    return json.loads((Path(path) / name).read_text())


def is_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def resolve(document, pointer):
    for part in pointer.strip("/").split("/"):
        document = document[int(part)] if isinstance(document, list) else document[part]
    return document


class TempCase(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)

    def run_spec(self, **sections):
        runner = Orchestrator(spec(**sections), self.out, acknowledged=True, log=quiet)
        return runner, runner.run()


@LINUX
class SimulatedRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.out, ignore_errors=True)
        cls.runner = Orchestrator(spec(), cls.out, acknowledged=True, log=quiet)
        cls.path = cls.runner.run()
        cls.manifest, cls.analysis = read(cls.path, "manifest.json"), read(cls.path, "analysis.json")

    def test_layout(self):
        for name in ("report.html", "client/latency.csv", "client/latency.json",
                     "client/histogram.json", "client/summary.json", "host/metrics.json",
                     "snapshots/before/cluster.json", "snapshots/during/cluster.json",
                     "snapshots/after/cluster.json", "fault.json", "analysis.json"):
            self.assertIn(name, self.manifest["checksums"])
        self.assertFalse((self.path / "tmp").exists())

    def test_phases(self):
        self.assertEqual([p["name"] for p in self.manifest["phases"]],
                         ["ramp", "baseline", "perturb", "recover", "analyze"])
        self.assertEqual(self.manifest["status"], "completed")

    def test_everything_is_labelled_simulated(self):
        for name in ("manifest.json", "analysis.json", "client/latency.json",
                     "client/histogram.json", "client/summary.json",
                     "snapshots/before/cluster.json"):
            self.assertIs(read(self.path, name)["simulated"], True, name)
        self.assertIn("simulated", (self.path / "client/latency.csv").read_text())
        self.assertIn("SIMULATED DATA", (self.path / "report.html").read_text())

    def test_checksums_verify_and_detect_tampering(self):
        self.assertEqual(bundle.verify(self.path), [])
        with tempfile.TemporaryDirectory() as scratch:
            clone = Path(shutil.copytree(self.path, Path(scratch) / "clone"))
            (clone / "fault.json").write_text("{}")
            (clone / "extra.txt").write_text("x")
            (clone / "client/latency.csv").unlink()
            self.assertEqual(len(bundle.verify(clone)), 3)

    def test_fault_was_real_and_released(self):
        fault = self.manifest["fault"]
        self.assertEqual((fault["status"], fault["executed"], fault["cleaned_up"]),
                         ("completed", True, True))
        self.assertGreater(fault["measurements"]["allocated_bytes"], 0)
        self.assertLessEqual(fault["measurements"]["allocated_bytes"], 16 * 1024 * 1024)
        self.assertFalse(is_running(fault["worker_pid"]))

    def test_fault_degrades_latency(self):
        phases = self.analysis["metrics"]["phases"]
        self.assertGreater(phases["perturb"]["p99_ms"], 1.5 * phases["baseline"]["p99_ms"])

    def test_diagnosis_evidence_resolves(self):
        self.assertEqual(self.analysis["diagnosis"]["candidates"][0], "memory-pressure")
        seen = 0
        for rule in self.analysis["diagnosis"]["rules"]:
            for item in rule["evidence"]:
                self.assertEqual(resolve(read(self.path, item["file"]), item["pointer"]),
                                 item["value"])
                seen += 1
        self.assertGreater(seen, 4)


class FaultRuns(TempCase):
    def test_acknowledgement_is_required(self):
        with self.assertRaises(RunError):
            Orchestrator(spec(), self.out, log=quiet)
        self.assertEqual(os.listdir(self.out), [])

    def test_storage_sync_cleans_up(self):
        _, path = self.run_spec(workload=SHORT, fault={
            **SHORT_FAULT, "type": "storage-sync", "size_mb": 1})
        fault = read(path, "fault.json")
        self.assertTrue(fault["executed"], fault)
        self.assertTrue(fault["cleaned_up"])
        self.assertTrue(fault["measurements"]["fsync"])
        self.assertFalse((path / "tmp").exists())
        self.assertFalse(is_running(fault["worker_pid"]))

    def test_client_errors_are_kept_in_the_bundle(self):
        seen = [{"sqlstate": "57P03", "message": "the database system is starting up",
                 "count": 7}]
        with unittest.mock.patch("clusterscope.workload.SimulatedEngine.errors",
                                 return_value=seen):
            _, path = self.run_spec(workload={"duration": "3s", "ramp": 0}, fault=None)
        self.assertEqual(read(path, "client/summary.json")["errors"], seen)
        self.assertIn("57P03", (path / "report.html").read_text())
        self.assertEqual(bundle.verify(path), [])

    def test_node_stop_without_command_is_not_pretended(self):
        _, path = self.run_spec(workload=SHORT, fault={**SHORT_FAULT, "type": "node-stop"})
        fault = read(path, "fault.json")
        self.assertEqual((fault["status"], fault["executed"]), ("not_executed", False))
        self.assertIn("no command declared", fault["detail"])
        nodes = read(path, "snapshots/during/cluster.json")["nodes"]
        self.assertTrue(all(n["alive"] for n in nodes))
        self.assertFalse(any(s["fault_active"] for s in read(path, "client/latency.json")["samples"]))
        self.assertNotEqual(read(path, "analysis.json")["verdict"], "pass")

    def test_node_stop_runs_both_commands_and_stores_neither(self):
        stopped, started = Path(self.out, "stopped-s3cret"), Path(self.out, "started-s3cret")
        runner, path = self.run_spec(workload=SHORT, fault={
            **SHORT_FAULT, "type": "node-stop",
            "stop_command": f"touch {stopped}", "start_command": f"touch {started}"})
        self.assertTrue(stopped.exists() and started.exists())
        self.assertTrue(runner.cleaned_up)
        for file in path.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"s3cret", file.read_bytes(), file)

    def test_failed_restart_is_reported(self):
        runner, path = self.run_spec(workload=SHORT, fault={
            **SHORT_FAULT, "type": "node-stop", "stop_command": "true", "start_command": "false"})
        self.assertFalse(runner.cleaned_up)
        self.assertIn("may still be down", read(path, "fault.json")["detail"])

    def test_engine_crash_still_cleans_up_and_seals(self):
        runner = Orchestrator(spec(workload=SHORT, fault={
            **SHORT_FAULT, "type": "storage-sync", "size_mb": 1}),
            self.out, acknowledged=True, log=quiet)
        make = runner._engine

        def broken():
            engine = make()
            original = engine.sample

            def sample(t, phase, active):
                if t == 3:
                    raise RuntimeError("boom")
                return original(t, phase, active)

            engine.sample = sample
            return engine

        runner._engine = broken
        path = runner.run()
        manifest = read(path, "manifest.json")
        self.assertEqual(manifest["status"], "failed")
        self.assertIn("boom", manifest["error"])
        self.assertTrue(manifest["fault"]["cleaned_up"])
        self.assertFalse(is_running(manifest["fault"]["worker_pid"]))
        self.assertEqual(bundle.verify(path), [])

    @LINUX
    def test_ctrl_c_releases_the_fault_and_seals_a_partial_bundle(self):
        config = Path(self.out, "s.yaml")
        lines = []
        for key, value in raw().items():
            if isinstance(value, dict):
                lines.append(f"{key}:")
                lines += [f"  {k}: {v}" for k, v in value.items()]
            else:
                lines.append(f"{key}: {value}")
        config.write_text("\n".join(lines))
        out = Path(self.out, "bundles")
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", "clusterscope", "run", str(config), "--out", str(out),
             "--i-understand-this-is-a-lab"], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(process.kill)
        for line in process.stdout:
            if "perturb" in line:
                break
        time.sleep(1.2)
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 130, output)
        path, = out.iterdir()
        manifest = read(path, "manifest.json")
        self.assertEqual(manifest["status"], "aborted")
        self.assertEqual(manifest["fault"]["status"], "aborted")
        self.assertTrue(manifest["fault"]["cleaned_up"])
        self.assertFalse(is_running(manifest["fault"]["worker_pid"]))
        self.assertEqual(bundle.verify(path), [])


class AttachRuns(TempCase):
    def test_without_hosts_is_refused(self):
        runner = Orchestrator(spec(cluster={"mode": "attach"}, fault=None), self.out, log=quiet)
        with self.assertRaisesRegex(RunError, "--simulate"):
            runner.run()

    def test_unreachable_is_refused(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))  # bound but not listening
            host = f"127.0.0.1:{unused.getsockname()[1]}"
            runner = Orchestrator(spec(cluster={"mode": "attach", "hosts": [host]},
                                       workload={"engine": "tcp-probe"}, fault=None),
                                  self.out, log=quiet)
            with self.assertRaisesRegex(RunError, "nothing was run"):
                runner.run()
        self.assertEqual(os.listdir(self.out), [])

    def test_tcp_probe_never_claims_sql(self):
        with socket.create_server(("127.0.0.1", 0), backlog=512) as server:
            _, path = self.run_spec(
                cluster={"mode": "attach", "hosts": [f"127.0.0.1:{server.getsockname()[1]}"]},
                workload={"duration": "3s", "ramp": 0, "engine": "tcp-probe"}, fault=None)
        manifest, analysis = read(path, "manifest.json"), read(path, "analysis.json")
        self.assertFalse(manifest["simulated"])
        self.assertEqual(manifest["data_source"], "tcp-probe")
        self.assertIn("No SQL", manifest["notice"])
        self.assertEqual({t["status"] for t in analysis["thresholds"]}, {"inconclusive"})


class CliTests(unittest.TestCase):
    def test_exit_codes(self):
        devnull = open(os.devnull, "w")
        self.addCleanup(devnull.close)
        example = str(ROOT / "examples/memory-pressure.yaml")
        for argv, code in ((["validate", example], 0), (["catalog"], 0),
                           (["validate", "/nonexistent.yaml"], 2), (["run", example], 2),
                           (["compare", "/nonexistent", "/nonexistent"], 2)):
            with self.subTest(argv), unittest.mock.patch("sys.stdout", devnull), \
                    unittest.mock.patch("sys.stderr", devnull):
                self.assertEqual(cli.main(argv), code)

    def test_validate_says_whether_the_certificate_is_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ca.pem").write_text("placeholder")
            path = Path(tmp, "tls.yaml")
            path.write_text("scenario: tls\ncluster:\n  mode: attach\n  nodes: 1\n"
                            "  hosts: [db.example:5433]\n  user: alice\n"
                            "  sslmode: verify-full\n  sslrootcert: ca.pem\n"
                            "workload:\n  type: ysql-point-select\n  connections: 1\n"
                            "  duration: 5s\n")
            out = io.StringIO()
            with unittest.mock.patch("sys.stdout", out):
                self.assertEqual(cli.main(["validate", str(path)]), 0)
            self.assertIn(f"checked against {Path(tmp, 'ca.pem')} (verify-full)", out.getvalue())
            out = io.StringIO()
            with unittest.mock.patch("sys.stdout", out):
                cli.main(["validate", str(ROOT / "examples/real-ysql.yaml")])
            self.assertIn("certificate is not verified (sslmode prefer)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
