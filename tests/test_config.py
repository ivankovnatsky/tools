import json
import os
import tempfile
import unittest
from unittest import mock

from tools import cli
from tools import config as config_mod
from tools.config import (
    SECTIONS,
    TOP_LEVEL_KEYS,
    ConfigError,
    deep_merge,
    load_config,
    load_config_dir,
)
from tools.diff import ALL_SECTIONS


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)


class DeepMergeTest(unittest.TestCase):
    def test_lists_replace_and_dicts_recurse(self):
        base = {"a": {"x": 1, "y": 2}, "l": [1, 2]}
        overlay = {"a": {"y": 3}, "l": [9]}

        self.assertEqual(deep_merge(base, overlay), {"a": {"x": 1, "y": 3}, "l": [9]})

    def test_append_lists_extends_only_managed_lists(self):
        base = {"brew": {"brews": ["a", "b"]}, "defaults": {"user": {"d": {"k": [1, 2]}}}}
        overlay = {"brew": {"brews": ["b", "c"]}, "defaults": {"user": {"d": {"k": [3]}}}}

        merged = deep_merge(base, overlay, append_lists=True)

        self.assertEqual(merged["brew"]["brews"], ["a", "b", "c"])
        self.assertEqual(merged["defaults"]["user"]["d"]["k"], [3])

    def test_pacman_protected_appends_across_includes(self):
        base = {"pacman": {"packages": ["vim"], "protected": ["linux-zen"]}}
        overlay = {"pacman": {"protected": ["nvidia-open"]}}

        merged = deep_merge(base, overlay, append_lists=True)

        self.assertEqual(merged["pacman"]["protected"], ["linux-zen", "nvidia-open"])

    def test_append_lists_dedupes_identical_mappings(self):
        shared = {"source": "s", "target": "~/t"}
        base = {"files": [shared]}
        overlay = {"files": [dict(shared), {"source": "s", "target": "~/t", "mode": "0600"}]}

        merged = deep_merge(base, overlay, append_lists=True)

        self.assertEqual(merged["files"], [shared, overlay["files"][1]])


class EmptyDesiredStateTest(unittest.TestCase):
    """An empty config now means 'remove everything tracked', so every path
    that could produce one by accident has to fail loudly instead."""

    def test_dir_without_machines_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ConfigError):
                load_config_dir(d)

    def test_missing_machine_config_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "other-host.json"), "{}")

            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                with self.assertRaises(ConfigError):
                    load_config_dir(d)

    def test_present_machine_config_loads(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "thishost.json"), '{"npm": {"packages": {}}}')

            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                loaded = load_config_dir(d)

            self.assertIn("npm", loaded)

    def test_machine_dir_default_loads(self):
        with tempfile.TemporaryDirectory() as d:
            _write(
                os.path.join(d, "machines", "thishost", "default.yaml"),
                "include:\n  - part.yaml\n",
            )
            _write(os.path.join(d, "machines", "thishost", "part.yaml"), "npm:\n  packages: {}\n")

            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                loaded = load_config_dir(d)

            self.assertEqual(loaded, {"npm": {"packages": {}}})

    def test_flat_and_dir_entry_points_together_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "thishost.json"), "{}")
            _write(os.path.join(d, "machines", "thishost", "default.yaml"), "{}")

            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                with self.assertRaisesRegex(ConfigError, "one entry point"):
                    load_config_dir(d)

    def test_flat_entry_point_watches_the_dir_form_too(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "thishost.json"), "{}")
            loaded = []
            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                load_config_dir(d, loaded)

            nested = os.path.join(d, "machines", "thishost", "default.yaml")
            self.assertIn(os.path.abspath(nested), loaded)

    def test_root_files_beside_machines_are_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "thishost.json"), '{"npm": {"packages": {}}}')
            _write(os.path.join(d, "treefmt.toml"), '[formatter.nix]\ncommand = "nixfmt"\n')

            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                loaded = load_config_dir(d)

            self.assertEqual(loaded, {"npm": {"packages": {}}})

    def test_dir_files_without_machines_are_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "a.json"), '{"npm": {"packages": {}}}')

            with self.assertRaisesRegex(ConfigError, "machines/"):
                load_config_dir(d)


class PinHostnameTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, config_mod, "_PINNED_HOSTNAME", None)

    def test_pinned_machine_survives_a_hostname_change(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "old.json"), '{"npm": {"packages": {}}}')
            _write(os.path.join(d, "machines", "new.json"), '{"uv": {"packages": {}}}')
            with mock.patch.object(config_mod.socket, "gethostname", return_value="old.local"):
                self.assertEqual(config_mod.pin_hostname(), "old")
            with mock.patch.object(config_mod.socket, "gethostname", return_value="new"):
                self.assertIn("npm", load_config_dir(d))


class MachineOptionTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(config_mod.set_machine, None)

    def _dir(self, d):
        _write(os.path.join(d, "machines", "thishost.json"), '{"npm": {"packages": {}}}')
        _write(os.path.join(d, "machines", "other.json"), '{"uv": {"packages": {}}}')

    def test_machine_picks_its_file(self):
        with tempfile.TemporaryDirectory() as d:
            self._dir(d)
            config_mod.set_machine("other")
            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                self.assertEqual(load_config_dir(d), {"uv": {"packages": {}}})

    def test_missing_machine_file_errors(self):
        with tempfile.TemporaryDirectory() as d:
            self._dir(d)
            config_mod.set_machine("nope")
            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                with self.assertRaisesRegex(ConfigError, "machine 'nope'"):
                    load_config_dir(d)

    def test_default_uses_hostname(self):
        with tempfile.TemporaryDirectory() as d:
            self._dir(d)
            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                self.assertEqual(load_config_dir(d), {"npm": {"packages": {}}})

    def test_path_like_names_are_refused(self):
        for name in ("", ".", "..", "../x", "a/b"):
            with self.assertRaises(ConfigError):
                config_mod.set_machine(name)

    def test_cli_option_reaches_the_loader(self):
        from click.testing import CliRunner

        with tempfile.TemporaryDirectory() as d:
            self._dir(d)
            with mock.patch("tools.config._get_hostname", return_value="thishost"):
                result = CliRunner().invoke(
                    cli.main, ["validate", "--machine", "nope", d], catch_exceptions=False
                )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("nope", result.output)


class DuplicateKeyTest(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.yaml")
            _write(path, text)
            return path, config_mod._load_raw(path)

    def assertRejected(self, text, key, line, first):
        with self.assertRaises(ConfigError) as cm:
            self.load(text)
        msg = str(cm.exception)
        self.assertIn("c.yaml: ", msg)
        self.assertIn(f"duplicate key {key!r} on line {line} (first defined on line {first})", msg)

    def test_top_level_duplicate_rejected(self):
        self.assertRejected("d: 1\nd: 2\n", "d", 2, 1)

    def test_nested_duplicate_rejected(self):
        text = (
            "launchd:\n"
            "  caddy.service:\n"
            "    command: a\n"
            "  other: {command: b}\n"
            "  caddy.service:\n"
            "    command: c\n"
        )
        self.assertRejected(text, "caddy.service", 5, 2)

    def test_duplicate_in_flow_mapping_inside_list_rejected(self):
        self.assertRejected("files:\n  - {source: a, source: b}\n", "source", 2, 2)

    def test_keys_equal_after_resolution_rejected(self):
        self.assertRejected("yes: 1\ntrue: 2\n", True, 2, 1)

    def test_merge_keys_still_override(self):
        text = (
            "vars:\n"
            "  base: &b {a: 1, b: 2}\n"
            "  other: &o {a: 9, c: 3}\n"
            "  one:\n"
            "    <<: *b\n"
            "    a: 3\n"
            "  many:\n"
            "    <<: [*b, *o]\n"
        )
        _path, data = self.load(text)
        self.assertEqual(data["vars"]["one"], {"a": 3, "b": 2})
        self.assertEqual(data["vars"]["many"], {"a": 1, "b": 2, "c": 3})

    def test_nested_merge_reached_through_alias_first_still_loads(self):
        text = "vars:\n  c: &c {a: 0}\n  deep: {deeper: {b: &b {<<: *c, a: 1}}}\n  use: {<<: *b}\n"
        _path, data = self.load(text)
        self.assertEqual(data["vars"]["use"], {"a": 1})

    def test_aliased_key_repeating_its_anchor_rejected(self):
        self.assertRejected("- {&k a: 1, *k : 2}\n", "a", 1, 1)

    def test_duplicate_inside_inline_merge_source_rejected(self):
        self.assertRejected("svc: {<<: {command: a, command: b}}\n", "command", 1, 1)

    def test_value_key_still_loads(self):
        _path, data = self.load("vars: {=: value}\n")
        self.assertEqual(data, {"vars": {"=": "value"}})

    def test_distinct_keys_load(self):
        _path, data = self.load("a: 1\nb: {a: 2}\n'1': x\n1: y\n")
        self.assertEqual(data, {"a": 1, "b": {"a": 2}, "1": "x", 1: "y"})

    def test_load_config_surfaces_duplicate_in_include(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "inc.yaml"), "dock:\n  apps: [A]\ndock:\n  apps: [B]\n")
            _write(os.path.join(d, "top.yaml"), "include: [inc.yaml]\n")
            with self.assertRaisesRegex(ConfigError, r"inc\.yaml: duplicate key 'dock'"):
                load_config(os.path.join(d, "top.yaml"))


class IncludeTest(unittest.TestCase):
    def test_includes_are_merged_under_the_including_file(self):
        with tempfile.TemporaryDirectory() as d:
            _write(
                os.path.join(d, "base.json"),
                '{"npm": {"packages": {"a": {}}}, "stateFile": "/base"}',
            )
            _write(os.path.join(d, "top.json"), '{"include": ["base.json"], "stateFile": "/top"}')

            loaded = load_config(os.path.join(d, "top.json"))

            self.assertEqual(loaded["stateFile"], "/top")
            self.assertIn("a", loaded["npm"]["packages"])

    def test_included_managed_lists_append_in_include_order(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "a.yaml"), "dock:\n  apps: [A, B]\n")
            _write(
                os.path.join(d, "b.yaml"),
                "dock:\n  apps: [B, C]\ndefaults:\n  user:\n    d:\n      k: [0]\n",
            )
            _write(
                os.path.join(d, "top.yaml"),
                "include: [a.yaml, b.yaml]\ndock:\n  apps: [D, A]\n"
                "defaults:\n  user:\n    d:\n      k: [1]\n",
            )

            loaded = load_config(os.path.join(d, "top.yaml"))

            self.assertEqual(loaded["dock"]["apps"], ["A", "B", "B", "C", "D", "A"])
            self.assertEqual(loaded["defaults"]["user"]["d"]["k"], [1])

    def test_dock_spacers_repeat_across_includes(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "inc.yaml"), "dock:\n  apps: [A, spacer, B, {spacer: small}]\n")
            _write(
                os.path.join(d, "top.yaml"),
                "include: [inc.yaml]\ndock:\n  apps: [spacer, C, {spacer: small}]\n",
            )

            loaded = load_config(os.path.join(d, "top.yaml"))

            self.assertEqual(
                loaded["dock"]["apps"],
                ["A", "spacer", "B", {"spacer": "small"}, "spacer", "C", {"spacer": "small"}],
            )

    def test_host_repeating_an_earlier_include_entry_wins(self):
        a = "- {source: a, target: ~/t}\n"
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "i1.yaml"), "files:\n  " + a)
            _write(os.path.join(d, "i2.yaml"), "files:\n  - {source: b, target: ~/t}\n")
            _write(os.path.join(d, "top.yaml"), "include: [i1.yaml, i2.yaml]\nfiles:\n  " + a)

            loaded = load_config(os.path.join(d, "top.yaml"))

            self.assertEqual(
                loaded["files"],
                [{"source": "b", "target": "~/t"}, {"source": "a", "target": "~/t"}],
            )

    def test_host_link_replaces_an_included_link_on_the_same_target(self):
        with tempfile.TemporaryDirectory() as d:
            _write(
                os.path.join(d, "inc.yaml"),
                "links:\n  - {source: ~/a, target: ~/t}\n  - {source: ~/k, target: ~/u}\n",
            )
            _write(
                os.path.join(d, "top.yaml"),
                "include: [inc.yaml]\nlinks:\n  - {source: ~/b, target: ~/t}\n",
            )

            loaded = load_config(os.path.join(d, "top.yaml"))

            self.assertEqual(
                loaded["links"],
                [{"source": "~/k", "target": "~/u"}, {"source": "~/b", "target": "~/t"}],
            )

    def test_null_managed_list_over_an_include_stays_null(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "a.yaml"), "brew:\n  casks: [x]\n")
            _write(os.path.join(d, "top.yaml"), "include: [a.yaml]\nbrew:\n  casks:\n")

            loaded = load_config(os.path.join(d, "top.yaml"))

            self.assertIsNone(loaded["brew"]["casks"])

    def test_include_accepts_absolute_and_home_paths(self):
        with tempfile.TemporaryDirectory() as d:
            home = os.path.join(d, "home")
            _write(os.path.join(home, "shared", "base.json"), '{"stateFile": "/base"}')
            for value in (os.path.join(home, "shared", "base.json"), "~/shared/base.json"):
                with self.subTest(value=value):
                    top = os.path.join(d, "cfg", "machines", "top.json")
                    _write(top, '{"include": [%s]}' % json.dumps(value))
                    with mock.patch.dict(os.environ, {"HOME": home}):
                        loaded = load_config(top)
                    self.assertEqual(loaded["stateFile"], "/base")

    def test_relative_include_is_relative_to_the_including_file(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "shared", "base.json"), '{"stateFile": "/base"}')
            _write(os.path.join(d, "shared", "mid.json"), '{"include": ["base.json"]}')
            _write(os.path.join(d, "machines", "top.json"), '{"include": ["../shared/mid.json"]}')

            loaded = load_config(os.path.join(d, "machines", "top.json"))

            self.assertEqual(loaded["stateFile"], "/base")

    def test_missing_include_raises(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "top.json"), '{"include": ["nope.json"]}')

            with self.assertRaises(FileNotFoundError):
                load_config(os.path.join(d, "top.json"))

    def test_circular_include_raises(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "a.json"), '{"include": ["b.json"]}')
            _write(os.path.join(d, "b.json"), '{"include": ["a.json"]}')

            with self.assertRaises(ValueError):
                load_config(os.path.join(d, "a.json"))


class PlatformSectionsTest(unittest.TestCase):
    def test_macos_sections_are_refused_on_linux(self):
        config = {"npm": {}, "brew": None, "launchd": {}, "users": {}}
        with self.assertRaises(ConfigError) as cm:
            config_mod.check_platform_sections(config, "linux")
        msg = str(cm.exception)
        self.assertIn("'brew', 'launchd'", msg)
        self.assertNotIn("users", msg)
        self.assertIn("linux", msg)

    def test_macos_accepts_them_and_linux_accepts_the_rest(self):
        config_mod.check_platform_sections({s: {} for s in SECTIONS}, "darwin")
        rest = {s: {} for s in SECTIONS if s not in config_mod.DARWIN_SECTIONS}
        config_mod.check_platform_sections(rest, "linux")

    def test_cli_load_exits_on_them(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.yaml")
            _write(path, "dock: {}\n")
            with (
                mock.patch.object(config_mod.sys, "platform", "linux"),
                mock.patch.object(cli, "log") as log,
            ):
                with self.assertRaises(SystemExit):
                    cli._load_merged_config([path])
        self.assertIn("'dock'", log.call_args.args[0])


class TopLevelKeysTest(unittest.TestCase):
    def test_every_section_and_setting_is_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.json")
            keys = sorted(TOP_LEVEL_KEYS - {"include"})
            _write(path, "{" + ", ".join(f'"{k}": null' for k in keys) + "}")

            self.assertEqual(sorted(load_config(path)), keys)

    def test_allowed_keys_follow_the_section_registry(self):
        self.assertIs(ALL_SECTIONS, SECTIONS)
        self.assertLessEqual(set(SECTIONS), TOP_LEVEL_KEYS)

    def test_unknown_key_names_key_file_and_valid_keys(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.yaml")
            _write(path, "npm: {}\nbogus: 1\n")

            with self.assertRaises(ConfigError) as cm:
                load_config(path)

        msg = str(cm.exception)
        self.assertIn("'bogus'", msg)
        self.assertIn(path, msg)
        self.assertIn("valid keys: ", msg)
        self.assertIn("mgmt", msg)
        self.assertIn("stateFile", msg)

    def test_renamed_services_key_hints_mgmt(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.yaml")
            _write(path, "services: {}\n")

            with self.assertRaisesRegex(ConfigError, "use 'mgmt' instead of 'services'"):
                load_config(path)

    def test_unknown_key_in_included_file_names_that_file(self):
        with tempfile.TemporaryDirectory() as d:
            inc = os.path.join(d, "shared", "base.yaml")
            _write(inc, "services: {}\n")
            _write(os.path.join(d, "machines", "h.yaml"), "include: [../shared/base.yaml]\n")

            with mock.patch("tools.config._get_hostname", return_value="h"):
                with self.assertRaises(ConfigError) as cm:
                    load_config_dir(d)

        self.assertIn(inc, str(cm.exception))

    def test_unknown_key_in_host_file_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "machines", "h.json"), '{"npm": {}, "variables": {}}')

            with mock.patch("tools.config._get_hostname", return_value="h"):
                with self.assertRaisesRegex(ConfigError, "'variables'"):
                    load_config_dir(d)

    def test_cli_exits_on_unknown_key(self):
        from tools import cli

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.yaml")
            _write(path, "services: {}\n")

            with mock.patch.object(cli, "log") as log, self.assertRaises(SystemExit) as cm:
                cli._load_merged_config([path])

        self.assertEqual(cm.exception.code, 1)
        self.assertIn("'services'", log.call_args[0][0])

    def test_yaml_syntax_error_is_a_config_error(self):
        from tools import cli

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.yaml")
            _write(path, "files: [\n")

            with self.assertRaisesRegex(ConfigError, path):
                load_config(path)
            with mock.patch.object(cli, "log") as log, self.assertRaises(SystemExit):
                cli._load_merged_config([path])

        self.assertIn(f"Config error in {path}", log.call_args[0][0])

    def test_included_non_mapping_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as d:
            inc = os.path.join(d, "inc.yaml")
            _write(inc, "- a\n- b\n")
            host = os.path.join(d, "h.yaml")
            _write(host, "include: [inc.yaml]\n")

            with self.assertRaisesRegex(ConfigError, f"{inc}: top level must be a mapping"):
                load_config(host)


class NullSectionErrorsTest(unittest.TestCase):
    def test_absent_and_explicit_empty_are_fine(self):
        self.assertEqual(config_mod.null_section_errors({}), {})
        config = {
            "uv": {"packages": {}},
            "files": [],
            "brew": {"casks": [], "trust": {"taps": []}},
            "mgmt": {"arr": {}},
            "dock": {"apps": []},
        }
        self.assertEqual(config_mod.null_section_errors(config), {})

    def test_yaml_bare_keys_are_errors(self):
        import yaml

        config = yaml.safe_load(
            "uv:\n  packages:\nfiles:\nbrew:\n  trust:\n    taps:\nmgmt:\n  arr:\n"
            "sops:\n  secrets:\n    a:\n"
        )
        held = config_mod.null_section_errors(config)
        self.assertEqual(
            held,
            {
                "uv": ["uv.packages must be a mapping, got NoneType (use {} for none)"],
                "files": ["files must be a list, got NoneType (use [] for none)"],
                "brew": ["brew.trust.taps must be a list, got NoneType (use [] for none)"],
                "mgmt": ["mgmt.arr must be a mapping, got NoneType (use {} for none)"],
            },
        )

    def test_null_pacman_protected_holds_the_section(self):
        held = config_mod.null_section_errors({"pacman": {"packages": [], "protected": None}})
        self.assertEqual(
            held,
            {"pacman": ["pacman.protected must be a list, got NoneType (use [] for none)"]},
        )

    def test_null_values_that_mean_defaults_are_not_errors(self):
        # A bare package or secret name installs with defaults; a null defaults
        # value is unmanaged.
        config = {
            "uv": {"packages": {"ruff": None}},
            "sops": {"secrets": {"a": None}},
            "defaults": {"user": {"d": {"k": None}}},
        }
        self.assertEqual(config_mod.null_section_errors(config), {})

    def test_every_section_but_nix_darwin_is_checked(self):
        checked = set(config_mod._MANAGED_KEYS)
        self.assertEqual(set(SECTIONS) - checked, {"nixDarwin"})
        for section in checked:
            self.assertIn(section, config_mod.null_section_errors({section: None}))


class RmHookWarningsTest(unittest.TestCase):
    def test_flags_rm_in_hooks_only(self):
        cfg = {
            "files": [
                {"target": "a", "onChange": "rm -rf ~/Library/Caches/app && killall app"},
                {"target": "b", "onUpdate": "trash ~/x; rm ~/y"},
                {"target": "c", "onChange": "launchctl kickstart -k gui/501/x"},
                {"target": "d", "onChange": "confirm-rmdir x; git rm -q y; npm run build"},
            ],
            "npm": {"packages": {"p": {"postInstall": "rm"}}},
            "templates": {"t": {"content": "rm -rf /", "onChange": "true"}},
        }
        warnings = config_mod.rm_hook_warnings(cfg)
        self.assertEqual(len(warnings), 3, warnings)
        self.assertTrue(warnings[0].startswith("files.0.onChange runs rm; use trash"))
        self.assertTrue(warnings[1].startswith("files.1.onUpdate"))
        self.assertTrue(warnings[2].startswith("npm.packages.p.postInstall"))

    def test_never_echoes_values_or_scans_template_content(self):
        cfg = {
            "templates": {"t": {"secrets": True, "content": {"onChange": "rm hunter2"}}},
            "files": [{"target": "a", "onChange": "rm hunter2"}],
        }
        warnings = config_mod.rm_hook_warnings(cfg)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertTrue(warnings[0].startswith("files.0.onChange runs rm"))
        self.assertNotIn("hunter2", warnings[0])


if __name__ == "__main__":
    unittest.main()
