import unittest
from pathlib import Path

from clusterscope import scenario
from clusterscope.scenario import ScenarioError, parse_duration
from helpers import raw, spec

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


class ScenarioTests(unittest.TestCase):
    def rejected(self, fragment, **sections):
        with self.assertRaises(ScenarioError) as caught:
            scenario.validate(raw(**sections))
        self.assertIn(fragment, str(caught.exception))
        return caught.exception

    def test_durations(self):
        for text, seconds in (("10m", 600), ("30s", 30), ("1m30s", 90), ("1h", 3600), (5, 5)):
            self.assertEqual(parse_duration(text), seconds)
        for bad in ("", "5", "5x", "s", "1.5s", -1, True, None, 1.5):
            with self.subTest(bad), self.assertRaises(ValueError):
                parse_duration(bad)

    def test_valid_is_normalized(self):
        result = spec()
        self.assertEqual(result["workload"]["duration"], 9)
        self.assertEqual(result["fault"]["start_after"], 3)
        self.assertEqual(result["capture"]["snapshots"], ["before", "during", "after"])

    def test_target_node_by_name(self):
        self.assertEqual(spec(fault={"target_node": "node-3"})["fault"]["target_node"], 3)

    def test_examples_are_valid(self):
        for path in EXAMPLES.glob("*.yaml"):
            with self.subTest(path.name):
                scenario.load(path)

    def test_unknown_types(self):
        self.rejected("workload.type: unknown value", workload={"type": "tpcc"})
        self.rejected("fault.type: unknown value", fault={"type": "meteor"})
        self.rejected("cluster.mode: unknown value", cluster={"mode": "prod"})

    def test_caps(self):
        self.rejected("fault.allocate_percent: must be between", fault={"allocate_percent": 81})
        self.rejected("fault.duration: must be between", fault={"duration": "16m"})
        self.rejected("only one node", fault={"target_node": [1, 2]})
        self.rejected("fault.target_node", fault={"target_node": 4})
        self.rejected("workload.connections", workload={"connections": 100000})
        self.rejected("fault.size_mb", fault={"type": "storage-sync", "size_mb": 4096})

    def test_missing_fields(self):
        self.rejected("workload: required section", workload=None)
        self.rejected("scenario: required field", scenario=None)
        self.rejected("fault.allocate_percent: required", fault={"allocate_percent": None})

    def test_timing(self):
        self.rejected("recovery window", fault={"duration": "6s"})
        self.rejected("leave a baseline", workload={"ramp": "3s"})
        self.rejected("shorter than", workload={"ramp": "9s"}, fault=None)

    def test_all_errors_reported(self):
        error = self.rejected("workload.type", workload={"type": "x"}, cluster={"nodes": 0})
        self.assertEqual(len([e for e in error.errors if e.startswith(("workload", "cluster"))]), 2)

    def test_unsafe_name(self):
        self.rejected("scenario: must be", scenario="../escape")

    def test_unquoted_version(self):
        self.rejected("quoted string", cluster={"version": 2.2})

    def test_credentials_are_refused_and_not_echoed(self):
        error = self.rejected("cluster.password: unknown key", cluster={"password": "hunter2"})
        self.assertNotIn("hunter2", str(error))
        error = self.rejected("cluster.hosts", cluster={"hosts": ["u:hunter2@db:5433"]})
        self.assertNotIn("hunter2", str(error))

    def test_node_stop_commands_come_in_pairs(self):
        self.rejected("declared together", fault={
            "type": "node-stop", "stop_command": "true",
            "allocate_percent": None, "max_mb": None})


if __name__ == "__main__":
    unittest.main()
