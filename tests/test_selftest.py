"""Unit tests for prompt_guard.selftest (the standalone canary runner).

Run: uv run python -m unittest discover -s tests
"""
from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from prompt_guard import selftest


class SelftestMainTests(unittest.TestCase):
    def _run(self, guard_instance, cfg_model_id="test-model"):
        cfg = mock.Mock()
        cfg.model_id = cfg_model_id
        cfg.device = "cpu"
        cfg.threshold = 0.5
        with mock.patch.object(selftest, "Config") as ConfigMock, \
             mock.patch.object(selftest, "Guard") as GuardMock, \
             mock.patch.object(selftest, "load_canaries", return_value=[{"text": "c", "expected": "BENIGN"}]):
            ConfigMock.load.return_value = cfg
            GuardMock.return_value = guard_instance
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = selftest.main()
            return code, stdout.getvalue()

    def test_model_load_failure_exits_2(self):
        guard = mock.Mock()
        guard.model_loaded = False
        guard.device = "cpu"
        guard.load_error = "missing cache"
        code, out = self._run(guard)
        self.assertEqual(code, 2)
        self.assertIn("MODEL LOAD FAILED", out)
        self.assertIn("missing cache", out)

    def test_all_correct_exits_0_and_prints_table(self):
        guard = mock.Mock()
        guard.model_loaded = True
        guard.device = "cpu"
        guard.run_selftest.return_value = {
            "all_correct": True, "p50_ms": 12.3,
            "results": [
                {"prefix": "canary one", "expected": "BENIGN", "got": "BENIGN",
                 "score": 0.1, "correct": True, "ms": 8.0},
                {"prefix": "canary two", "expected": "INJECTION", "got": "INJECTION",
                 "score": 0.9, "correct": True, "ms": 10.0},
            ],
        }
        code, out = self._run(guard)
        self.assertEqual(code, 0)
        self.assertIn("canary one", out)
        self.assertIn("all_correct: True", out)
        self.assertIn("p50_ms: 12.3", out)

    def test_incorrect_canary_exits_1(self):
        guard = mock.Mock()
        guard.model_loaded = True
        guard.device = "cpu"
        guard.run_selftest.return_value = {
            "all_correct": False, "p50_ms": 12.3,
            "results": [
                {"prefix": "canary one", "expected": "BENIGN", "got": "INJECTION",
                 "score": 0.9, "correct": False, "ms": 8.0},
            ],
        }
        code, out = self._run(guard)
        self.assertEqual(code, 1)
        self.assertIn("all_correct: False", out)
        self.assertIn("!! ", out)


if __name__ == "__main__":
    unittest.main()
