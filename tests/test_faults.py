"""Fault cleanup: declared commands must not outlive the fault."""

import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from clusterscope.faults import NodeStop

# A stop command that is really a wrapper: it spawns a child (which could
# still be stopping the node) and then hangs, so the fault ends while the
# command tree is alive.
WRAPPER = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
with open(sys.argv[1], "w") as handle:
    handle.write(str(child.pid))
time.sleep(30)
"""


def is_running(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"  # a zombie is dead; its reaper is init, not us


@unittest.skipUnless(hasattr(os, "killpg") and Path("/proc").exists(),
                     "needs POSIX process groups and /proc")
class NodeStopCleanup(unittest.TestCase):
    def test_hung_stop_command_tree_is_killed_before_restart(self):
        with tempfile.TemporaryDirectory() as scratch:
            wrapper = Path(scratch, "wrapper.py")
            wrapper.write_text(WRAPPER)
            pid_file = Path(scratch, "child.pid")
            fault = NodeStop(
                {"type": "node-stop", "target_node": 1,
                 "stop_command": f"{sys.executable} {wrapper} {pid_file}",
                 "start_command": "true"},
                scratch)
            fault.start()
            deadline = time.monotonic() + 10
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "wrapper never spawned its child")
            child_pid = int(pid_file.read_text())
            self.addCleanup(lambda: is_running(child_pid)
                            and os.kill(child_pid, signal.SIGKILL))
            self.assertTrue(is_running(child_pid))

            self.assertTrue(fault.cleanup())
            deadline = time.monotonic() + 10
            while is_running(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(is_running(child_pid),
                             "stop command's child survived cleanup and could "
                             "still act after the start command ran")


if __name__ == "__main__":
    unittest.main()
