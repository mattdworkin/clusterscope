import copy

from clusterscope import scenario

RAW = {
    "scenario": "fast",
    "cluster": {"mode": "simulate", "nodes": 3},
    "workload": {"type": "ysql-insert", "connections": 8, "duration": "9s", "ramp": "1s"},
    "fault": {"type": "memory-pressure", "target_node": 2, "allocate_percent": 60,
              "max_mb": 16, "start_after": "3s", "duration": "3s"},
    "thresholds": {"p99_latency_ms": 20, "error_rate_percent": 1.0},
}


def raw(**sections):
    """A valid scenario with whole sections merged, replaced, or (None) removed."""
    data = copy.deepcopy(RAW)
    for name, value in sections.items():
        if isinstance(value, dict) and isinstance(data.get(name), dict):
            data[name].update(value)
        else:
            data[name] = value
    return data


def spec(**sections):
    return scenario.validate(raw(**sections))


def quiet(*args):
    pass
