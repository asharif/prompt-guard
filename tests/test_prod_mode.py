"""Unit tests for prompt_guard.prod_mode (the thin wrapper around prod-mode.sh).

Run: uv run python -m unittest discover -s tests
"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest import mock

from prompt_guard import prod_mode


class RepoRootResolutionTests(unittest.TestCase):
    def test_repo_root_is_two_levels_up_from_the_package(self):
        self.assertEqual(
            prod_mode.REPO_ROOT,
            Path(prod_mode.__file__).resolve().parents[2],
        )

    def test_script_path_is_repo_root_scripts_prod_mode_sh(self):
        self.assertEqual(
            prod_mode.SCRIPT,
            prod_mode.REPO_ROOT / "scripts" / "prod-mode.sh",
        )


class MainTests(unittest.TestCase):
    def test_no_args_exits_2_with_usage(self):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            rc = prod_mode.main([])
        self.assertEqual(rc, 2)
        self.assertIn("Usage:", stderr.getvalue())

    def test_bad_arg_exits_2_with_usage(self):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            rc = prod_mode.main(["maybe"])
        self.assertEqual(rc, 2)
        self.assertIn("Unknown argument", stderr.getvalue())
        self.assertIn("Usage:", stderr.getvalue())

    def test_too_many_args_exits_2(self):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            rc = prod_mode.main(["true", "false"])
        self.assertEqual(rc, 2)
        self.assertIn("Usage:", stderr.getvalue())

    def test_true_subprocess_called_with_script_and_arg(self):
        with mock.patch.object(prod_mode.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            rc = prod_mode.main(["true"])
        self.assertEqual(rc, 0)
        run.assert_called_once_with([str(prod_mode.SCRIPT), "true"])

    def test_false_subprocess_called_with_script_and_arg(self):
        with mock.patch.object(prod_mode.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            rc = prod_mode.main(["false"])
        self.assertEqual(rc, 0)
        run.assert_called_once_with([str(prod_mode.SCRIPT), "false"])

    def test_exit_code_propagates_from_the_bash_script(self):
        for rc in (1, 2):
            with mock.patch.object(prod_mode.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=rc)
                self.assertEqual(prod_mode.main(["true"]), rc)

    def test_main_defaults_to_sys_argv(self):
        with mock.patch.object(sys, "argv", ["prod-mode", "false"]):
            with mock.patch.object(prod_mode.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                rc = prod_mode.main()
        self.assertEqual(rc, 0)
        run.assert_called_once_with([str(prod_mode.SCRIPT), "false"])


if __name__ == "__main__":
    unittest.main()
