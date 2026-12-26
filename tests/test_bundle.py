import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clusterscope import bundle


class VerifyTests(unittest.TestCase):
    def make_bundle(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "a.txt").write_text("hi", encoding="utf-8")
        (root / bundle.MANIFEST).write_text(
            json.dumps({"checksums": {"a.txt": bundle.sha256(root / "a.txt")}}),
            encoding="utf-8")
        return root

    def test_intact_bundle_has_no_problems(self):
        self.assertEqual(bundle.verify(self.make_bundle()), [])

    def test_unreadable_file_is_a_problem_not_an_exception(self):
        # Permissions, deletion between listing and hashing, or an I/O
        # error all surface as OSError from sha256; verify() promises a
        # list of problems, and compare() relies on that.
        root = self.make_bundle()
        with mock.patch.object(bundle, "sha256",
                               side_effect=PermissionError("denied")):
            self.assertEqual(bundle.verify(root),
                             ["unreadable file: a.txt (PermissionError)"])


if __name__ == "__main__":
    unittest.main()
