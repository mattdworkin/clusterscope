"""normalize_tablet_servers against a hostile/malformed yb-master payload."""

import json
import math
import unittest

from clusterscope.snapshots import normalize_tablet_servers


def payload(info):
    return {"servers": {"node-1": info}}


class NormalizeTabletServersTest(unittest.TestCase):
    def test_valid_rates_sum_and_leaders_pass_through(self):
        (node,) = normalize_tablet_servers(payload({
            "status": "ALIVE", "read_ops_per_sec": 10.5,
            "write_ops_per_sec": 2, "user_tablets_leaders": 7,
        }))
        self.assertEqual(node["ops_per_sec"], 12.5)
        self.assertEqual(node["tablet_leaders"], 7)
        self.assertTrue(node["alive"])

    def test_non_finite_boolean_and_negative_rates_are_dropped(self):
        # json.loads accepts NaN/Infinity literals from the wire; a
        # poisoned ops_per_sec would crash the bundle's
        # allow_nan=False JSON write and lose the whole run.
        for bad in (math.nan, math.inf, -math.inf, True, -5, "fast"):
            (node,) = normalize_tablet_servers(payload({
                "read_ops_per_sec": bad, "write_ops_per_sec": 3,
            }))
            self.assertEqual(node["ops_per_sec"], 3, bad)
        (node,) = normalize_tablet_servers(payload({"read_ops_per_sec": math.nan}))
        self.assertIsNone(node["ops_per_sec"])
        json.dumps(node, allow_nan=False)  # must not raise

    def test_garbage_leader_counts_become_none(self):
        for bad in (math.inf, math.nan, True, -1, 2.5, "7", {"x": 1}):
            (node,) = normalize_tablet_servers(
                payload({"user_tablets_leaders": bad}))
            self.assertIsNone(node["tablet_leaders"], bad)
        (node,) = normalize_tablet_servers(payload({"user_tablets_leaders": 0}))
        self.assertEqual(node["tablet_leaders"], 0)


if __name__ == "__main__":
    unittest.main()
