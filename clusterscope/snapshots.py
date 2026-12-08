"""Cluster snapshots: modelled when simulating, yb-master's HTTP API when attached."""

import json
import urllib.request
from http.client import HTTPException

from .bundle import utc_now
from .scenario import parse_host
from .workload import SIMULATED

MASTER_PORT = 7000
MAX_BYTES = 4 * 1024 * 1024


def _fetch(host):
    name = f"[{host}]" if ":" in host else host
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://{name}:{MASTER_PORT}/api/v1/tablet-servers"
    with opener.open(url, timeout=1.5) as response:
        return json.loads(response.read(MAX_BYTES))


def normalize_tablet_servers(payload):
    """Map yb-master's /api/v1/tablet-servers to our node schema; absent -> None."""
    nodes = []
    for group in payload.values():
        for name, info in (group.items() if isinstance(group, dict) else ()):
            if not isinstance(info, dict):
                continue
            rates = [info[k] for k in ("read_ops_per_sec", "write_ops_per_sec")
                     if isinstance(info.get(k), (int, float))]
            nodes.append({
                "name": name,
                "alive": info["status"] == "ALIVE" if "status" in info else None,
                "cpu_percent": None, "memory_used_percent": None, "fsync_avg_ms": None,
                "tablet_leaders": info.get("user_tablets_leaders"),
                "ops_per_sec": round(sum(rates), 2) if rates else None,
            })
    return nodes


def capture(scenario, engine, when):
    simulated = engine.source == SIMULATED
    snapshot = {"when": when, "captured_at": utc_now(), "simulated": simulated,
                "status": "unavailable", "source": None, "nodes": [], "statements": [],
                "sessions": None, "notes": []}
    if simulated:
        snapshot.update(status="ok", source="simulated model", **engine.cluster_state())
        return snapshot
    for host in scenario["cluster"]["hosts"]:
        name = parse_host(host)[0]
        try:
            nodes = normalize_tablet_servers(_fetch(name))
        except (OSError, ValueError, AttributeError, HTTPException) as exc:
            snapshot["notes"].append(f"yb-master API on {name}: {type(exc).__name__}")
            continue
        if nodes:
            snapshot.update(status="ok", source="yb-master /api/v1/tablet-servers", nodes=nodes)
            break
    snapshot["notes"].append("Node CPU, memory, fsync, session and statement data need a "
                             "database driver or node agent, which v1 does not have.")
    return snapshot
