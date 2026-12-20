"""Scenario loading, validation and normalization."""

import copy
import re
import shlex
from pathlib import Path

from . import catalog, miniyaml
from .pgwire import SSLMODES, VERIFY_MODES

MODES = ("local-lab", "attach", "simulate")
SNAPSHOT_PHASES = ["before", "during", "after"]
HOST_GROUPS = ["cpu", "memory", "disk", "pressure"]
DEFAULT_YSQL_PORT = 5433

_SECTIONS = {
    "cluster": {"mode", "nodes", "version", "hosts", "user", "database", "profile",
                "allow_writes", "sslmode", "sslrootcert"},
    "workload": {"type", "engine", "connections", "duration", "ramp", "seed"},
    "fault": {"type", "target_node", "allocate_percent", "max_mb", "size_mb",
              "start_after", "duration", "stop_command", "start_command"},
    "capture": {"snapshots", "host_metrics", "stack_sampling"},
    "thresholds": {"p99_latency_ms", "error_rate_percent"},
}
# Which optional fault keys make sense for which fault.
_FAULT_KEYS = {
    "memory-pressure": {"allocate_percent", "max_mb"},
    "storage-sync": {"size_mb"},
    "node-stop": {"stop_command", "start_command"},
}
_UNITS = {"h": 3600, "m": 60, "s": 1}


class ScenarioError(ValueError):
    """Carries every problem found, not only the first."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


def parse_duration(value):
    """'10m', '1m30s', '5s' or a whole number of seconds -> int seconds."""
    if isinstance(value, bool):
        raise ValueError("not a duration")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("duration must not be negative")
        return value
    if isinstance(value, str) and re.fullmatch(r"(\d+h)?(\d+m)?(\d+s)?", value) and value:
        return sum(int(n) * _UNITS[u] for n, u in re.findall(r"(\d+)([hms])", value))
    raise ValueError("expected a duration in whole seconds, such as 30s, 10m or 1m30s")


def parse_host(text):
    """'host', 'host:port' or '[v6]:port' -> (host, port). Credentials are refused."""
    match = isinstance(text, str) and re.fullmatch(
        r"(?:\[([0-9A-Fa-f:]+)\]|([A-Za-z0-9._-]+))(?::(\d{1,5}))?", text)
    if not match:
        raise ValueError("expected host or host:port (no scheme, path or credentials)")
    port = int(match.group(3) or DEFAULT_YSQL_PORT)
    if not 1 <= port <= 65535:
        raise ValueError("port out of range")
    return match.group(1) or match.group(2), port


class _Checker:
    def __init__(self):
        self.errors = []

    def error(self, path, message):
        self.errors.append(f"{path}: {message}")

    def number(self, section, data, key, low, high, default=None, integer=True, required=False):
        path, value = f"{section}.{key}", data.get(key)
        if value is None:
            if required:
                self.error(path, "required field is missing")
            return default
        kinds = int if integer else (int, float)
        if isinstance(value, bool) or not isinstance(value, kinds):
            self.error(path, f"expected {'an integer' if integer else 'a number'}")
            return default
        if not low <= value <= high:
            self.error(path, f"must be between {low} and {high}, got {value}")
            return default
        return value

    def duration(self, section, data, key, low, high, default=None):
        path, value = f"{section}.{key}", data.get(key)
        if value is None:
            if default is None:
                self.error(path, "required field is missing")
            return default
        try:
            seconds = parse_duration(value)
        except ValueError as exc:
            self.error(path, str(exc))
            return default
        if not low <= seconds <= high:
            self.error(path, f"must be between {low}s and {high}s, got {seconds}s")
            return default
        return seconds

    def choice(self, section, data, key, allowed):
        path, value = f"{section}.{key}", data.get(key)
        if value is None:
            self.error(path, "required field is missing")
        elif not isinstance(value, str) or value not in allowed:
            self.error(path, f"unknown value {value!r}; expected one of: {', '.join(allowed)}")
        else:
            return value
        return None

    def flag_or_list(self, data, key, allowed, default):
        value = data.get(key)
        if value is None:
            value = default
        if isinstance(value, bool):
            return list(allowed) if value else []
        if isinstance(value, list) and all(isinstance(v, str) and v in allowed for v in value):
            return [v for v in allowed if v in value]
        self.error(f"capture.{key}", f"expected true, false or a list from: {', '.join(allowed)}")
        return []


def validate(raw):
    """Return a normalized scenario (durations in seconds) or raise ScenarioError."""
    if not isinstance(raw, dict):
        raise ScenarioError(["scenario file must be a map of keys to values"])
    check = _Checker()
    for key in raw:
        if key != "scenario" and key not in _SECTIONS:
            check.error(key, "unknown top-level key")

    sections = {}
    for name, allowed in _SECTIONS.items():
        value = raw.get(name)
        if value is None:
            if name in ("cluster", "workload"):
                check.error(name, "required section is missing")
            value = {}
        elif not isinstance(value, dict):
            check.error(name, "expected a map")
            value = {}
        # Report unknown keys by name only: their values could be credentials.
        for key in value:
            if key not in allowed:
                check.error(f"{name}.{key}", "unknown key")
        sections[name] = value

    name = raw.get("scenario")
    if name is None:
        check.error("scenario", "required field is missing")
    elif not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        check.error("scenario", "must be 1-64 letters, digits, '.', '_' or '-', and start "
                                "with a letter or digit")

    result = {
        "scenario": name,
        "cluster": _cluster(check, sections["cluster"]),
        "workload": _workload(check, sections["workload"]),
        "fault": None,
        "capture": {
            "snapshots": check.flag_or_list(sections["capture"], "snapshots", SNAPSHOT_PHASES, True),
            "host_metrics": check.flag_or_list(sections["capture"], "host_metrics", HOST_GROUPS, True),
            "stack_sampling": sections["capture"].get("stack_sampling"),
        },
        "thresholds": {
            "p99_latency_ms": check.number("thresholds", sections["thresholds"],
                                           "p99_latency_ms", 0, 1e7, integer=False),
            "error_rate_percent": check.number("thresholds", sections["thresholds"],
                                               "error_rate_percent", 0, 100, integer=False),
        },
    }
    if result["capture"]["stack_sampling"] is None:
        result["capture"]["stack_sampling"] = False
    if not isinstance(result["capture"]["stack_sampling"], bool):
        check.error("capture.stack_sampling", "expected true or false")
    total = result["workload"]["duration"]
    if total is not None and result["workload"]["ramp"] >= total:
        check.error("workload.ramp", "must be shorter than workload.duration")
    engine, mode = result["workload"]["engine"], result["cluster"]["mode"]
    if engine in ("ysql", "tcp-probe") and mode == "simulate":
        check.error("workload.engine", f"{engine} requires cluster.mode local-lab or attach")
    if engine == "simulate" and mode != "simulate":
        check.error("workload.engine", "simulate requires cluster.mode simulate; "
                                       "use --simulate for a one-off override")
    if raw.get("fault") is not None:
        result["fault"] = _fault(check, sections["fault"], result)
    if check.errors:
        raise ScenarioError(check.errors)
    return result


def _cluster(check, data):
    hosts = data.get("hosts")
    if hosts is None:
        hosts = []
    elif not isinstance(hosts, list):
        check.error("cluster.hosts", "expected a list")
        hosts = []
    for host in hosts:
        try:
            parse_host(host)
        except ValueError as exc:
            check.error("cluster.hosts", str(exc))
    version = data.get("version")
    if version is not None and not isinstance(version, str):
        # 2.20 would silently become 2.2 and falsify the evidence.
        check.error("cluster.version", 'must be a quoted string, such as "2.20"')
    elif version is not None and not re.fullmatch(r"[\w.+-]{1,64}", version):
        check.error("cluster.version", "contains unexpected characters")
    text = {}
    for key in ("user", "database", "profile", "sslrootcert"):
        value = data.get(key)
        if value is not None and not (isinstance(value, str) and value.strip()
                                      and not re.search(r"[\x00-\x1f\x7f]", value)):
            check.error(f"cluster.{key}", "expected a non-empty string")
            value = None
        text[key] = value.strip() if isinstance(value, str) else None
    allow_writes = data.get("allow_writes", False)
    if not isinstance(allow_writes, bool):
        check.error("cluster.allow_writes", "expected true or false")
        allow_writes = False
    sslmode = data.get("sslmode", "prefer")
    if sslmode not in SSLMODES:
        check.error("cluster.sslmode", f"expected one of: {', '.join(SSLMODES)}")
        sslmode = "prefer"
    if text["sslrootcert"] and sslmode not in VERIFY_MODES:
        # libpq would quietly verify anyway; say what is meant instead.
        check.error("cluster.sslrootcert", "needs sslmode verify-ca or verify-full")
    return {
        "mode": check.choice("cluster", data, "mode", MODES),
        "nodes": check.number("cluster", data, "nodes", 1, catalog.MAX_NODES, required=True),
        "version": version,
        "hosts": hosts,
        **text,
        "allow_writes": allow_writes,
        "sslmode": sslmode,
    }


def _workload(check, data):
    engine = data.get("engine", "auto")
    if engine not in catalog.ENGINES:
        check.error("workload.engine",
                    f"unknown value {engine!r}; expected one of: {', '.join(catalog.ENGINES)}")
        engine = "auto"
    return {
        "type": check.choice("workload", data, "type", catalog.WORKLOADS),
        "engine": engine,
        "connections": check.number("workload", data, "connections", 1,
                                    catalog.MAX_CONNECTIONS, required=True),
        "duration": check.duration("workload", data, "duration", 3, catalog.MAX_WORKLOAD_SECONDS),
        "ramp": check.duration("workload", data, "ramp", 0, catalog.MAX_WORKLOAD_SECONDS, 0),
        "seed": check.number("workload", data, "seed", 0, 2**31, 42),
    }


def _target_node(check, value, nodes):
    if value is None:
        check.error("fault.target_node", "required field is missing")
    elif isinstance(value, list):
        check.error("fault.target_node", "only one node may be targeted")
    else:
        match = re.fullmatch(r"(?:node-?)?(\d+)", str(value))
        number = int(match.group(1)) if match and not isinstance(value, bool) else 0
        if number >= 1 and (nodes is None or number <= nodes):
            return number
        check.error("fault.target_node", f"must name one node, 1 to {nodes} (or node-1, ...)")
    return None


def _fault(check, data, scenario):
    workload = scenario["workload"]
    kind = check.choice("fault", data, "type", catalog.FAULTS)
    fault = {
        "type": kind,
        "target_node": _target_node(check, data.get("target_node"), scenario["cluster"]["nodes"]),
        "start_after": check.duration("fault", data, "start_after", 1, catalog.MAX_WORKLOAD_SECONDS),
        "duration": check.duration("fault", data, "duration", 2, catalog.MAX_FAULT_SECONDS),
    }
    if kind:
        for keys in _FAULT_KEYS.values():
            for key in keys & set(data):
                if data[key] is not None and key not in _FAULT_KEYS[kind]:
                    check.error(f"fault.{key}", f"does not apply to {kind}")
    if kind == "memory-pressure":
        fault["allocate_percent"] = check.number(
            "fault", data, "allocate_percent", 1, catalog.MAX_ALLOCATE_PERCENT, required=True)
        fault["max_mb"] = check.number("fault", data, "max_mb", 1, 1024 * 1024)
    elif kind == "storage-sync":
        fault["size_mb"] = check.number("fault", data, "size_mb", 1, catalog.MAX_SCRATCH_MB, 64)
    elif kind == "node-stop":
        for key in ("stop_command", "start_command"):
            fault[key] = _command(check, key, data.get(key))
        if bool(data.get("stop_command")) != bool(data.get("start_command")):
            check.error("fault", "stop_command and start_command must be declared together, "
                                 "so that a stopped node can always be started again")

    begin, length, total = fault["start_after"], fault["duration"], workload["duration"]
    if begin is not None and workload["ramp"] >= begin:
        check.error("fault.start_after", "must be later than workload.ramp, to leave a baseline")
    if None not in (begin, length, total) and begin + length >= total:
        check.error("fault", "start_after + duration must be less than workload.duration, "
                             "to leave a recovery window")
    return fault


def _command(check, key, value):
    if value is None:
        return None
    if isinstance(value, str) and value.strip():
        try:
            shlex.split(value)
            return value
        except ValueError:
            pass
    check.error(f"fault.{key}", "expected a command as a well-formed, non-empty string")
    return None


def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ScenarioError([f"cannot read {path}: {exc}"]) from None
    try:
        spec = validate(miniyaml.loads(text))
        for key in ("profile", "sslrootcert"):  # relative to the scenario file
            value = spec["cluster"].get(key)
            if value and not Path(value).expanduser().is_absolute():
                spec["cluster"][key] = str(Path(path).parent / value)
            elif value:
                spec["cluster"][key] = str(Path(value).expanduser())
        rootcert = spec["cluster"].get("sslrootcert")
        if rootcert and not Path(rootcert).is_file():
            raise ScenarioError([f"cluster.sslrootcert: {rootcert} is not a file"])
        return spec
    except miniyaml.YamlError as exc:
        raise ScenarioError([f"YAML: {exc}"]) from None


def redacted(scenario):
    """Copy that is safe to store: command arguments may contain credentials."""
    safe = copy.deepcopy(scenario)
    for key in ("stop_command", "start_command"):
        if safe["fault"] and safe["fault"].get(key):
            safe["fault"][key] = "<declared; redacted>"
    return safe
