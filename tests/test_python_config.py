import io
import os
import py_compile
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml
from click.testing import CliRunner

from tools import cli
from tools.config import ConfigError, load_config, load_config_dir, resolve_config, set_machine


class PythonConfigCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(set_machine, None)
        self.tmp = os.path.realpath(tmp.name)

    def write(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def error(self, path, **kwargs):
        with self.assertRaises(ConfigError) as caught:
            load_config(path, **kwargs)
        return str(caught.exception)


class LoadTest(PythonConfigCase):
    def test_dict_or_function(self):
        for text in (
            "config = {'vars': {'a': 1}}\n",
            "def config():\n    return {'vars': {'a': 1}}\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(load_config(self.write("c.py", text)), {"vars": {"a": 1}})

    def test_host_file_flat_and_nested(self):
        for rel in ("a/machines/server.py", "b/machines/server/default.py"):
            with self.subTest(rel=rel):
                self.write(rel, "config = {'vars': {'a': 1}}\n")
                set_machine("server")
                root = os.path.join(self.tmp, rel.split("/")[0])
                self.assertEqual(load_config_dir(root), {"vars": {"a": 1}})

    def test_mixed_includes_equal_yaml(self):
        files = {
            "shared/base": {"vars": {"b": 1, "a": 1}, "brew": {"brews": ["jq", "bat"]}},
            "shared/more": {"brew": {"brews": ["fd"], "casks": ["kitty"]}},
            "machines/server": {"vars": {"a": 2}, "brew": {"brews": ["bat"]}},
        }

        def build(root, python):
            for name, data in files.items():
                ext = {n: "py" if n in python else "yaml" for n in files}
                if name.startswith("machines"):
                    data = {
                        "include": [f"../shared/base.{ext['shared/base']}"]
                        + [f"../shared/more.{ext['shared/more']}"],
                        **data,
                    }
                text = f"config = {data!r}\n" if name in python else yaml.safe_dump(data)
                self.write(f"{root}/{name}.{ext[name]}", text)
            return load_config_dir(os.path.join(self.tmp, root))

        set_machine("server")
        expected = build("yaml", ())
        self.assertEqual(expected["brew"]["brews"], ["jq", "fd", "bat"])
        for i, python in enumerate((("shared/base",), ("machines/server",), tuple(files))):
            with self.subTest(python=python):
                self.assertEqual(build(f"py{i}", python), expected)

    def test_placeholders_resolve_as_in_yaml(self):
        data = {
            "vars": {"dir": "/srv", "home": "${env:PYCONF_TEST}"},
            "sops": {"secrets": {"key": {"path": "/run/key", "sopsFile": "s.yaml"}}},
            "templates": {"t": {"path": "${dir}/t", "content": "k=${sops:key}"}},
            "env": {"vars": {"KEY_FILE": "${sopsPath:key}", "H": "${home}"}},
        }
        python = load_config(self.write("c.py", f"config = {data!r}\n"))
        plain = load_config(self.write("c.yaml", yaml.safe_dump(data, sort_keys=False)))
        self.assertEqual(python, data)
        env = {"PYCONF_TEST": "/home/jane"}
        resolved = resolve_config(python, self.tmp, env=env)
        self.assertEqual(resolved, resolve_config(plain, self.tmp, env=env))
        self.assertEqual(resolved["env"]["vars"], {"KEY_FILE": "/run/key", "H": "/home/jane"})
        self.assertEqual(resolved["templates"]["t"]["content"], "k=${sops:key}")

    def test_print_does_not_reach_dump_output(self):
        path = self.write("c.py", "print('noise')\nconfig = {'vars': {'a': 1}}\n")
        result = CliRunner().invoke(cli.main, ["dump", "--config", path])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, "vars:\n  a: 1\n")
        self.assertIn("noise", result.stderr)

    def test_dataclass_with_string_annotations(self):
        text = (
            "from __future__ import annotations\n"
            "from dataclasses import asdict, dataclass\n"
            "@dataclass\nclass Vars:\n    a: int\n"
            "config = {'vars': asdict(Vars(1))}\n"
        )
        self.assertEqual(load_config(self.write("c.py", text)), {"vars": {"a": 1}})


class ImportTest(PythonConfigCase):
    def test_included_file_imports_from_the_config_dir(self):
        self.write("cfg/lib/ports.py", "from lib.sub.base import BASE\nWEB = BASE + 80\n")
        self.write("cfg/lib/sub/base.py", "BASE = 8000\n")
        self.write("cfg/machines/server.yaml", "include: [server/web.py]\n")
        self.write(
            "cfg/machines/server/web.py",
            "from lib import ports\nconfig = {'vars': {'web': ports.WEB}}\n",
        )
        set_machine("server")
        root = os.path.join(self.tmp, "cfg")
        self.assertEqual(load_config_dir(root), {"vars": {"web": 8080}})

        # A file argument imports from its own directory, or --config-dir for validate.
        web = os.path.join(root, "machines/server/web.py")
        self.assertIn("cannot import name 'ports' from 'lib'", self.error(web))
        for args, code in (([web], 1), ([web, "--config-dir", root], 0)):
            result = CliRunner().invoke(cli.main, ["validate", *args])
            self.assertEqual(result.exit_code, code, result.output)

    def test_nothing_leaks_between_loads(self):
        text = (
            "from lib import x\nx.SEEN.append(1)\nconfig = {'vars': {'v': x.V, 'seen': x.SEEN}}\n"
        )
        paths = []
        for name in ("a", "b"):
            self.write(f"{name}/lib/x.py", f"V = '{name}'\nSEEN = []\n")
            paths.append(self.write(f"{name}/c.py", text))
        modules, path = set(sys.modules), list(sys.path)
        for name, config in (("a", paths[0]), ("b", paths[1]), ("a", paths[0])):
            self.assertEqual(load_config(config), {"vars": {"v": name, "seen": [1]}})
        self.write("a/lib/x.py", "V = 'c'\nSEEN = []\n")
        self.assertEqual(load_config(paths[0])["vars"]["v"], "c")
        self.write("a/lib/x.py", "raise ValueError\n")
        self.error(paths[0])
        self.assertEqual(set(sys.modules), modules)
        self.assertEqual(sys.path, path)

    def test_an_existing_lib_module_survives(self):
        mine = object()
        path = self.write("c.py", "import lib.x\nconfig = {}\n")
        self.write("lib/x.py", "")
        with mock.patch.dict(sys.modules, {"lib": mine}):
            self.assertEqual(load_config(path), {})
            self.assertIs(sys.modules["lib"], mine)
            self.assertNotIn("lib.x", sys.modules)

    def test_config_modules_shadow_nothing(self):
        for name in ("colorsys", "json", "tools"):
            self.write(f"{name}.py", "raise SystemExit('shadowed')\n")
            self.write(f"lib/{name}.py", "raise SystemExit('shadowed')\n")
        path = self.write(
            "c.py",
            "import colorsys, json, tools.state\nconfig = {'vars': {'f': colorsys.__file__}}\n",
        )
        with mock.patch.dict(sys.modules):
            sys.modules.pop("colorsys", None)
            found = load_config(path)["vars"]["f"]
        self.assertFalse(found.startswith(self.tmp), found)

    def test_no_bytecode_is_written(self):
        self.write("lib/x.py", "")
        path = self.write("c.py", "import lib.x\nconfig = {}\n")
        with mock.patch.object(sys, "dont_write_bytecode", False):
            load_config(path)
            self.assertFalse(sys.dont_write_bytecode)
        dirs = [name for _, names, _ in os.walk(self.tmp) for name in names]
        self.assertEqual(dirs, ["lib"])

    def test_cached_bytecode_is_not_read(self):
        path = self.write("c.py", "from lib import x\nconfig = {'vars': {'v': x.V}}\n")
        shared = self.write("lib/x.py", "V = 1\n")
        py_compile.compile(shared, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        self.write("lib/x.py", "V = 2\n")
        self.assertEqual(load_config(path), {"vars": {"v": 2}})

    def test_packages_inside_lib(self):
        self.write("lib/plain/x.py", "V = 1\n")
        self.write("lib/pkg/__init__.py", "from .x import V\n")
        self.write("lib/pkg/x.py", "from lib.plain.x import V as W\nV = W + 1\n")
        path = self.write("c.py", "from lib.pkg import V\nconfig = {'vars': {'v': V}}\n")
        finders = list(sys.meta_path)
        self.assertEqual(load_config(path), {"vars": {"v": 2}})
        self.assertEqual(sys.meta_path, finders)


class ErrorTest(PythonConfigCase):
    def test_code_errors_name_file_and_line(self):
        for text, line, message in (
            ("a = 1\nconfig = {\n", 2, "SyntaxError: '{' was never closed"),
            ("\nconfig = {'vars': nope}\n", 2, "NameError: name 'nope' is not defined"),
            ("def config():\n    return {}['x']\n", 2, "KeyError: 'x'"),
            ("raise SystemExit(3)\n", 1, "SystemExit: 3"),
            ("assert False\n", 1, "AssertionError"),
            ("class E(BaseException): pass\nraise E('x')\n", 2, "E: x"),
            ("class E(Exception):\n    def __str__(self): return 1 / 0\nraise E\n", 3, "E"),
            ("import lib.nope\n", 1, "ModuleNotFoundError: No module named 'lib.nope'"),
            ("import machines\n", 1, "ModuleNotFoundError: No module named 'machines'"),
        ):
            with self.subTest(text=text):
                path = self.write("c.py", text)
                self.assertEqual(self.error(path), f"{path}:{line}: {message}")

    def test_interrupt_passes_through(self):
        path = self.write("c.py", "raise KeyboardInterrupt\n")
        with self.assertRaises(KeyboardInterrupt):
            load_config(path)

    def test_errors_in_a_shared_module_name_both_files(self):
        path = self.write("c.py", "from lib import x\nconfig = x.make()\n")
        shared = self.write("lib/x.py", "def make():\n    return 1 / 0\n")
        self.assertEqual(
            self.error(path), f"{path}:2 -> {shared}:2: ZeroDivisionError: division by zero"
        )
        self.write("lib/x.py", "\ndef make(:\n")
        self.assertIn(f"{path}:1 -> {shared}:2: SyntaxError: ", self.error(path))

    def test_config_missing_or_not_a_dict(self):
        for text, message in (
            ("", "must define `config`"),
            ("config = [1]\n", "top level must be a mapping, got list"),
            ("config = None\n", "top level must be a mapping, got NoneType"),
            ("def config(host): return {}\n", "TypeError: config() missing 1 required"),
        ):
            with self.subTest(text=text):
                path = self.write("c.py", text)
                self.assertTrue(self.error(path).startswith(f"{path}: {message}"))

    def test_values_yaml_cannot_hold(self):
        for value, message in (
            ("{'a': {1}}", "config.vars.a: set is not plain config data (use a list)"),
            ("{'a': [1, (2,)]}", "config.vars.a[1]: tuple is not plain config data (use a list)"),
            ("{1: 'a'}", "config.vars: key 1 must be a str, got int"),
            ("{'a': object()}", "config.vars.a: object is not plain config data"),
            ("OrderedDict()", "config.vars: OrderedDict is not plain config data"),
        ):
            with self.subTest(value=value):
                path = self.write(
                    "c.py", f"from collections import OrderedDict\nconfig = {{'vars': {value}}}\n"
                )
                self.assertEqual(self.error(path), f"{path}: {message}")

    def test_self_referencing_value(self):
        path = self.write("c.py", "config = {}\nconfig['vars'] = config\n")
        self.assertIn(f"{path}: RecursionError", self.error(path))

    def test_unknown_key_and_cli_report(self):
        path = self.write("c.py", "config = {'nope': 1}\n")
        self.assertIn(f"{path}: unknown top-level key(s) 'nope'", self.error(path))
        broken = self.write("broken.py", "config = 1 / 0\n")
        for args in (["validate", broken], ["dump", "--config", broken]):
            result = CliRunner().invoke(cli.main, args)
            self.assertEqual(result.exit_code, 1)
            self.assertIn(f"{broken}:1: ZeroDivisionError", result.output)
            self.assertNotIn("Traceback", result.output)


class WatchTest(PythonConfigCase):
    def test_shared_module_edits_count(self):
        self.write("machines/server.py", "from lib import x\nconfig = {'vars': {'a': x.A}}\n")
        shared = self.write("lib/x.py", "A = 1\n")
        other = self.write("machines/other.py", "config = {}\n")
        set_machine("server")
        watched, seen = set(), []

        def show(merged, *_, **__):
            seen.append(merged["vars"]["a"])
            return True

        def run():
            with (
                mock.patch.object(cli, "show_diff", side_effect=show),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                cli._watch_run([self.tmp], (), False, [], None, watched)

        run()
        self.assertTrue(cli.is_watched(shared, watched))
        self.assertTrue(cli.is_watched(os.path.join(self.tmp, "lib/new.py"), watched))
        self.assertFalse(cli.is_watched(other, watched))
        self.write("lib/x.py", "A = 2\n")
        run()
        self.assertEqual(seen, [1, 2])

    def test_yaml_config_does_not_watch_lib(self):
        self.write("machines/server.yaml", "vars: {a: 1}\n")
        set_machine("server")
        loaded = []
        load_config_dir(self.tmp, loaded)
        self.assertNotIn(os.path.join(self.tmp, "lib"), loaded)


if __name__ == "__main__":
    unittest.main()
