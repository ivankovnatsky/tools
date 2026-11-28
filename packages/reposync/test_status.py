#!/usr/bin/env python3

import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
for d in (HERE, HERE.parent / "discord"):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))

import repo  # noqa: E402


class StatusRepoTest(unittest.TestCase):
    def test_missing_bundle_reports_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r")
            subprocess.run(["git", "init", "-q", path], check=True)
            bundle = os.path.join(tmp, "bundles", "r.bundle")
            os.makedirs(os.path.dirname(bundle))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                repo.status_repo(
                    {
                        "path": path,
                        "remote": "origin",
                        "branch": "main",
                        "bundleFile": bundle,
                    }
                )
            self.assertIn("bundle missing", out.getvalue())


if __name__ == "__main__":
    unittest.main()
