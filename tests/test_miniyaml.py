import unittest

from clusterscope.miniyaml import YamlError, loads


class ParseTests(unittest.TestCase):
    def test_nested_maps_and_scalars(self):
        self.assertEqual(loads(
            "# heading\n---\nscenario: demo\ncluster:\n  nodes: 3   # three\n  ratio: 1.5\n"
            "  deep:\n    on: true\n    off: False\n    nothing: ~\n    empty:\nlast: 10m\n"),
            {"scenario": "demo",
             "cluster": {"nodes": 3, "ratio": 1.5,
                         "deep": {"on": True, "off": False, "nothing": None, "empty": None}},
             "last": "10m"})

    def test_lists(self):
        self.assertEqual(loads("a: [x, 2, \"c, d\"]\nb: []\nc:\n  - one\n  - 2\nd:\n- host:5433\n"),
                         {"a": ["x", 2, "c, d"], "b": [], "c": ["one", 2], "d": ["host:5433"]})

    def test_quotes_and_comments(self):
        self.assertEqual(loads("a: \"x # y\" # z\nb: 'it''s'\nc: a#b\nd: \"2.20\"\ne: it's # no\n"),
                         {"a": "x # y", "b": "it's", "c": "a#b", "d": "2.20", "e": "it's"})

    def test_empty_document(self):
        self.assertEqual(loads("\n# nothing\n"), {})

    def test_errors_name_the_line(self):
        for text in ("ok: 1\n\tbad: 2", "ok: 1\nok: 2", "ok: 1\n  bad: 2", "ok: 1\nbad: {a: 1}",
                     "ok: 1\nbad: [1, 2", "ok: 1\nbad: \"x", "ok: 1\nbad: &anchor",
                     "ok: 1\njust text"):
            with self.subTest(text), self.assertRaises(YamlError) as caught:
                loads(text)
            self.assertIn("line 2", str(caught.exception))

    def test_oversized_numbers_are_yaml_errors(self):
        # A >4300-digit int trips Python's conversion cap and 1e999
        # overflows to inf; both must surface as YamlError with a line
        # number so scenario loading reports them instead of crashing
        # or storing a non-finite value.
        for text in ("a: " + "9" * 5000, "a: 1e999", "a: -1e999"):
            with self.subTest(text[:12]), self.assertRaises(YamlError) as caught:
                loads(text)
            self.assertIn("line 1", str(caught.exception))

    def test_inconsistent_dedent(self):
        with self.assertRaises(YamlError):
            loads("a:\n    b: 1\n  c: 2\n")


if __name__ == "__main__":
    unittest.main()
