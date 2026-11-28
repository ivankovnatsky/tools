"""Tests for login items: app paths and names reach osascript as argv."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import login  # noqa: E402

TRICKY = 'a"b\\c" & (do shell script "x") & "'


class LoginOsascriptTest(unittest.TestCase):
    def run_captured(self, fn, arg):
        with mock.patch("subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertTrue(fn(arg))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[-2:], ["--", arg])
        script = " ".join(cmd[1:-1])
        self.assertNotIn(arg, script)
        self.assertIn("on run argv", script)
        self.assertIn("item 1 of argv", script)

    def test_add_passes_path_as_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, TRICKY + ".app")
            os.mkdir(app)
            self.run_captured(login.login_add, app)

    def test_remove_passes_name_as_argv(self):
        self.run_captured(login.login_remove, TRICKY)

    def test_remove_passes_leading_hyphen_name_after_separator(self):
        self.run_captured(login.login_remove, "-x Helper")


if __name__ == "__main__":
    unittest.main()
