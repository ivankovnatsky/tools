"""Tests for login items: app paths and names reach osascript as argv."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import click
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import common  # noqa: E402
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

    def test_add_expands_home(self):
        with tempfile.TemporaryDirectory() as home:
            os.mkdir(os.path.join(home, "A.app"))
            with (
                mock.patch.dict(os.environ, {"HOME": home}),
                mock.patch("subprocess.run") as run,
            ):
                run.return_value.returncode = 0
                self.assertTrue(login.login_add("~/A.app"))
            self.assertEqual(run.call_args.args[0][-1], os.path.join(home, "A.app"))

    def test_remove_by_path_deletes_listed_path_and_verifies(self):
        items = [
            {"name": "A", "path": "/Applications/A.app/"},
            {"name": "B", "path": "/Applications/B.app"},
        ]

        def delete(cmd, **_kw):
            items[:] = [i for i in items if i["path"] != cmd[-1]]
            return mock.Mock(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(login, "login_items_status", lambda: (True, list(items))),
            mock.patch("subprocess.run", side_effect=delete) as run,
        ):
            self.assertTrue(login.login_remove("/Applications/A.app"))
        cmd = run.call_args.args[0]
        self.assertIn("whose path is (item 1 of argv)", " ".join(cmd))
        self.assertEqual(cmd[-1], "/Applications/A.app/")
        self.assertEqual([i["name"] for i in items], ["B"])

    def test_remove_by_path_fails_when_item_stays(self):
        items = [{"name": "A", "path": "/Applications/A.app"}]
        with (
            mock.patch.object(login, "login_items_status", lambda: (True, items)),
            mock.patch("subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            self.assertFalse(login.login_remove("/Applications/A.app"))


class LoginPathTest(unittest.TestCase):
    """A path entry is matched by path, so a same-name item elsewhere does not count."""

    def setUp(self):
        self.items = [{"name": "A", "path": "/Users/me/Applications/Home Manager Apps/A.app"}]
        self.added = []
        self.removed = []
        for patch in (
            mock.patch.object(common, "NO_STATE", True),
            mock.patch.object(login, "is_macos", lambda: True),
            mock.patch.object(login, "login_items_status", lambda: (True, self.items)),
            mock.patch.object(login, "login_add", lambda a: self.added.append(a) or True),
            mock.patch.object(login, "login_remove", lambda a: self.removed.append(a) or True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *args):
        @click.group()
        def cli():
            pass

        login.register(cli)
        return CliRunner().invoke(cli, ["login", *args])

    def test_add_path_ignores_same_name_elsewhere(self):
        self.assertEqual(self.run_cli("add", "/Applications/A.app").exit_code, 0)
        self.assertEqual(self.added, ["/Applications/A.app"])

    def test_add_path_skips_same_path(self):
        path = self.items[0]["path"]
        self.assertEqual(self.run_cli("add", path + "/").exit_code, 0)
        self.assertEqual(self.added, [])

    def test_add_name_matches_by_name(self):
        self.assertEqual(self.run_cli("add", "A").exit_code, 0)
        self.assertEqual(self.added, [])

    def test_remove_path(self):
        path = self.items[0]["path"]
        self.assertEqual(self.run_cli("remove", "/Applications/A.app").exit_code, 1)
        self.assertEqual(self.removed, [])
        self.assertEqual(self.run_cli("remove", path).exit_code, 0)
        self.assertEqual(self.removed, [path])


class LoginRemovePathTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.items = [{"name": "A", "path": "/Apps, Old/A.app"}]
        self.removed = []

        def remove(entry):
            self.removed.append(entry)
            self.items = [i for i in self.items if i["path"] != entry]
            return True

        for patch in (
            mock.patch.object(common, "_get_state_dir", lambda: Path(self.dir.name)),
            mock.patch.object(login, "is_macos", lambda: True),
            mock.patch.object(login, "login_items_status", lambda: (True, self.items)),
            mock.patch.object(login, "login_remove", remove),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *args):
        @click.group()
        def cli():
            pass

        login.register(cli)
        return CliRunner().invoke(cli, ["login", *args])

    def test_comma_path_is_one_entry(self):
        self.assertEqual(self.run_cli("remove", "/Apps, Old/A.app").exit_code, 0)
        self.assertEqual(self.removed, ["/Apps, Old/A.app"])

    def test_missing_path_fails(self):
        self.assertEqual(self.run_cli("remove", "/Apps/None.app").exit_code, 1)
        self.assertEqual(self.removed, [])

    def test_path_removal_forgets_name_record(self):
        common.write_list_state(login.STATE, ["A", "B"])
        self.assertEqual(self.run_cli("remove", "/Apps, Old/A.app").exit_code, 0)
        self.assertEqual(common.list_state(login.STATE), ["B"])


class LoginStateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.items = ["A", "B"]
        self.failing = set()
        for patch in (
            mock.patch.object(common, "_get_state_dir", lambda: Path(self.dir.name)),
            mock.patch.object(login, "is_macos", lambda: True),
            mock.patch.object(login, "quit_app", lambda _: False),
            mock.patch.object(login, "login_list_status", lambda: (True, self.items)),
            mock.patch.object(login, "login_add", self.add),
            mock.patch.object(login, "login_remove", self.remove),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, app):
        if app in self.failing:
            return False
        self.items = self.items + [app]
        return True

    def remove(self, app):
        if app in self.failing:
            return False
        self.items = [i for i in self.items if i != app]
        return True

    def state(self):
        return common.list_state(login.STATE)

    def run_cli(self, *args):
        @click.group()
        def cli():
            pass

        login.register(cli)
        return CliRunner().invoke(cli, ["login", *args])

    def test_set_does_not_record_failed_add(self):
        self.failing = {"C"}
        self.assertFalse(login.login_set(["A", "B", "C"]))
        self.assertEqual(self.state(), ["A", "B"])
        self.failing = set()
        self.run_cli("add", "A,B,C")
        self.assertIn("C", self.items)

    def test_remove_updates_state(self):
        self.items = ["A"]
        self.run_cli("set", "A,B")
        self.assertEqual(self.state(), ["A", "B"])
        self.assertEqual(self.run_cli("remove", "B").exit_code, 0)
        self.assertEqual(self.state(), ["A"])
        self.run_cli("add", "A,B")
        self.assertIn("B", self.items)


if __name__ == "__main__":
    unittest.main()
