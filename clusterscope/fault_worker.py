"""Child process that applies real pressure. Started by faults.py, never by hand.

Independent safety nets: its own deadline, exit when the parent disappears, and
(for memory) first in line for the kernel OOM killer plus a free-memory floor.
Progress is reported as JSON lines on stdout.
"""

import ctypes
import json
import os
import signal
import sys
import time

from .collectors import available_memory

MB = 1024 * 1024


def emit(**event):
    print(json.dumps(event), flush=True)


def arm(parent):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass  # not Linux; the alive() poll below still covers this
    if os.getppid() != parent:
        sys.exit(1)


def memory(target, alive):
    try:
        with open("/proc/self/oom_score_adj", "w") as handle:
            handle.write("1000")
    except OSError:
        pass
    total, _ = available_memory()
    floor = max(64 * MB, total // 10)
    chunks, held = [], 0
    while held < target and alive():
        size = min(16 * MB, target - held)
        if available_memory()[1] - size < floor:
            emit(event="floor", detail="stopped early to keep 10% of memory free")
            break
        chunk = bytearray(size)
        chunk[::4096] = b"\x01" * len(range(0, size, 4096))  # touch each page
        chunks.append(chunk)
        held += size
    if not held:
        sys.exit(3)
    emit(event="active", allocated_bytes=held)
    while alive():
        time.sleep(0.2)
        if available_memory()[1] < floor // 2:
            emit(event="floor", detail="released early: host memory ran low")
            sys.exit(3)


def storage(path, limit, alive):
    block = os.urandom(64 * 1024)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.unlink(path)  # the kernel reclaims the space however this process ends
        emit(event="active")
        window, reported = [], time.monotonic()
        offset = 0
        while alive():
            if offset + len(block) > limit:
                offset = 0
            os.pwrite(descriptor, block, offset)
            offset += len(block)
            start = time.perf_counter()
            os.fsync(descriptor)
            window.append((time.perf_counter() - start) * 1000)
            if time.monotonic() - reported >= 0.5:
                emit(event="fsync", count=len(window),
                     mean_ms=round(sum(window) / len(window), 3), max_ms=round(max(window), 3))
                window, reported = [], time.monotonic()
    finally:
        os.close(descriptor)


def main():
    kind, parent, seconds = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
    arm(parent)
    deadline = time.monotonic() + seconds

    def alive():
        return time.monotonic() < deadline and os.getppid() == parent

    if kind == "memory":
        memory(int(sys.argv[4]), alive)
    else:
        storage(sys.argv[5], int(sys.argv[4]), alive)


if __name__ == "__main__":
    main()
