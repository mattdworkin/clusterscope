"""Evidence bundle: a directory sealed by a manifest of SHA-256 checksums."""

import csv
import hashlib
import io
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

MANIFEST = "manifest.json"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class Bundle:
    def __init__(self, out, name):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base, suffix = Path(out) / f"{name}-{stamp}", 1
        self.path = base
        while True:
            try:
                self.path.mkdir(parents=True)
                break
            except FileExistsError:
                if not self.path.is_dir():
                    raise
                suffix += 1
                self.path = base.with_name(f"{base.name}-{suffix}")
        self.run_id = self.path.name
        self.tmp = (self.path / "tmp").resolve()

    def write_text(self, relative, text):
        target = self.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".partial")
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, target)

    def write_json(self, relative, data):
        self.write_text(relative, json.dumps(data, indent=2, allow_nan=False) + "\n")

    def write_csv(self, relative, rows):
        if not rows:
            return
        # First-seen field order, without rescanning the list per row
        # (latency.csv can hold one row per sample).
        fields = list(dict.fromkeys(key for row in rows for key in row))
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=fields, lineterminator="\n",
                                extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, sort_keys=True)
                             if isinstance(value, (dict, list)) else value
                             for key, value in row.items()})
        self.write_text(relative, out.getvalue())

    def seal(self, manifest):
        shutil.rmtree(self.tmp, ignore_errors=True)
        manifest["checksums"] = {name: sha256(self.path / name) for name in _files(self.path)}
        self.write_json(MANIFEST, manifest)


def _files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                  if p.is_file() and p.relative_to(root).as_posix() != MANIFEST)


def read_manifest(path):
    return json.loads((Path(path) / MANIFEST).read_text(encoding="utf-8"))


def verify(path):
    """Return a list of integrity problems; an empty list means intact."""
    root = Path(path)
    try:
        expected = read_manifest(root)["checksums"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"{MANIFEST} is missing or unreadable ({type(exc).__name__})"]
    if not isinstance(expected, dict):
        return [f"{MANIFEST} has no checksum map"]
    present, problems = set(_files(root)), []
    # Only names found by listing the bundle are opened, so "../x" cannot escape it.
    for name, digest in expected.items():
        if name not in present:
            problems.append(f"missing file: {name}")
            continue
        try:
            actual = sha256(root / name)
        except OSError as exc:
            # Listed a moment ago but unreadable now (permissions, a race
            # with deletion, an I/O error): that is an integrity problem
            # to report, not a traceback out of verify/compare.
            problems.append(f"unreadable file: {name} ({type(exc).__name__})")
            continue
        if actual != digest:
            problems.append(f"checksum mismatch: {name}")
    problems += [f"file not in manifest: {name}" for name in sorted(present - set(expected))]
    return problems
