import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clusterscope import collectors


class MalformedProcTests(unittest.TestCase):
    """A truncated/malformed /proc read must degrade to None, not kill the sampler."""

    def sampler(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name, text in files.items():
            (root / name).write_text(text)
        patcher = mock.patch.object(collectors, "PROC", root)
        patcher.start()
        self.addCleanup(patcher.stop)
        return collectors.HostSampler(["cpu", "disk"])

    def test_short_cpu_line_and_blank_loadavg(self):
        sampler = self.sampler({"stat": "cpu  1 2 3\n", "loadavg": "  \n",
                                "diskstats": ""})
        sample = sampler._sample()
        self.assertIsNone(sample["cpu_percent"])
        self.assertIsNone(sample["load1"])

    def test_non_numeric_diskstats_row_is_skipped(self):
        sampler = self.sampler({
            "stat": "cpu  10 0 10 80 0 0 0 0\n", "loadavg": "0.50 0.40 0.30 1/2 3\n",
            "diskstats": "8 0 sda 1 0 8 1 x 0 16 1 0 5 5\n"
                         "8 16 sdb 1 0 8 1 4 0 16 1 0 20 20\n"})
        sampler._sample()  # prime
        sample = sampler._sample()
        self.assertEqual(sample["load1"], 0.5)
        self.assertIsNone(sample["write_await_ms"])  # no new writes on the good disk


    def test_normal_cpu_delta_still_computed(self):
        sampler = self.sampler({"stat": "cpu  10 0 10 80 0 0 0 0\n",
                                "loadavg": "1.25 0 0 1/2 3\n", "diskstats": ""})
        self.assertIsNone(sampler._sample()["cpu_percent"])  # priming read
        (collectors.PROC / "stat").write_text("cpu  30 0 30 140 0 0 0 0\n")
        sample = sampler._sample()
        self.assertEqual(sample["cpu_percent"], 40.0)  # 40 busy of 100 new ticks
        self.assertEqual(sample["load1"], 1.25)


if __name__ == "__main__":
    unittest.main()
