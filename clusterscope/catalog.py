"""Workload and fault catalogs, and the hard safety caps."""

WORKLOADS = {
    "ysql-insert": "Single-row INSERTs over persistent connections (write path, WAL).",
    "ysql-update": "Single-row UPDATEs by primary key (read-modify-write).",
    "ysql-point-select": "Primary-key SELECTs (read path).",
    "connection-churn": "Connect, run one trivial query, disconnect (backend start cost).",
}
WRITE_WORKLOADS = {"ysql-insert", "ysql-update"}

FAULTS = {
    "memory-pressure": "Really allocates memory in a child process on the ClusterScope host.",
    "storage-sync": "Really issues write+fsync to a size-capped scratch file in the bundle.",
    "node-stop": "Runs only the stop/start commands declared in the scenario.",
}

# Hard caps. There is intentionally no flag or scenario key to raise these.
MAX_ALLOCATE_PERCENT = 80
MAX_FAULT_SECONDS = 15 * 60
MAX_WORKLOAD_SECONDS = 60 * 60
MAX_CONNECTIONS = 1000
MAX_NODES = 32
MAX_SCRATCH_MB = 1024
ENGINES = ("auto", "ysql", "tcp-probe", "simulate")
