"""Connection profiles, and their exchange with DBeaver. Passwords are never read or written.

A profile holds exactly: name, host, port, database, user, driver. Both readers copy
those fields by name, so anything else in a file (passwords included) is dropped.
"""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

from .scenario import DEFAULT_YSQL_PORT, parse_host

FIELDS = ("name", "host", "port", "database", "user", "driver")
DEFAULT_DRIVER = "postgres-jdbc"


class ProfileError(ValueError):
    """The message never includes file contents, which could hold credentials."""


def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ProfileError(f"cannot read {path}: {exc.strerror}") from None
    except ValueError:
        raise ProfileError(f"{path} is not valid JSON") from None
    if not isinstance(data, dict):
        raise ProfileError(f"{path} must contain a JSON object")
    return data


def _text(value):
    return value.strip() or None if isinstance(value, str) else None


def address(profile):
    """The profile's host as a scenario host entry."""
    host = f"[{profile['host']}]" if ":" in profile["host"] else profile["host"]
    return f"{host}:{profile['port']}"


def _profile(data):
    """Keep the known fields only, and check them."""
    profile = {key: _text(data.get(key)) for key in FIELDS}
    port = DEFAULT_YSQL_PORT if data.get("port") in (None, "") else data["port"]
    if isinstance(port, bool) or not re.fullmatch(r"\d{1,5}", str(port)):
        raise ProfileError("the port must be a number")
    profile["port"] = int(port)
    if not profile["name"] or not profile["host"]:
        raise ProfileError("a profile needs a name and a host")
    for key in ("name", "database", "user", "driver"):
        if profile[key] and not re.fullmatch(r"[^\x00-\x1f\x7f]{1,128}", profile[key]):
            raise ProfileError(f"the {key} contains unexpected characters or is too long")
    try:
        parse_host(address(profile))
    except ValueError as exc:
        raise ProfileError(f"the host is not usable: {exc}") from None
    profile["driver"] = profile["driver"] or DEFAULT_DRIVER
    return profile


def load(path):
    """Read a ClusterScope profile."""
    try:
        return _profile(_read(path))
    except ProfileError as exc:
        raise ProfileError(f"{exc} ({path})") from None


def _from_url(url):
    """Parts of jdbc:postgresql://host:port/database?user=x. A password is dropped."""
    match = re.match(r"jdbc:[\w:]+://([^/?]*)(?:/([^?]*))?(?:\?(.*))?", url or "", re.S)
    if not match:
        return {}
    server = match.group(1).rpartition("@")[2].split(",")[0]
    parts = re.fullmatch(r"(?:\[([^\]]+)\]|([^:]*))(?::(\d+))?", server)
    return {"host": (parts.group(1) or parts.group(2)) if parts else None,
            "port": (parts.group(3) or 5432) if parts else None,  # the JDBC driver's default
            "database": unquote(match.group(2) or ""),
            "user": parse_qs(match.group(3) or "").get("user", [None])[0]}


def from_dbeaver(data):
    """Parse a DBeaver data-sources.json object -> (profiles, warnings)."""
    connections = data.get("connections")
    if not isinstance(connections, dict):
        raise ProfileError("not a DBeaver data-sources.json: it has no 'connections' map")
    profiles, warnings = [], []
    for key, entry in connections.items():
        entry = entry if isinstance(entry, dict) else {}
        config = entry.get("configuration")
        config = config if isinstance(config, dict) else {}
        name, url = _text(entry.get("name")) or key, _text(config.get("url")) or ""
        kind = f"{entry.get('provider')} {entry.get('driver')} {url.partition('//')[0]}".lower()
        if "postgres" not in kind and "yugabyte" not in kind:
            warnings.append(f"skipped {name!r}: not a PostgreSQL or YugabyteDB connection")
            continue
        fallback = _from_url(url)
        merged = {k: config.get(k) or fallback.get(k) for k in ("host", "port", "database", "user")}
        # DBeaver omits fields left at their defaults.
        merged["port"] = merged["port"] or (DEFAULT_YSQL_PORT if "yugabyte" in kind else 5432)
        try:
            profiles.append(_profile({"name": name, "driver": entry.get("driver"), **merged}))
        except ProfileError as exc:
            warnings.append(f"skipped {name!r}: {exc}")
            continue
        handlers = config.get("handlers")
        for handler, settings in (handlers.items() if isinstance(handlers, dict) else ()):
            if isinstance(settings, dict) and settings.get("enabled") \
                    and ("tunnel" in handler or "proxy" in handler):
                warnings.append(f"{name!r} uses a tunnel or proxy in DBeaver, which ClusterScope "
                                "does not; check that its host is the right one")
    return profiles, warnings


def to_dbeaver(profile):
    """A DBeaver data-sources.json object with this one connection and no password."""
    profile = _profile(profile)
    database = profile["database"] or ""
    config = {"host": profile["host"], "port": str(profile["port"]), "database": database,
              "url": f"jdbc:postgresql://{address(profile)}/{quote(database, safe='')}",
              "configurationType": "MANUAL", "type": "dev", "auth-model": "native"}
    if profile["user"]:
        config["user"] = profile["user"]
    return {"folders": {}, "connections": {f"clusterscope-{slug(profile['name'])}": {
        "provider": "postgresql", "driver": profile["driver"], "name": profile["name"],
        "save-password": False, "configuration": config}}}


def slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:64] or "profile"


def _write_new(path, data):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive: never overwrite, least of all DBeaver's own data-sources.json.
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
    except FileExistsError:
        raise ProfileError(f"{path} already exists; nothing was overwritten") from None
    except OSError as exc:
        raise ProfileError(f"cannot write {path}: {exc.strerror}") from None
    return path


def import_file(path, name=None, out="profiles"):
    """Write one profile file per connection -> (paths, warnings)."""
    found, warnings = from_dbeaver(_read(path))
    if name is not None:
        names = [p["name"] for p in found]
        found = [p for p in found if p["name"] == name]
        if not found:
            raise ProfileError(f"no usable connection is named {name!r}; "
                               f"found: {', '.join(names) or 'none'}")
        warnings = [w for w in warnings if repr(name) in w]
    if not found:
        raise ProfileError("no usable connection found" + "".join(f"; {w}" for w in warnings))
    targets = [Path(out) / f"{slug(p['name'])}.json" for p in found]
    for target in targets:  # check all before writing any
        if target.exists() or targets.count(target) > 1:
            raise ProfileError(f"{target} already exists or is needed twice; nothing was written. "
                               "Use --name or --out")
    return [_write_new(t, p) for t, p in zip(targets, found)], warnings


def export_file(path, out):
    return _write_new(out, to_dbeaver(load(path)))
