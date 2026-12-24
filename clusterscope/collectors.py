"""Host metrics and wait-channel sampling from /proc, degrading gracefully."""

import re
import threading
import time
from collections import Counter
from pathlib import Path

PROC = Path("/proc")
_DATABASE_PROCESSES = {"yb-tserver", "yb-master", "postgres"}
# Whole disks only, so partitions are not counted twice.
_DISK = re.compile(r"(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


def _read(path):
    try:
        return Path(path).read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _meminfo():
    return {m[0]: int(m[1]) * 1024
            for m in re.findall(r"^([\w()]+):\s+(\d+) kB", _read(PROC / "meminfo") or "", re.M)}


def available_memory():
    """(total, available) bytes, honouring a cgroup v2 limit; (0, 0) if unknown."""
    info = _meminfo()
    total, available = info.get("MemTotal", 0), info.get("MemAvailable", 0)
    match = re.search(r"^0::(/.*)$", _read(PROC / "self/cgroup") or "", re.M)
    group = Path("/sys/fs/cgroup") / (match.group(1).strip("/") if match else "")
    try:
        limit, used = int(_read(group / "memory.max")), int(_read(group / "memory.current"))
        total, available = min(total, limit), min(available, max(0, limit - used))
    except (TypeError, ValueError):
        pass  # no limit, or no cgroup v2
    return total, available


class HostSampler(threading.Thread):
    """Samples once a second. `phase` is updated by the orchestrator."""

    def __init__(self, groups, stacks=False, interval=1.0):
        super().__init__(daemon=True, name="host-sampler")
        self.groups, self.stacks, self.interval = groups, stacks, interval
        self.phase = "baseline"
        self.samples, self.wait_channels = [], Counter()
        self.halt = threading.Event()
        self.begun = time.monotonic()
        self._cpu = self._vm = self._disk = None

    def run(self):
        self._sample()  # primes the counters; deltas need two readings
        while not self.halt.wait(self.interval):
            if self.groups:
                self.samples.append({"t": round(time.monotonic() - self.begun, 2),
                                     "phase": self.phase, **self._sample()})
            if self.stacks:
                self.wait_channels.update(_wait_channels())

    def stop(self):
        self.halt.set()
        if self.is_alive():
            self.join(3)

    def _sample(self):
        out = {}
        for group in self.groups:
            out.update(getattr(self, f"_{group}_metrics")())
        return out

    def _cpu_metrics(self):
        match = re.match(r"cpu +([\d ]+)", _read(PROC / "stat") or "")
        result = {"cpu_percent": None}
        if match:
            ticks = [int(x) for x in match.group(1).split()[:8]]
            if len(ticks) >= 5:  # a truncated read degrades to None, not a crash
                idle, total = ticks[3] + ticks[4], sum(ticks)
                if self._cpu and total > self._cpu[1]:
                    result["cpu_percent"] = round(
                        100 * (1 - (idle - self._cpu[0]) / (total - self._cpu[1])), 2)
                self._cpu = (idle, total)
        load = (_read(PROC / "loadavg") or "").split()
        try:
            result["load1"] = float(load[0]) if load else None
        except ValueError:
            result["load1"] = None
        return result

    def _memory_metrics(self):
        info = _meminfo()
        total, available = info.get("MemTotal"), info.get("MemAvailable")
        counters = dict(re.findall(r"^(pswpin|pswpout) (\d+)", _read(PROC / "vmstat") or "", re.M))
        swapped = sum(map(int, counters.values())) if counters else None
        previous, self._vm = self._vm, swapped
        return {
            "memory_available_percent":
                round(100 * available / total, 2) if total and available is not None else None,
            "swap_pages": swapped - previous if None not in (swapped, previous) else None,
        }

    def _disk_metrics(self):
        text = _read(PROC / "diskstats")
        result = {"write_await_ms": None}
        if text:
            rows = [r.split() for r in text.splitlines()]
            rows = [r for r in rows if len(r) > 10 and _DISK.match(r[2])
                    and r[7].isdigit() and r[10].isdigit()]
            writes, busy = sum(int(r[7]) for r in rows), sum(int(r[10]) for r in rows)
            if self._disk and writes > self._disk[0]:
                result["write_await_ms"] = round(
                    (busy - self._disk[1]) / (writes - self._disk[0]), 3)
            self._disk = (writes, busy)
        return result

    def _pressure_metrics(self):
        result = {}
        for name in ("cpu", "memory", "io"):
            match = re.search(r"^some avg10=([\d.]+)", _read(PROC / "pressure" / name) or "", re.M)
            result[f"psi_{name}_some_avg10"] = float(match.group(1)) if match else None
        return result


def _wait_channels():
    """Where local database threads are sleeping. A cheap relative of stack sampling."""
    found = Counter()
    for comm in PROC.glob("[0-9]*/comm"):
        name = (_read(comm) or "").strip()
        if name in _DATABASE_PROCESSES:
            for task in comm.parent.glob("task/*"):
                wchan = (_read(task / "wchan") or "").strip()
                found[f"{name}:{wchan if wchan not in ('', '0') else 'running-or-hidden'}"] += 1
    return found


def summarize_host(samples):
    """Mean of each metric for each phase; None where nothing was readable."""
    summary = {}
    for phase in dict.fromkeys(s["phase"] for s in samples):
        rows = [s for s in samples if s["phase"] == phase]
        summary[phase] = {}
        for key in rows[0]:
            if key not in ("t", "phase"):
                values = [r[key] for r in rows if r[key] is not None]
                summary[phase][key] = round(sum(values) / len(values), 3) if values else None
    return summary
