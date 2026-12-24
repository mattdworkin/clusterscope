"""Fault injectors.

Lifecycle: start() -> poll() once per tick -> end() -> cleanup(). start, poll and
end never block for long, so the workload keeps being sampled. cleanup() is
idempotent, and the orchestrator always calls it.
"""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import catalog
from .bundle import utc_now
from .collectors import available_memory

MB = 1024 * 1024
WATCHDOG_GRACE_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 60


class Fault:
    scope = "the host running ClusterScope (target_node is a label only)"

    def __init__(self, spec):
        self.spec = spec
        self.record = {
            "type": spec["type"], "target_node": spec["target_node"], "scope": self.scope,
            "status": "pending", "executed": False, "cleaned_up": True,
            "started_at": None, "ended_at": None, "detail": "", "measurements": {},
        }
        self.ended = False

    def note(self, text):
        self.record["detail"] = "; ".join(filter(None, [self.record["detail"], text]))

    def start(self):
        self.record.update(started_at=utc_now(), cleaned_up=False, status="starting")
        try:
            self._start()
        except OSError as exc:
            self.record["status"] = "failed"
            self.note(f"could not start: {exc.strerror or type(exc).__name__}")

    @property
    def active(self):
        return self.record["status"] == "active"

    def poll(self):
        if not self.ended:
            self._poll()

    def end(self, aborted=False):
        if self.ended:
            return
        self.poll()
        self.ended = True
        if self.record["status"] == "pending":
            self.record["status"] = "not_executed"
            self.note("not executed: the run ended before the fault was due")
            return
        self._end()
        self.record["ended_at"] = utc_now()
        if self.record["status"] == "active":
            self.record["status"] = "aborted" if aborted else "completed"
        elif self.record["status"] == "starting":
            self.record["status"] = "failed"
            self.note("the fault never became active")

    def cleanup(self):
        self.end(aborted=True)
        self.record["cleaned_up"] = self._cleanup()
        return self.record["cleaned_up"]

    def _start(self):
        raise NotImplementedError

    def _poll(self):
        pass

    def _end(self):
        pass

    def _cleanup(self):
        return True


class WorkerFault(Fault):
    """A fault that lives in a fault_worker child process."""

    process = None
    reader = None

    def _spawn(self, kind, *args):
        seconds = min(self.spec["duration"], catalog.MAX_FAULT_SECONDS) + WATCHDOG_GRACE_SECONDS
        package_root = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": package_root}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "clusterscope.fault_worker", kind,
             str(os.getpid()), str(seconds), *map(str, args)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True)  # so Ctrl-C reaches only the orchestrator
        self.record["worker_pid"] = self.process.pid
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            try:
                self._event(json.loads(line))
            except ValueError:
                continue

    def _event(self, event):
        if event["event"] == "active":
            self.record["executed"] = True
            if self.record["status"] == "starting":
                self.record["status"] = "active"
            if "allocated_bytes" in event:
                self.record["measurements"]["allocated_bytes"] = event["allocated_bytes"]
        elif event["event"] == "floor":
            self.note(event["detail"])
        elif event["event"] == "fsync":
            self.record["measurements"].setdefault("fsync", []).append(
                {k: event[k] for k in ("count", "mean_ms", "max_ms")})

    def _poll(self):
        if self.process and self.process.poll() is not None \
                and self.record["status"] in ("starting", "active"):
            self.reader.join(1)
            self.record["status"] = "failed"
            self.note(f"worker exited early with code {self.process.returncode}")

    def _end(self):
        if not self.process:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(5)
        self.reader.join(1)
        self.process.stdout.close()

    def _cleanup(self):
        return self.process is None or self.process.poll() is not None


class MemoryPressure(WorkerFault):
    def __init__(self, spec, scratch):
        super().__init__(spec)

    def _start(self):
        _, available = available_memory()
        if not available:
            self.record["status"] = "not_executed"
            self.note("not executed: available memory cannot be determined on this platform")
            return
        percent = min(self.spec["allocate_percent"], catalog.MAX_ALLOCATE_PERCENT)
        target = available * percent // 100
        if self.spec.get("max_mb"):
            target = min(target, self.spec["max_mb"] * MB)
        self.record["measurements"]["target_bytes"] = target
        self._spawn("memory", target)


class StorageSync(WorkerFault):
    def __init__(self, spec, scratch):
        super().__init__(spec)
        self.scratch = Path(scratch)

    def _start(self):
        size = min(self.spec["size_mb"], catalog.MAX_SCRATCH_MB) * MB
        self.scratch.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.scratch).free < size + 256 * MB:
            self.record["status"] = "not_executed"
            self.note("not executed: too little free disk space for the scratch file")
            return
        self._spawn("storage", size, self.scratch / "fsync.dat")

    def _cleanup(self):
        stopped = super()._cleanup()
        shutil.rmtree(self.scratch, ignore_errors=True)
        return stopped and not self.scratch.exists()


class NodeStop(Fault):
    scope = "whatever the user-declared commands act on"

    def __init__(self, spec, scratch):
        super().__init__(spec)
        self.stopper = self.starter = None

    def _run(self, key):
        # No shell; output is discarded because it could contain credentials.
        return subprocess.Popen(
            shlex.split(self.spec[key]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)

    def _start(self):
        if not self.spec.get("stop_command") or not self.spec.get("start_command"):
            self.record["status"] = "not_executed"
            self.note("not executed: no command declared")
            return
        self.stopper = self._run("stop_command")

    def _poll(self):
        if self.stopper and self.record["status"] == "starting":
            code = self.stopper.poll()
            if code == 0:
                self.record.update(status="active", executed=True)
                self.note("the declared stop command exited 0")
            elif code is not None:
                self.record["status"] = "failed"
                self.note(f"the declared stop command exited {code}")

    @staticmethod
    def _kill_tree(process):
        # Commands run in their own session (see _run), so the leader's pid
        # is the process-group id. Killing only the leader would leave a
        # wrapper script's children alive to act after the start command
        # has run, while cleanup still reported success.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (AttributeError, OSError):  # no process groups, or already gone
            try:
                process.kill()
            except OSError:
                pass

    def _end(self):
        if not self.stopper:
            return
        if self.stopper.poll() is None:
            self._kill_tree(self.stopper)
            self.stopper.wait()
        # Always start again, even if stopping failed: it may have half worked.
        try:
            self.starter = self._run("start_command")
        except OSError as exc:
            self.note(f"START COMMAND COULD NOT RUN: {exc.strerror}")

    def _cleanup(self):
        if not self.stopper:
            return True
        if not self.starter:
            return False
        try:
            code = self.starter.wait(COMMAND_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self._kill_tree(self.starter)
            self.starter.wait()
            self.note("START COMMAND TIMED OUT; the node may still be down")
            return False
        if code:
            self.note(f"START COMMAND EXITED {code}; the node may still be down")
        return code == 0


_INJECTORS = {"memory-pressure": MemoryPressure, "storage-sync": StorageSync,
              "node-stop": NodeStop}


def create(spec, scratch):
    return _INJECTORS[spec["type"]](spec, scratch) if spec else None
