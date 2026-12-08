"""DBeaver profile exchange and DBeaver-friendly evidence bundles."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
from helpers import quiet, spec  # noqa: E402

from clusterscope import bundle, orchestrator, profiles  # noqa: E402

DBEAVER = {"connections": {
    "pg-1": {"provider": "postgresql", "driver": "postgres-jdbc", "name": "lab",
             "save-password": True,
             "configuration": {"host": "db.example", "port": "5433", "database": "yugabyte",
                               "user": "alice", "password": "never-copy-me",
                               "url": "jdbc:postgresql://db.example:5433/yugabyte"}},
    "my-1": {"provider": "mysql", "driver": "mysql8", "name": "other",
             "configuration": {"host": "db.example", "port": "3306"}},
}}


class ProfileTests(unittest.TestCase):
    def test_import_strips_password_and_skips_non_postgres(self):
        found, warnings = profiles.from_dbeaver(DBEAVER)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["host"], "db.example")
        self.assertNotIn("never-copy-me", json.dumps(found))
        self.assertTrue(any("not a PostgreSQL" in w for w in warnings))

    def test_round_trip_through_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "data-sources.json")
            source.write_text(json.dumps(DBEAVER))
            paths, _ = profiles.import_file(source, out=Path(tmp, "profiles"))
            self.assertEqual(profiles.load(paths[0])["user"], "alice")
            exported = profiles.export_file(paths[0], Path(tmp, "out.json"))
            text = exported.read_text()
            self.assertNotIn("never-copy-me", text)
            again, _ = profiles.from_dbeaver(json.loads(text))
            self.assertEqual(again[0]["database"], "yugabyte")
            with self.assertRaises(profiles.ProfileError):  # never overwrite
                profiles.export_file(paths[0], exported)


class EvidenceTests(unittest.TestCase):
    def test_bundle_has_sqlite_csvs_and_dbeaver_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = orchestrator.Orchestrator(
                spec(workload={"duration": "3s", "ramp": 0}, fault=None),
                tmp, log=quiet)
            path = runner.run()
            self.assertEqual(bundle.verify(path), [])
            db = sqlite3.connect(f"file:{path / 'evidence/evidence.sqlite'}?mode=ro",
                                 uri=True)
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"run", "samples", "phases", "thresholds", "diagnosis",
                             "snapshots", "operations", "artifacts"} <= tables)
            self.assertGreater(db.execute(
                "SELECT SUM(attempts) FROM operations").fetchone()[0], 0)
            self.assertGreater(db.execute(
                "SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 3)
            self.assertEqual(db.execute(
                "SELECT DISTINCT simulated FROM samples").fetchall(), [(1,)])
            db.close()
            for name in ("evidence/DBEAVER.md", "evidence/queries.sql",
                         "evidence/samples.csv", "evidence/phases.csv",
                         "evidence/operations.csv", "evidence/artifacts.csv"):
                self.assertTrue((path / name).exists(), name)
            self.assertIn("SIMULATED", (path / "evidence/DBEAVER.md").read_text())


if __name__ == "__main__":
    unittest.main()
