import os
import tempfile
import unittest
from unittest import mock

import yaml
from click.testing import CliRunner

from tools import cli
from tools.config import set_machine


class DumpTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(set_machine, None)

    def _write(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def _dump(self, *args):
        return CliRunner().invoke(cli.main, ["dump", *args])

    def test_merges_includes_in_merge_order(self):
        self._write("shared.yaml", "vars: {b: 1, a: 1}\nbrew:\n  brews: [jq]\n")
        self._write(
            "machines/m/default.yaml",
            "include: [../../shared.yaml]\nvars: {a: 2}\nbrew:\n  brews: [bat]\n",
        )
        result = self._dump("--config", self.tmp, "--machine", "m")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, "vars:\n  b: 1\n  a: 2\nbrew:\n  brews:\n  - jq\n  - bat\n")

    def test_placeholders_stay_unresolved(self):
        text = (
            "vars:\n  a: ${env:DUMP_SECRET}\n  b: ${sopsPath:missing}\n  c: ${a}\n"
            "templates:\n  t:\n    path: /tmp/t\n    content: ${sops:key}\n"
            "  f:\n    path: /tmp/f\n    file: ${c}/missing.conf\n"
        )
        path = self._write("h.yaml", text)
        with mock.patch.dict(os.environ, {"DUMP_SECRET": "hunter2"}):
            result = self._dump("--config", path)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("hunter2", result.output)
        self.assertEqual(yaml.safe_load(result.stdout), yaml.safe_load(text))

    def test_repeated_and_long_values_are_written_in_full(self):
        long = "word " * 60 + "end"
        path = self._write("h.yaml", f"vars:\n  a: &x [{long}]\n  b: *x\n")
        result = self._dump("--config", path)
        self.assertEqual(result.stdout, f"vars:\n  a:\n  - {long}\n  b:\n  - {long}\n")

    def test_later_config_path_replaces_lists(self):
        first = self._write("a.yaml", "brew:\n  brews: [jq]\n  casks: [kitty]\n")
        second = self._write("b.yaml", "brew:\n  brews: [bat]\n")
        result = self._dump("--config", first, "--config", second)
        self.assertEqual(result.stdout, "brew:\n  brews:\n  - bat\n  casks:\n  - kitty\n")

    def test_toml_time_differs_from_the_same_string(self):
        path = self._write("h.toml", '[vars]\nat = 07:32:00\ntext = "07:32:00"\n')
        result = self._dump("--config", path)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, "vars:\n  at: !time '07:32:00'\n  text: 07:32:00\n")

    def test_error_goes_to_stderr(self):
        path = self._write("h.yaml", "bogus: 1\n")
        result = self._dump("--config", path)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn(f"Config error in {path}", result.stderr)


if __name__ == "__main__":
    unittest.main()
