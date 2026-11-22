import os
import tempfile
import unittest
from unittest import mock

from click.testing import CliRunner

from tools import cli


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _write(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def _validate(self, *args):
        return CliRunner().invoke(cli.main, ["validate", *args])

    def test_null_from_placeholder_fails(self):
        path = self._write("h.yaml", "vars:\n  items: null\nuv:\n  packages: '${items}'\n")
        result = self._validate(path, "--platform", "darwin")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("uv.packages", result.output)

    def test_directory_argument_resolves_sources_against_itself(self):
        self._write("t.txt", "hello\n")
        self._write(
            "machines/host.yaml",
            f"templates:\n  x:\n    file: t.txt\n    path: {self.tmp}/out\n",
        )
        with mock.patch("tools.config._get_hostname", return_value="host"):
            result = self._validate(self.tmp, "--platform", "darwin")
        self.assertEqual(result.exit_code, 0, result.output)

    def test_file_argument_resolves_sources_against_its_directory(self):
        self._write("sub/t.txt", "hello\n")
        path = self._write(
            "sub/h.yaml",
            f"templates:\n  x:\n    file: t.txt\n    path: {self.tmp}/out\n",
        )
        result = self._validate(path, "--platform", "darwin")
        self.assertEqual(result.exit_code, 0, result.output)

    def test_no_config_arguments_fails(self):
        result = self._validate("--platform", "darwin")
        self.assertNotEqual(result.exit_code, 0, result.output)

    def test_directory_without_this_machine_fails(self):
        self._write("machines/other.yaml", "{}\n")
        with mock.patch("tools.config._get_hostname", return_value="host"):
            result = self._validate(self.tmp, "--platform", "darwin")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("No machine config found", result.output)

    def test_missing_file_fails(self):
        result = self._validate(os.path.join(self.tmp, "machines", "*.yaml"))
        self.assertEqual(result.exit_code, 1, result.output)

    @unittest.skipIf(os.geteuid() == 0, "root reads mode 000 files")
    def test_unreadable_include_fails_and_checks_the_rest(self):
        inc = self._write("inc.yaml", "{}\n")
        os.chmod(inc, 0)
        self.addCleanup(os.chmod, inc, 0o644)
        bad = self._write("bad.yaml", "include:\n  - inc.yaml\n")
        good = self._write("good.yaml", "{}\n")
        result = self._validate(bad, good, "--platform", "darwin")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("FAIL", result.output)
        self.assertIn(f"ok   {good}", result.output)


if __name__ == "__main__":
    unittest.main()
