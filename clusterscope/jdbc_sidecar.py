"""Interface stub for a possible JDBC sidecar. NOT IMPLEMENTED; see docs/jdbc-sidecar.md.

Nothing in ClusterScope uses this module. It fixes the shape of the interface, so
that the design can be discussed. Every method raises NotImplementedError.
"""

from dataclasses import dataclass
from typing import Protocol

GATED = ("the JDBC sidecar is a design only and is not implemented; it is gated on real users "
         "needing a JDBC-only feature (see docs/jdbc-sidecar.md)")


@dataclass(frozen=True)
class SidecarTarget:
    """Where to connect. Deliberately has no password field."""

    jdbc_url: str
    user: str
    driver_class: str = "org.postgresql.Driver"


@dataclass(frozen=True)
class SidecarRequest:
    workload: str
    connections: int
    allow_writes: bool = False


@dataclass(frozen=True)
class SidecarSample:
    """One second of results. `source` must never be 'simulated', 'ysql' or 'tcp-probe'."""

    t: int
    attempts: int
    errors: int
    latencies_ms: tuple[float, ...]
    source: str = "jdbc"


class Sidecar(Protocol):
    def start(self, target: SidecarTarget, request: SidecarRequest) -> None: ...

    def sample(self, t: int) -> SidecarSample: ...

    def close(self) -> None: ...


class JdbcSidecar:
    """Placeholder for a Sidecar. It returns no results, so it cannot return fake ones."""

    def start(self, target: SidecarTarget, request: SidecarRequest) -> None:
        raise NotImplementedError(GATED)

    def sample(self, t: int) -> SidecarSample:
        raise NotImplementedError(GATED)

    def close(self) -> None:
        raise NotImplementedError(GATED)
