"""Tests for --router rules with --live (real sources, deterministic routing, no Anthropic key)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run_demo


class LiveRulesRouterTests(unittest.TestCase):
    def test_live_rules_runs_without_anthropic_key(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {}, clear=True):
            rep = run_demo.run("live", Path(d), router="rules")
            trace = json.loads((Path(d) / "run_trace.json").read_text())
        self.assertEqual(rep["meta"]["mode"], "live")
        self.assertEqual(trace["meta"]["router"], "rules")

    def test_live_claude_still_needs_key(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                run_demo.run("live", Path(d))
            with self.assertRaises(SystemExit):
                run_demo.run("live", Path(d), router="claude")

    def test_cli_flag(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(run_demo.main(["--live", "--router", "rules", "--out", d]), 0)
            trace = json.loads((Path(d) / "run_trace.json").read_text())
        self.assertEqual(trace["meta"]["router"], "rules")

    def test_demo_default_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            run_demo.main(["--demo", "--out", d])
            trace = json.loads((Path(d) / "run_trace.json").read_text())
        self.assertEqual(trace["meta"]["router"], "rules")
        self.assertEqual(trace["meta"]["mode"], "demo")


if __name__ == "__main__":
    unittest.main()
