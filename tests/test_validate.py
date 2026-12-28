import os
import re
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

    def _message(self, result, path):
        self.assertEqual(result.exit_code, 1, result.output)
        prefix = f"FAIL {path}: "
        for line in re.sub(r"\x1b\[[0-9;]*m", "", result.output).splitlines():
            if line.startswith(prefix):
                return line[len(prefix) :]
        self.fail(result.output)

    def _fails(self, text, expected, platform="darwin"):
        path = self._write("h.yaml", text)
        result = self._validate(path, "--platform", platform)
        self.assertEqual(self._message(result, path), expected)

    def test_unknown_launchd_key_fails(self):
        self._fails(
            "launchd:\n  agents:\n    x:\n      command: /bin/true\n      bogus: 1\n",
            "launchd: agents.x: unknown keys ['bogus']",
        )

    def test_bare_int_files_mode_fails(self):
        self._write("src", "x\n")
        self._fails(
            f"files:\n  - source: src\n    target: {self.tmp}/out\n    mode: 644\n",
            f"files: invalid mode in entry {{'source': 'src', 'target': '{self.tmp}/out', "
            "'mode': 644}: files: mode must be a quoted octal string (e.g. \"0600\"), got 644 "
            "(int); unquoted YAML ints are ambiguous",
        )

    def test_unknown_brew_key_fails(self):
        self._fails(
            "brew:\n  brews: [jq]\n  bogus: 1\n",
            "brew: unknown keys ['bogus'] (expected ['brews', 'caskArgs', 'casks', "
            "'environment', 'masApps', 'onActivation', 'taps', 'trust'])",
        )

    def test_package_restart_units_must_be_a_list(self):
        self._fails(
            "uv:\n  packages:\n    ruff:\n      restartUnits: x\n",
            "uv.packages.ruff: restartUnits must be a list of strings",
        )

    def test_updates_mode(self):
        for value in ("manual", "follow"):
            path = self._write("h.yaml", f"uv:\n  updates: {value}\n  packages: {{}}\n")
            self.assertEqual(self._validate(path).exit_code, 0)
        self._fails(
            "uv:\n  updates: always\n  packages: {}\n",
            "uv.updates must be one of ['manual', 'follow'], got 'always'",
        )
        self._fails(
            "npm:\n  updates: follow\n  packages: {}\n",
            "npm: unknown keys ['updates'] (expected ['packages', 'configFile'])",
        )

    def test_users_keys_follow_the_platform(self):
        path = self._write("h.yaml", "users:\n  bob:\n    shell: /bin/bash\n    linger: true\n")
        self.assertEqual(self._validate(path, "--platform", "linux").exit_code, 0)
        result = self._validate(path, "--platform", "darwin")
        self.assertEqual(
            self._message(result, path),
            "users: bob: unknown keys ['linger'] (expected ['uid', 'shell', 'create', "
            "'trashHome'])",
        )

    def test_every_error_is_reported(self):
        self._fails(
            "brew:\n  bogus: 1\nmcp:\n  bogus: 1\nsystemd:\n  bogus: 1\n",
            "mcp: unknown keys ['bogus'] (expected ['servers']); brew: unknown keys ['bogus'] "
            "(expected ['brews', 'caskArgs', 'casks', 'environment', 'masApps', "
            "'onActivation', 'taps', 'trust']); systemd: unknown key bogus",
        )

    def test_valid_sections_pass_without_running_anything(self):
        self._write("src", "x\n")
        path = self._write(
            "h.yaml",
            "sops:\n  secrets:\n    k:\n      sopsFile: missing.yaml\n"
            f"files:\n  - source: src\n    target: {self.tmp}/out\n    mode: '0644'\n"
            "launchd:\n  labelPrefix: t\n  agents:\n    x:\n      command: /bin/true\n"
            "brew:\n  brews: [jq]\n"
            "uv:\n  packages:\n    ruff: {}\n"
            "mgmt: {}\n",
        )
        boom = mock.Mock(side_effect=AssertionError("validate ran a command"))
        with mock.patch("subprocess.run", boom), mock.patch("subprocess.Popen", boom):
            result = self._validate(path, "--platform", "darwin")
        self.assertEqual(result.exit_code, 0, result.output)
        boom.assert_not_called()

    def test_missing_host_source_passes_but_repo_sources_must_exist(self):
        tools = os.path.join(self.tmp, "tools")
        host = os.path.join(self.tmp, "host", "caddy")
        path = self._write(
            "cfg/h.yaml",
            f"vars:\n  toolsPath: {tools}\n"
            f"files:\n  - source: {host}\n    target: {self.tmp}/out/a\n",
        )
        self.assertEqual(self._validate(path, "--platform", "linux").exit_code, 0)
        for source in ("missing.txt", f"{tools}/missing.sh"):
            self._write(
                "cfg/h.yaml",
                f"vars:\n  toolsPath: {tools}\n"
                f"files:\n  - source: {source}\n    target: {self.tmp}/out/a\n",
            )
            result = self._validate(path, "--platform", "linux")
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn(f"source not found: {source}", result.output)

    def test_npm_and_bun_config_file_fails(self):
        for section in ("npm", "bun"):
            self._fails(
                f"{section}:\n  configFile: ~/.npmrc\n",
                f"{section}: configFile is no longer supported; manage the dotfile with files",
            )

    def test_skipped_host_dir_still_checks_its_target(self):
        self._fails(
            f"files:\n  - dir: {self.tmp}/host/tree\n    target: rel\n",
            f"files: a dir entry's target must be absolute or ~/: "
            f"{{'dir': '{self.tmp}/host/tree', 'target': 'rel'}}",
        )

    def test_missing_relative_source_outside_config_dir_fails(self):
        self._fails(
            f"files:\n  - source: ../outside/missing\n    target: {self.tmp}/out/a\n",
            "files: source not found: ../outside/missing",
        )

    def test_package_section_errors_are_not_prefixed_twice(self):
        self._fails(
            "npm:\n  bogus: 1\n",
            "npm: unknown keys ['bogus'] (expected ['packages', 'configFile'])",
        )

    def test_symlinked_config_dir_still_requires_in_repo_sources(self):
        real = os.path.join(self.tmp, "real")
        os.makedirs(real)
        link = os.path.join(self.tmp, "link")
        os.symlink(real, link)
        path = os.path.join(link, "h.yaml")
        with open(path, "w") as f:
            f.write(f"files:\n  - source: {real}/missing\n    target: {self.tmp}/out/a\n")
        result = self._validate(path, "--platform", "linux")
        self.assertEqual(self._message(result, path), f"files: source not found: {real}/missing")

    def _skills(self, enable, url=True):
        cache = os.path.join(self.tmp, "cache")
        self._write("cache/s/a/SKILL.md", "a\n")
        os.makedirs(os.path.join(cache, "s", ".git"), exist_ok=True)
        source = "url: https://example.invalid/s.git" if url else f"path: {cache}/s"
        return (
            f"skills:\n  cacheDir: {cache}\n  targets: [{self.tmp}/skills]\n"
            f"  sources:\n    s:\n      {source}\n  enable: [{enable}]\n"
        )

    def test_skill_missing_from_a_cached_git_source_is_pending(self):
        for enable in ("s/a", "s/b"):
            path = self._write("h.yaml", self._skills(enable))
            result = self._validate(path, "--platform", "darwin")
            self.assertEqual(result.exit_code, 0, result.output)

    def test_skill_missing_from_a_path_source_fails(self):
        self._fails(self._skills("s/b", url=False), "skills: s/b: no SKILL.md found at that path")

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
