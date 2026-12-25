import json
import os
import tempfile
import unittest
from unittest import mock

from tools import cli, privilege
from tools.config import TOP_LEVEL_KEYS
from tools.user import settingsctl

SPEC = {
    "fullDiskAccess": ["kitty", "Terminal"],
    "accessibility": ["Hammerspoon"],
    "loginItems": ["Hammerspoon", "LosslessSwitcher"],
}
S = "/bin/settings"
PANES = {"fullDiskAccess": "fulldiskaccess", "accessibility": "accessibility"}


def _login_entry(item):
    """A fake login item: a bare name lives at /Applications/<name>.app."""
    return item if isinstance(item, tuple) else (item, f"/Applications/{item}.app")


class FakeCli:
    """Live panes ({name: enabled}) and login items behind `settings --no-state ...`.
    Login items are names or (name, path); `old_login` drops `login list --json`."""

    def __init__(self):
        self.panes = {"fulldiskaccess": {}, "accessibility": {}}
        self.login = []
        self.old_login = False
        self.unreadable = set()
        self.stuck = set()
        self.location = False
        # `scaling --status --json` initPending; None: a settings without --json
        self.scaling_pending = None
        self.calls = []
        self.envs = []

    def run(self, cmd, env=None, cwd=None):
        assert cmd[0] == S and cmd[1] == "--no-state", cmd
        args = cmd[2:]
        self.calls.append(args)
        self.envs.append(env)
        verb = args[0]
        if args[1:2] == ["list"]:
            if verb in self.unreadable:
                return 1, "", "could not read"
            if verb == "login" and "--json" in args:
                if self.old_login:
                    return 2, "", "Error: No such option: --json"
                rows = [dict(zip(("name", "path"), _login_entry(i))) for i in self.login]
                return 0, json.dumps({"items": rows}), ""
            if verb == "login":
                names = [_login_entry(i)[0] for i in self.login]
                return 0, "\n".join(names) or "No login items found.", ""
            rows = [{"name": n, "enabled": on} for n, on in self.panes[verb].items()]
            return 0, json.dumps({"items": rows}), ""
        assert "set" not in args[1:2], args
        if args == ["scaling", "--status", "--json"]:
            if self.scaling_pending is None:
                return 2, "", "Error: No such option '--json'."
            pending = None if self.scaling_pending == "unknown" else self.scaling_pending
            return 0, json.dumps({"mode": "default", "initPending": pending}), ""
        if args == ["location", "--status"]:
            return 0, f"Location Services: {'enabled' if self.location else 'disabled'}\n", ""
        if verb in ("appearance", "scaling", "location"):
            if "--init" in self.stuck:
                return 1, "", ""
            if verb == "scaling" and self.scaling_pending is True:
                self.scaling_pending = False
            return 0, "", ""
        ok = True
        names = args[-1].split(",")
        for name in names:
            plain = name.partition("=")[0]
            if verb == "login":
                plain = plain.rsplit("/", 1)[-1].removesuffix(".app")
            if plain in self.stuck:
                ok = False
                continue
            if verb == "login":
                entries = [_login_entry(i) for i in self.login]
                at = 1 if "/" in name else 0
                if args[1] == "add" and name not in [e[at] for e in entries]:
                    self.login.append((plain, name) if at else plain)
                if args[1] == "remove":
                    hits = [i for i, e in zip(self.login, entries) if e[at] == name]
                    for item in hits if at else hits[:1]:
                        self.login.remove(item)
            elif args[1] == "revoke":
                if verb == "accessibility":
                    self.panes[verb].pop(plain, None)
                elif plain in self.panes[verb]:
                    self.panes[verb][plain] = False
            else:
                self.panes[verb][plain] = True
        return (0 if ok else 1), "", ""

    def changes(self):
        return [c for c in self.calls if c[1:2] not in (["list"], ["--status"])]


class SettingsctlCase(unittest.TestCase):
    def setUp(self):
        for patch in (
            mock.patch.object(settingsctl.sys, "platform", "darwin"),
            mock.patch.object(settingsctl, "_legacy_appearance_marker", lambda: "/nonexistent"),
            mock.patch.object(settingsctl, "_app_exists", lambda p: p not in self.missing),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake = FakeCli()
        self.missing = set()

    def grant(self, key, *names, on=True):
        for name in names:
            self.fake.panes[PANES[key]][name] = on

    def _install(self, raw, state=None):
        self.fake.calls = []
        ok = settingsctl.install_settingsctl(
            raw, which=lambda _: S, run=self.fake.run, root=False, state=state
        )
        return ok, self.fake.changes()

    def diff(self, raw, which=lambda _: S, state=None):
        self.fake.calls = []
        rows = settingsctl.diff_settingsctl(
            raw, which=which, run=self.fake.run, root=False, executable=lambda _: False, state=state
        )
        self.assertEqual(self.fake.changes(), [])
        return rows

    def assert_preview_matches(self, raw, state, commands):
        """Rows from diff are exactly the commands deploy ran, in order."""
        rows = self.diff(raw, state=state)
        ran = [
            "  {} settings {}".format(
                "-" if c[1] in ("revoke", "remove") else "~" if c[1:2] == ["--init"] else "+",
                settingsctl._shown(c),
            )
            for c in commands
        ]
        self.assertEqual(rows, ran)


class SettingsctlTest(SettingsctlCase):
    def test_enables_and_adds_each_declared_list(self):
        expected = [
            ["fulldiskaccess", "--enable", "kitty,Terminal"],
            ["accessibility", "enable", "Hammerspoon"],
            ["login", "add", "Hammerspoon"],
            ["login", "add", "LosslessSwitcher"],
        ]
        self.assert_preview_matches(SPEC, {}, expected)
        ok, commands = self._install(SPEC)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)

    def test_failure_fails_deploy(self):
        self.fake.stuck.add("A")
        ok, commands = self._install({"accessibility": ["A"]})
        self.assertFalse(ok)
        self.assertEqual(commands, [["accessibility", "enable", "A"]])

    def test_only_what_is_not_live_runs(self):
        self.grant("fullDiskAccess", "Terminal", "determinate-nixd")
        self.grant("fullDiskAccess", "kitty", on=False)
        self.fake.login = ["Hammerspoon", "HandAdded"]
        self.assertEqual(
            self.diff(SPEC),
            [
                "  + settings fulldiskaccess --enable kitty",
                "  + settings accessibility enable Hammerspoon",
                "  + settings login add LosslessSwitcher",
            ],
        )

    def test_recorded_lists_skip_pane_reads(self):
        state = {
            "settingsctl": {
                "fullDiskAccess": ["Terminal", "kitty"],
                "accessibility": ["Hammerspoon"],
                "loginItems": ["Hammerspoon", "LosslessSwitcher"],
            }
        }
        self.fake.login = ["LosslessSwitcher", "Hammerspoon"]
        self.assertEqual(self.diff(SPEC, state=state), [])
        ok, commands = self._install(SPEC, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(self.fake.calls, [["login", "list", "--json"]])

    def test_app_paths_compare_by_name(self):
        self.grant("accessibility", "Muxy")
        self.fake.login = [("Home App", "/Users/me/Applications/Home App.app/")]
        raw = {
            "accessibility": ["Muxy=/Applications/Muxy.app"],
            "loginItems": ["/Users/me/Applications/Home App.app"],
        }
        self.assertEqual(self.diff(raw), [])

    def test_login_item_path_replaces_same_name_elsewhere(self):
        stale = "/Users/me/Applications/Home Manager Apps/NextDNS.app"
        self.fake.login = [("NextDNS", stale), "Hammerspoon"]
        raw = {"loginItems": ["/Applications/NextDNS.app", "Hammerspoon"]}
        expected = [["login", "add", "/Applications/NextDNS.app"], ["login", "remove", stale]]
        self.assert_preview_matches(raw, {}, expected)
        state = {}
        ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(self.fake.login, ["Hammerspoon", ("NextDNS", "/Applications/NextDNS.app")])
        self.assertEqual(state["settingsctl"], {"loginItems": ["Hammerspoon", "NextDNS"]})
        self.assertEqual(self.diff(raw, state=state), [])

    def test_login_item_at_path_still_drops_same_name_elsewhere(self):
        stale = "/Users/me/Applications/Home Manager Apps/NextDNS.app"
        self.fake.login = [("NextDNS", stale), "NextDNS"]
        raw = {"loginItems": ["/Applications/NextDNS.app"]}
        expected = [["login", "remove", stale]]
        self.assert_preview_matches(raw, {}, expected)
        ok, commands = self._install(raw, state={})
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(self.fake.login, ["NextDNS"])
        self.assertEqual(self.diff(raw), [])

    def test_missing_declared_app_keeps_stale_item(self):
        stale = "/Users/me/Applications/Home Manager Apps/NextDNS.app"
        self.fake.login = [("NextDNS", stale)]
        self.missing.add("/Applications/NextDNS.app")
        self.assertEqual(self.diff({"loginItems": ["/Applications/NextDNS.app"]}), [])

    def test_missing_declared_app_at_its_item_keeps_stale_item(self):
        stale = "/Users/me/Applications/Home Manager Apps/NextDNS.app"
        self.fake.login = ["NextDNS", ("NextDNS", stale)]
        self.missing.add("/Applications/NextDNS.app")
        self.assertEqual(self.diff({"loginItems": ["/Applications/NextDNS.app"]}), [])

    def test_tilde_uses_passwd_home_not_env(self):
        pw = mock.Mock(pw_dir="/Users/me")
        with (
            mock.patch.object(settingsctl.pwd, "getpwuid", return_value=pw),
            mock.patch.dict(settingsctl.os.environ, {"HOME": "/var/root"}),
        ):
            self.assertEqual(
                settingsctl._norm("~/Applications/X.app"), "/Users/me/Applications/X.app"
            )
            self.fake.login = [("X", "/Users/me/Applications/X.app")]
            self.assertEqual(self.diff({"loginItems": ["~/Applications/X.app"]}), [])

    def test_dropped_name_removes_every_path(self):
        self.fake.login = [("X", "/a/X.app"), ("X", "/b/X.app"), "Y"]
        state = {"settingsctl": {"loginItems": ["X"]}}
        expected = [["login", "remove", "/a/X.app"], ["login", "remove", "/b/X.app"]]
        self.assert_preview_matches({}, state, expected)
        ok, commands = self._install({}, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(self.fake.login, ["Y"])

    def test_symlinked_app_folder_matches_resolved_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(os.path.realpath(tmp), "store", "Applications")
            os.makedirs(os.path.join(real, "X.app"))
            link = os.path.join(tmp, "Home Manager Apps")
            os.symlink(real, link)
            self.fake.login = [("X", os.path.join(real, "X.app"))]
            raw = {"loginItems": [os.path.join(link, "X.app")]}
            self.assertEqual(self.diff(raw), [])
            self.fake.login = [("X", os.path.join(link, "X.app"))]
            raw = {"loginItems": [os.path.join(real, "X.app")]}
            self.assertEqual(self.diff(raw), [])

    def test_failed_add_keeps_stale_item(self):
        stale = "/Users/me/Applications/Home Manager Apps/NextDNS.app"
        self.fake.login = [("NextDNS", stale)]
        self.fake.stuck.add("NextDNS")
        ok, commands = self._install({"loginItems": ["/Applications/NextDNS.app"]}, state={})
        self.assertFalse(ok)
        self.assertEqual(commands, [["login", "add", "/Applications/NextDNS.app"]])
        self.assertEqual(self.fake.login, [("NextDNS", stale)])

    def test_second_declared_path_is_added(self):
        self.fake.login = [("X", "/a/X.app")]
        raw = {"loginItems": ["/a/X.app", "/b/X.app"]}
        self.assertEqual(self.diff(raw), ["  + settings login add /b/X.app"])

    def test_declared_paths_never_remove_each_other(self):
        self.fake.login = [("X", "/a/X.app"), ("X", "/b/X.app"), ("X", "/c/X.app")]
        raw = {"loginItems": ["/a/X.app", "/b/X.app"]}
        expected = [["login", "remove", "/c/X.app"]]
        self.assert_preview_matches(raw, {}, expected)
        ok, commands = self._install(raw, state={})
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(self.diff(raw), [])

    def test_login_item_name_matches_any_path(self):
        self.fake.login = [("NextDNS", "/Users/me/Applications/Home Manager Apps/NextDNS.app")]
        self.assertEqual(self.diff({"loginItems": ["NextDNS"]}), [])

    def test_login_item_without_path_matches_by_name(self):
        self.fake.login = [("NextDNS", None)]
        self.assertEqual(self.diff({"loginItems": ["/Applications/NextDNS.app"]}), [])

    def test_old_settings_lists_login_items_by_name(self):
        self.fake.old_login = True
        self.fake.login = [("Home App", "/elsewhere/Home App.app")]
        raw = {"loginItems": ["/Users/me/Applications/Home App.app", "New"]}
        self.assertEqual(self.diff(raw), ["  + settings login add New"])
        self.assertEqual(self.fake.calls, [["login", "list", "--json"], ["login", "list"]])

    def test_enable_passes_app_paths(self):
        self.assertEqual(
            self.diff({"accessibility": ["Muxy=/Applications/Muxy.app"]}),
            ["  + settings accessibility enable Muxy=/Applications/Muxy.app"],
        )

    def test_no_login_items_reads_as_empty(self):
        self.assertEqual(self.diff({"loginItems": ["A"]}), ["  + settings login add A"])

    def test_missing_cli_is_reported_for_any_user_key(self):
        rows = self.diff({"accessibility": ["A"]}, which=lambda _: None)
        self.assertIn("`settings` not found", rows[0])

    def test_invalid_config_runs_nothing(self):
        raw = {"accessibility": ["A,B"], "camera": []}
        self.assertEqual(len(settingsctl.diff_settingsctl(raw)), 2)
        ok, commands = self._install(raw)
        self.assertFalse(ok)
        self.assertEqual(commands, [])

    def test_empty_list_is_rejected(self):
        for key in set(settingsctl.KEYS) - set(settingsctl.LIST_KEYS):
            with self.subTest(key=key):
                raw = {**SPEC, key: []}
                self.assertEqual(len(settingsctl.diff_settingsctl(raw)), 1)
                ok, commands = self._install(raw)
                self.assertFalse(ok)
                self.assertEqual(commands, [])

    def test_missing_binary(self):
        self.assertFalse(settingsctl.install_settingsctl(SPEC, which=lambda _: None))

    def test_user_runs_get_home_from_passwd_without_sudo_vars(self):
        entry = mock.Mock(pw_dir="/Users/me")
        sudo = {k: "root" for k in settingsctl.SUDO_VARS}
        with (
            mock.patch.dict(settingsctl.os.environ, {"HOME": "/var/root", "KEEP": "1", **sudo}),
            mock.patch.object(settingsctl.pwd, "getpwuid", return_value=entry),
        ):
            self.assertTrue(self._install({"accessibility": ["A"]})[0])
            self.diff({"loginItems": ["A"]})
        self.assertGreaterEqual(len(self.fake.envs), 2)
        for env in self.fake.envs:
            self.assertEqual(env["HOME"], "/Users/me")
            self.assertEqual(env["KEEP"], "1")
            self.assertFalse(set(settingsctl.SUDO_VARS) & set(env))

    def test_root_runs_keep_their_env(self):
        envs = []

        def run(cmd, env=None, cwd=None):
            envs.append(env)
            return 0, json.dumps({"timeZone": "UTC", "matches": True}), ""

        self.assertTrue(
            settingsctl.install_settingsctl(
                {"timeZone": "UTC"},
                run=run,
                root=True,
                executable=lambda _: True,
                paths={"uvBin": "/bin"},
            )
        )
        self.assertEqual(envs, [None])


class ListRecordTest(SettingsctlCase):
    """state.json records what tools granted; recorded names that leave config are revoked."""

    def test_records_granted_names(self):
        state = {}
        ok, _ = self._install(SPEC, state=state)
        self.assertTrue(ok)
        self.assertEqual(
            state["settingsctl"],
            {
                "fullDiskAccess": ["Terminal", "kitty"],
                "accessibility": ["Hammerspoon"],
                "loginItems": ["Hammerspoon", "LosslessSwitcher"],
            },
        )

    def test_adopts_live_grants(self):
        self.grant("fullDiskAccess", "Terminal", "kitty")
        self.grant("accessibility", "Hammerspoon", "Other")
        self.fake.login = ["LosslessSwitcher", "Hammerspoon"]
        state = {}
        ok, commands = self._install(SPEC, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state["settingsctl"]["accessibility"], ["Hammerspoon"])

    def removed_state(self):
        return {
            "settingsctl": {
                "fullDiskAccess": ["kitty"],
                "accessibility": ["A", "B"],
                "loginItems": ["L1", "L2"],
            }
        }

    def test_removed_keys_revoke_only_recorded_names(self):
        expected = [
            ["fulldiskaccess", "revoke", "kitty"],
            ["accessibility", "revoke", "A,B"],
            ["login", "remove", "L1"],
        ]
        for raw in (None, {}, {"fullDiskAccess": [], "accessibility": [], "loginItems": []}):
            with self.subTest(raw=raw):
                self.grant("fullDiskAccess", "kitty", "other")
                self.grant("accessibility", "A", "B", "Hand")
                self.fake.login = ["L1", "HandAdded"]
                self.assertTrue(settingsctl.has_work(raw, self.removed_state()))
                self.assert_preview_matches(raw, self.removed_state(), expected)
                state = self.removed_state()
                ok, commands = self._install(raw, state=state)
                self.assertTrue(ok)
                self.assertEqual(commands, expected)
                self.assertNotIn("settingsctl", state)
                self.assertFalse(settingsctl.has_work(None, state))
                self.assertEqual(self.fake.panes["fulldiskaccess"]["other"], True)
                self.assertIn("Hand", self.fake.panes["accessibility"])
                self.assertEqual(self.fake.login, ["HandAdded"])

    def test_failed_revoke_stays_recorded(self):
        self.grant("fullDiskAccess", "kitty")
        self.grant("accessibility", "A", "B")
        self.fake.login = ["L1", "L2"]
        self.fake.stuck |= {"kitty", "B", "L2"}
        state = self.removed_state()
        ok, _ = self._install(None, state=state)
        self.assertFalse(ok)
        self.assertEqual(
            state["settingsctl"],
            {"fullDiskAccess": ["kitty"], "accessibility": ["B"], "loginItems": ["L2"]},
        )
        self.assertEqual(
            self.diff(None, state=state),
            [
                "  - settings fulldiskaccess revoke kitty",
                "  - settings accessibility revoke B",
                "  - settings login remove L2",
            ],
        )

    def test_failed_revoke_with_unreadable_pane_stays_recorded(self):
        self.fake.unreadable.add("accessibility")
        self.fake.stuck.add("B")
        state = {"settingsctl": {"accessibility": ["A", "B"]}}
        ok, _ = self._install(None, state=state)
        self.assertFalse(ok)
        self.assertEqual(state["settingsctl"], {"accessibility": ["A", "B"]})

    def test_shrunk_list_revokes_only_dropped_names(self):
        state = {"settingsctl": {"accessibility": ["A", "B"], "fullDiskAccess": ["k", "t"]}}
        self.grant("accessibility", "A", "B", "X")
        self.grant("fullDiskAccess", "k", "t")
        raw = {"accessibility": ["A"], "fullDiskAccess": ["k"]}
        expected = [["fulldiskaccess", "revoke", "t"], ["accessibility", "revoke", "B"]]
        self.assert_preview_matches(raw, state, expected)
        ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(state["settingsctl"], {"accessibility": ["A"], "fullDiskAccess": ["k"]})
        self.assertIn("X", self.fake.panes["accessibility"])

    def test_new_names_enable_and_dropped_revoke(self):
        state = {"settingsctl": {"accessibility": ["A", "C"]}}
        self.grant("accessibility", "A", "C", "X")
        raw = {"accessibility": ["A", "B=/Applications/B.app"]}
        expected = [
            ["accessibility", "enable", "B=/Applications/B.app"],
            ["accessibility", "revoke", "C"],
        ]
        self.assert_preview_matches(raw, state, expected)
        ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertEqual(state["settingsctl"], {"accessibility": ["A", "B"]})

    def test_partial_enable_leaves_failed_names_unconfirmed(self):
        self.grant("fullDiskAccess", "old", "Z")
        self.fake.stuck.add("B")
        state = {"settingsctl": {"fullDiskAccess": ["old", "Z"]}}
        ok, commands = self._install({"fullDiskAccess": ["A", "B", "Z"]}, state=state)
        self.assertFalse(ok)
        self.assertEqual(
            commands,
            [["fulldiskaccess", "--enable", "A,B"], ["fulldiskaccess", "revoke", "old"]],
        )
        self.assertEqual(
            state["settingsctl"],
            {"fullDiskAccess": ["A", "B", "Z"], "unconfirmed": {"fullDiskAccess": ["B"]}},
        )

    def test_failed_enable_with_unreadable_pane_is_retried(self):
        self.fake.unreadable.add("accessibility")
        self.fake.stuck.add("A")
        raw = {"accessibility": ["A", "C"]}
        state = {"settingsctl": {"accessibility": ["C"]}}
        ok, commands = self._install(raw, state=state)
        self.assertFalse(ok)
        self.assertEqual(commands, [["accessibility", "enable", "A"]])
        self.assertEqual(
            state["settingsctl"],
            {"accessibility": ["A", "C"], "unconfirmed": {"accessibility": ["A"]}},
        )
        retry = [["accessibility", "enable", "A"]]
        unknown = [
            "  ? settings accessibility enable A: could not read the accessibility list"
            " (settings accessibility list: could not read)"
        ]
        self.assertEqual(self.diff(raw, state=state), unknown)
        ok, commands = self._install(raw, state=state)
        self.assertFalse(ok)
        self.assertEqual(commands, retry)
        self.fake.stuck.clear()
        self.assertEqual(self.diff(raw, state=state), unknown)
        ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, retry)
        self.assertEqual(state["settingsctl"], {"accessibility": ["A", "C"]})
        self.assertEqual(self.diff(raw, state=state), [])

    def test_unreadable_pane_is_unknown_not_pending(self):
        self.fake.unreadable.add("fulldiskaccess")
        raw = {"fullDiskAccess": ["Rex", "Rex Server"]}
        self.assertEqual(
            self.diff(raw),
            [
                "  ? settings fulldiskaccess --enable 'Rex,Rex Server': could not read the"
                " fulldiskaccess list (settings fulldiskaccess list: could not read)"
            ],
        )
        ok, commands = self._install(raw, state={})
        self.assertTrue(ok)
        self.assertEqual(commands, [["fulldiskaccess", "--enable", "Rex,Rex Server"]])

    def test_no_accessibility_skips_the_remaining_pane_steps(self):
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:3] == ["fulldiskaccess"] and cmd[3:4] == ["--enable"]:
                self.fake.calls.append(cmd[2:])
                return settingsctl.NO_ACCESS_EXIT, "", "Give kitty Accessibility"
            return orig(cmd, env, cwd)

        self.fake.run = run
        raw = {"fullDiskAccess": ["A"], "accessibility": ["B"], "loginItems": ["L"]}
        with mock.patch.object(settingsctl, "log") as log:
            ok, commands = self._install(raw, state={})
        self.assertFalse(ok)
        self.assertEqual(commands, [["fulldiskaccess", "--enable", "A"], ["login", "add", "L"]])
        lines = [c.args[0] for c in log.call_args_list]
        self.assertEqual(sum("Give kitty Accessibility" in line for line in lines), 1)
        self.assertTrue(any("skipping settings accessibility enable B" in line for line in lines))

    def test_unconfirmed_names_are_revoked_when_dropped(self):
        self.grant("accessibility", "A", on=False)
        state = {"settingsctl": {"accessibility": ["A"], "unconfirmed": {"accessibility": ["A"]}}}
        expected = [["accessibility", "revoke", "A"]]
        self.assert_preview_matches(None, state, expected)
        ok, commands = self._install(None, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, expected)
        self.assertNotIn("settingsctl", state)

    def test_unconfirmed_name_seen_live_is_confirmed(self):
        self.grant("accessibility", "A")
        state = {"settingsctl": {"accessibility": ["A"], "unconfirmed": {"accessibility": ["A"]}}}
        self.assertEqual(self.diff({"accessibility": ["A"]}, state=state), [])
        ok, commands = self._install({"accessibility": ["A"]}, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state["settingsctl"], {"accessibility": ["A"]})

    def test_failed_accessibility_revoke_of_disabled_row_stays_recorded(self):
        self.grant("accessibility", "A", on=False)
        self.fake.stuck.add("A")
        state = {"settingsctl": {"accessibility": ["A"]}}
        ok, commands = self._install(None, state=state)
        self.assertFalse(ok)
        self.assertEqual(commands, [["accessibility", "revoke", "A"]])
        self.assertEqual(state["settingsctl"], {"accessibility": ["A"]})
        self.assertEqual(self.diff(None, state=state), ["  - settings accessibility revoke A"])

    def test_failed_login_add_leaves_it_unconfirmed(self):
        self.fake.login = ["L2"]
        self.fake.stuck.add("N2")
        state = {"settingsctl": {"loginItems": ["L2"]}}
        raw = {"loginItems": ["N1", "N2"]}
        ok, _ = self._install(raw, state=state)
        self.assertFalse(ok)
        self.assertEqual(
            state["settingsctl"],
            {"loginItems": ["N1", "N2"], "unconfirmed": {"loginItems": ["N2"]}},
        )
        self.assertEqual(self.fake.login, ["N1"])
        self.assertEqual(self.diff(raw, state=state), ["  + settings login add N2"])

    def test_unreadable_login_items_fail_the_section(self):
        self.fake.unreadable.add("login")
        raw = {"loginItems": ["L1", "L2"]}
        state = {"settingsctl": {"loginItems": ["L1", "L2"]}}
        rows = self.diff(raw, state=state)
        self.assertEqual(rows, ["  ? loginItems: settings login list: could not read"])
        ok, commands = self._install(raw, state=state)
        self.assertFalse(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state["settingsctl"], {"loginItems": ["L1", "L2"]})

    def test_unreadable_login_items_still_retry_unconfirmed(self):
        self.fake.unreadable.add("login")
        raw = {"loginItems": ["L1", "L2"]}
        state = {"settingsctl": {"loginItems": ["L1", "L2"], "unconfirmed": {"loginItems": ["L2"]}}}
        self.assertEqual(
            self.diff(raw, state=state),
            ["  ? loginItems: settings login list: could not read", "  + settings login add L2"],
        )
        ok, commands = self._install(raw, state=state)
        self.assertFalse(ok)
        self.assertEqual(commands, [["login", "add", "L2"]])
        self.assertEqual(state["settingsctl"], {"loginItems": ["L1", "L2"]})

    def test_login_items_already_gone_are_forgotten(self):
        self.fake.login = ["L1"]
        state = {"settingsctl": {"loginItems": ["L1", "L2"]}}
        ok, commands = self._install({"loginItems": ["L1"]}, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state["settingsctl"], {"loginItems": ["L1"]})

    def test_missing_cli_keeps_records_of_removed_section(self):
        state = self.removed_state()
        rows = self.diff(None, which=lambda _: None, state=state)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith("  ! `settings` not found"), rows)
        self.assertIn(settingsctl.KEEP_CLI, rows[0])
        self.assertFalse(settingsctl.install_settingsctl(None, which=lambda _: None, state=state))
        self.assertEqual(state, self.removed_state())

    def test_missing_cli_keeps_records_while_section_is_declared(self):
        state = self.removed_state()
        raw = {"accessibility": ["Other"]}
        self.assertFalse(settingsctl.install_settingsctl(raw, which=lambda _: None, state=state))
        self.assertEqual(state, self.removed_state())
        self.assertIn("`settings` not found", self.diff(raw, which=lambda _: None, state=state)[0])

    def test_root_ignores_records(self):
        state = self.removed_state()
        ok = settingsctl.install_settingsctl(
            {"timeZone": "UTC"},
            root=True,
            which=lambda _: None,
            executable=lambda _: False,  # never the machine's own settings
            state=state,
        )
        self.assertFalse(ok)
        self.assertEqual(state, self.removed_state())


class AppearanceInitTest(SettingsctlCase):
    def test_runs_once_and_records(self):
        raw = {"appearanceInit": True}
        state = {}
        self.assert_preview_matches(raw, state, [["appearance", "--init"]])
        ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [["appearance", "--init"]])
        self.assertEqual(state, {"settingsctl": {"appearanceInit": True}})
        self.assertEqual(self.diff(raw, state=state), [])
        self.assertEqual(self._install(raw, state=state), (True, []))

    def test_failure_is_not_recorded(self):
        self.fake.stuck.add("--init")
        state = {}
        ok, _ = self._install({"appearanceInit": True}, state=state)
        self.assertFalse(ok)
        self.assertEqual(state, {})

    def test_false_does_nothing(self):
        self.assertEqual(self.diff({"appearanceInit": False}), [])

    def test_legacy_marker_counts_as_already_inited(self):
        with tempfile.NamedTemporaryFile() as marker:
            with mock.patch.object(settingsctl, "_legacy_appearance_marker", lambda: marker.name):
                raw = {"appearanceInit": True}
                state = {}
                self.assertEqual(self.diff(raw, state=state), [])
                ok, commands = self._install(raw, state=state)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state, {"settingsctl": {"appearanceInit": True}})

    def test_leaving_config_forgets_the_record(self):
        state = {"settingsctl": {"appearanceInit": True}}
        self.assertTrue(settingsctl.has_work(None, state))
        self.assertEqual(self._install(None, state=state), (True, []))
        self.assertEqual(state, {})

    def test_leaving_config_without_cli_forgets_the_record(self):
        state = {"settingsctl": {"appearanceInit": True}}
        self.assertEqual(self.diff(None, which=lambda _: None, state=state), [])
        self.assertTrue(settingsctl.install_settingsctl(None, which=lambda _: None, state=state))
        self.assertEqual(state, {})

    def test_bool_keys_are_typed(self):
        self.assertEqual(
            self.diff({"appearanceInit": "yes"}), ["  ! appearanceInit: must be true or false"]
        )
        ok, commands = self._install({"appearanceInit": 1})
        self.assertFalse(ok)
        self.assertEqual(commands, [])


class EveryRunInitTest(SettingsctlCase):
    def test_location_runs_every_deploy_while_off(self):
        raw = {"locationInit": True}
        state = {}
        for _ in range(2):
            self.assert_preview_matches(raw, state, [["location", "--init"]])
            ok, commands = self._install(raw, state=state)
            self.assertTrue(ok)
            self.assertEqual(commands, [["location", "--init"]])
        self.assertEqual(state, {})

    def test_unreadable_status_runs_until_a_read_confirms(self):
        raw = {"scalingInit": True}
        state = {}
        for _ in range(2):
            self.assert_preview_matches(raw, state, [["scaling", "--init"]])
            self.assertEqual(self._install(raw, state=state), (True, [["scaling", "--init"]]))
            self.assertEqual(state, {})

    def test_unreadable_status_trusts_the_record(self):
        raw = {"scalingInit": True}
        state = {"settingsctl": {"scalingInit": True}}
        self.assert_preview_matches(raw, state, [])
        self.assertEqual(self._install(raw, state=state), (True, []))
        self.assertEqual(state, {"settingsctl": {"scalingInit": True}})

    def test_null_status_is_unknown(self):
        self.fake.scaling_pending = "unknown"
        state = {}
        self.assert_preview_matches({"scalingInit": True}, state, [["scaling", "--init"]])
        self.assertEqual(self._install({"scalingInit": True}, state=state)[0], True)
        self.assertEqual(state, {})
        state = {"settingsctl": {"scalingInit": True}}
        self.assert_preview_matches({"scalingInit": True}, state, [])

    def test_forced_run_with_unknown_status_keeps_the_record(self):
        state = {"settingsctl": {"scalingInit": True}}
        self.fake.scaling_pending = "unknown"
        ok = settingsctl.install_settingsctl(
            {"scalingInit": True},
            which=lambda _: S,
            run=self.fake.run,
            root=False,
            state=state,
            update=True,
        )
        self.assertTrue(ok)
        self.assertEqual(state, {"settingsctl": {"scalingInit": True}})

    def test_failed_repair_drops_the_record(self):
        self.fake.scaling_pending = True
        self.fake.stuck.add("--init")
        state = {"settingsctl": {"scalingInit": True}}
        ok, _ = self._install({"scalingInit": True}, state=state)
        self.assertFalse(ok)
        self.assertEqual(state, {})

    def test_init_confirmed_by_status_is_recorded(self):
        self.fake.scaling_pending = True
        state = {}
        ok, commands = self._install({"scalingInit": True}, state=state)
        self.assertEqual((ok, commands), (True, [["scaling", "--init"]]))
        self.assertEqual(state, {"settingsctl": {"scalingInit": True}})

    def test_scaling_follows_a_definite_status(self):
        raw = {"scalingInit": True}
        state = {"settingsctl": {"scalingInit": True}}
        self.fake.scaling_pending = True
        self.assert_preview_matches(raw, state, [["scaling", "--init"]])
        self.assertEqual(self._install(raw, state=state), (True, [["scaling", "--init"]]))
        self.fake.scaling_pending = False
        fresh = {}
        self.assert_preview_matches(raw, fresh, [])
        self.assertEqual(self._install(raw, state=fresh), (True, []))
        self.assertEqual(fresh, {"settingsctl": {"scalingInit": True}})

    def test_update_reruns_a_recorded_scaling_init(self):
        raw = {"scalingInit": True}
        state = {"settingsctl": {"scalingInit": True}}
        rows = settingsctl.diff_settingsctl(
            raw, which=lambda _: S, run=self.fake.run, root=False, state=state, update=True
        )
        self.assertEqual(rows, ["  ~ settings scaling --init"])
        ok = settingsctl.install_settingsctl(
            raw, which=lambda _: S, run=self.fake.run, root=False, state=state, update=True
        )
        self.assertTrue(ok)
        self.assertIn(["scaling", "--init"], self.fake.calls)

    def test_failed_scaling_init_is_not_recorded(self):
        self.fake.stuck.add("--init")
        state = {}
        ok, _ = self._install({"scalingInit": True}, state=state)
        self.assertFalse(ok)
        self.assertEqual(state, {})

    def test_dropping_scaling_init_forgets_the_record(self):
        state = {"settingsctl": {"scalingInit": True}}
        self.assertTrue(settingsctl.has_work(None, state))
        self.assertEqual(self._install(None, state=state), (True, []))
        self.assertEqual(state, {})
        state = {"settingsctl": {"scalingInit": True}}
        self.assertEqual(self._install({"scalingInit": False}, state=state), (True, []))
        self.assertEqual(state, {})

    def test_location_on_is_a_no_op(self):
        self.fake.location = True
        self.assert_preview_matches({"locationInit": True}, {}, [])
        self.assertEqual(self._install({"locationInit": True}, state={}), (True, []))

    def test_false_does_nothing(self):
        self.assertEqual(self.diff({"scalingInit": False, "locationInit": False}), [])
        self.assertEqual(self._install({"scalingInit": False}, state={}), (True, []))

    def test_failure_fails_the_section(self):
        self.fake.stuck.add("--init")
        ok, commands = self._install({"scalingInit": True}, state={})
        self.assertFalse(ok)
        self.assertEqual(commands, [["scaling", "--init"]])

    def test_typed(self):
        self.assertEqual(
            self.diff({"locationInit": "yes"}), ["  ! locationInit: must be true or false"]
        )


HOST = {
    "hostName": "Example-Mac-01",
    "localHostName": "Example-Mac-01",
    "timeZone": "Europe/Helsinki",
    "sleep": {"computer": "never", "display": 10, "disk": "never"},
    "remoteLogin": True,
}


class FakeSettings:
    """`settings ... get --json` answers and the set commands it receives."""

    def __init__(self):
        self.names = {"hostName": "Example-Mac-01", "localHostName": "Example-Mac-01"}
        self.names["computerName"] = "Mac"
        self.zone, self.matches = "Etc/Linked", True
        self.sleep = {"AC Power": {"computer": "never", "display": 10, "disk": "never"}}
        self.sshd = {"remoteLogin": True, "enabled": True, "loaded": True}
        self.browser = {"defaultBrowser": "firefox", "browsers": ["safari", "firefox"]}
        self.calls = []
        self.fail = set()

    def run(self, cmd, env=None, cwd=None):
        assert cmd[1] == "--no-state", cmd
        args = cmd[2:]
        self.calls.append(args)
        if args[0] in self.fail:
            return 1, "", "boom"
        if args[-1] == "--json" and args[1] == "get":
            data = {
                "hostname": self.names,
                "timezone": {"timeZone": self.zone, "matches": self.matches},
                "sleep": {"sources": self.sleep},
                "remotelogin": self.sshd,
                "defaultbrowser": self.browser,
            }[args[0]]
            return 0, json.dumps(data), ""
        return 0, "", ""

    def sets(self):
        return [c for c in self.calls if c[1:2] == ["set"]]


class HostCase(unittest.TestCase):
    def setUp(self):
        for patch in (
            mock.patch.object(settingsctl.sys, "platform", "darwin"),
            mock.patch.object(privilege, "UNDER_SUDO", False),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake = FakeSettings()

    def _kw(self, root, which="/bin/settings"):
        return {
            "which": lambda _: which,
            "run": self.fake.run,
            "root": root,
            "executable": lambda p: p == "/uv/settings",
            "paths": {"uvBin": "/uv"},
        }

    def diff(self, raw, root=True, **kw):
        return settingsctl.diff_settingsctl(raw, **{**self._kw(root), **kw})

    def install(self, raw, root=True, **kw):
        return settingsctl.install_settingsctl(raw, **{**self._kw(root), **kw})


class HostKeysTest(HostCase):
    def test_clean_host_sets_nothing(self):
        raw = {**HOST, "defaultBrowser": "firefox"}
        self.assertEqual(self.diff(raw), [])
        self.assertTrue(self.install(raw))
        self.assertTrue(self.install(raw, root=False))
        self.assertEqual(self.fake.sets(), [])

    def test_root_drift(self):
        self.fake.names["hostName"] = "old"
        self.fake.matches, self.fake.zone = False, "Europe/Berlin"
        self.fake.sleep["AC Power"]["display"] = 5
        self.fake.sshd = {"remoteLogin": False, "enabled": True, "loaded": False}
        self.assertEqual(
            self.diff(HOST),
            [
                "  ~ settings hostname set --host-name Example-Mac-01 (now hostName 'old')",
                "  ~ settings timezone set Europe/Helsinki (now 'Europe/Berlin')",
                "  ~ settings sleep set --display 10 (now display 5)",
                "  ~ settings remotelogin set on (now enabled on, loaded off)",
            ],
        )
        self.assertTrue(self.install(HOST))
        self.assertEqual(
            self.fake.sets(),
            [
                ["hostname", "set", "--host-name", "Example-Mac-01"],
                ["timezone", "set", "Europe/Helsinki"],
                ["sleep", "set", "--display", "10"],
                ["remotelogin", "set", "on"],
            ],
        )

    def test_remote_login_off_needs_disabled_and_unloaded(self):
        self.fake.sshd = {"remoteLogin": False, "enabled": False, "loaded": True}
        self.assertTrue(self.install({"remoteLogin": False}))
        self.assertEqual(self.fake.sets(), [["remotelogin", "set", "off"]])

    def test_user_previews_root_keys_but_never_sets_them(self):
        self.fake.names["hostName"] = "old"
        self.assertEqual(self.diff(HOST, root=False), [])
        self.assertTrue(self.install(HOST, root=False))
        self.assertEqual(self.fake.sets(), [])

    def test_user_install_hints_sudo_only_for_root_keys_that_differ(self):
        def hints():
            with mock.patch.object(settingsctl, "log") as log:
                self.assertTrue(self.install(HOST, root=False))
            return [c.args[0] for c in log.call_args_list if settingsctl.ROOT_HINT in c.args[0]]

        self.assertEqual(hints(), [])
        self.fake.names["hostName"] = "old"
        self.assertEqual(
            hints(), [f"settingsctl: 1 system setting(s) differ; {settingsctl.ROOT_HINT}"]
        )

    def test_root_never_sets_user_keys(self):
        self.fake.browser["defaultBrowser"] = "safari"
        raw = {**HOST, "defaultBrowser": "firefox", "loginItems": ["A"]}
        self.assertEqual(self.diff(raw), [])
        self.assertTrue(self.install(raw))
        self.assertEqual(self.fake.calls[-1][:2], ["remotelogin", "get"])
        self.assertEqual(self.fake.sets(), [])

    def test_browser_drift_as_user(self):
        self.fake.browser["defaultBrowser"] = "safari"
        raw = {"defaultBrowser": "firefox"}
        self.assertEqual(
            self.diff(raw, root=False),
            ["  ~ settings defaultbrowser set firefox (now 'safari')"],
        )
        self.assertTrue(self.install(raw, root=False))
        self.assertEqual(self.fake.sets(), [["defaultbrowser", "set", "firefox"]])

    def test_unreadable_browser_trusts_what_tools_wrote(self):
        self.fake.browser = {"defaultBrowser": None, "browsers": ["safari", "chrome"]}
        raw = {"defaultBrowser": "chrome"}
        row = "  ~ settings defaultbrowser set chrome (now (not set))"
        state = {}
        self.assertEqual(self.diff(raw, root=False, state=state), [row])
        self.assertTrue(self.install(raw, root=False, state=state))
        self.assertEqual(self.fake.sets(), [["defaultbrowser", "set", "chrome"]])
        self.assertEqual(
            state["settingsctl"]["previous"]["defaultBrowser"], {"prior": None, "written": "chrome"}
        )
        self.assertEqual(self.diff(raw, root=False, state=state), [])
        self.assertTrue(self.install(raw, root=False, state=state))
        self.assertEqual(len(self.fake.sets()), 1)
        # --update sets it again; a declared value other than the record is set too.
        self.assertEqual(self.diff(raw, root=False, state=state, update=True), [row])
        self.assertTrue(self.install(raw, root=False, state=state, update=True))
        self.assertEqual(len(self.fake.sets()), 2)
        self.assertEqual(
            self.diff({"defaultBrowser": "safari"}, root=False, state=state),
            ["  ~ settings defaultbrowser set safari (now (not set))"],
        )

    def test_unnamed_read_after_a_named_one_is_drift(self):
        raw = {"defaultBrowser": "firefox"}
        state = {}
        self.fake.browser["defaultBrowser"] = "safari"
        self.assertTrue(self.install(raw, root=False, state=state))
        self.fake.browser["defaultBrowser"] = "firefox"
        self.assertTrue(self.install(raw, root=False, state=state))
        entry = state["settingsctl"]["previous"]["defaultBrowser"]
        self.assertEqual(entry, {"prior": "safari", "written": "firefox", "named": True})
        self.fake.browser["defaultBrowser"] = None  # switched by hand to an unnamed browser
        self.assertEqual(
            self.diff(raw, root=False, state=state),
            ["  ~ settings defaultbrowser set firefox (now (not set))"],
        )
        self.assertEqual(
            self.diff(None, root=False, state=state),
            ["  ~ forget defaultBrowser (changed by hand; left as is)"],
        )
        self.assertTrue(self.install(raw, root=False, state=state))
        self.assertNotIn("named", state["settingsctl"]["previous"]["defaultBrowser"])

    def test_failed_set_drops_a_matching_record(self):
        self.fake.browser = {"defaultBrowser": None, "browsers": ["safari", "chrome"]}
        prev = {"defaultBrowser": {"prior": "safari", "written": "chrome"}}
        state = {"settingsctl": {"previous": prev}}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["defaultbrowser", "set"]:
                return 1, "", "boom"
            return orig(cmd, env, cwd)

        self.fake.run = run
        self.assertFalse(
            self.install({"defaultBrowser": "chrome"}, root=False, state=state, update=True)
        )
        self.assertEqual(state["settingsctl"]["previous"], {"defaultBrowser": {"prior": "safari"}})
        self.fake.run = orig
        self.assertEqual(
            self.diff({"defaultBrowser": "chrome"}, root=False, state=state),
            ["  ~ settings defaultbrowser set chrome (now (not set))"],
        )

    def test_definite_browser_drift_beats_the_record(self):
        self.fake.browser["defaultBrowser"] = "safari"
        raw = {"defaultBrowser": "firefox"}
        state = {
            "settingsctl": {"previous": {"defaultBrowser": {"prior": None, "written": "firefox"}}}
        }
        self.assertEqual(
            self.diff(raw, root=False, state=state),
            ["  ~ settings defaultbrowser set firefox (now 'safari')"],
        )
        self.assertTrue(self.install(raw, root=False, state=state))
        self.assertEqual(self.fake.sets(), [["defaultbrowser", "set", "firefox"]])

    def test_uninstalled_browser_is_an_error(self):
        raw = {"defaultBrowser": "chrome"}
        self.assertEqual(len(self.diff(raw, root=False)), 1)
        self.assertFalse(self.install(raw, root=False))
        self.assertEqual(self.fake.sets(), [])

    def test_read_failure_fails_root_phase(self):
        self.fake.fail.add("timezone")
        self.assertTrue(self.diff({"timeZone": "Etc/Linked"})[0].startswith("  ? timeZone"))
        self.assertFalse(self.install({"timeZone": "Etc/Linked"}))

    def test_root_never_uses_its_own_path(self):
        kw = {"which": lambda _: "/root/bin/settings", "paths": None}
        rows = self.diff(HOST, **kw)
        self.assertEqual(len(rows), 1)
        self.assertIn("`settings` not found", rows[0])
        self.assertFalse(self.install(HOST, **kw))
        self.assertEqual(self.fake.calls, [])

    def test_root_finds_settings_in_uv_bin(self):
        self.assertTrue(self.install(HOST))
        self.assertTrue(all(c for c in self.fake.calls))

    def test_explicit_path(self):
        self.assertTrue(self.install({**HOST, "path": "/uv/settings"}, paths=None))
        self.assertFalse(self.install({**HOST, "path": "/missing/settings"}))
        self.assertEqual(settingsctl.parse({"path": "relative"})[0], {})

    def test_invalid_values_hold_the_section(self):
        for key, value in (
            ("sleep", {"computer": 0}),
            ("sleep", {"harddisk": "never"}),
            ("remoteLogin", "yes"),
            ("hostName", "-x"),
            ("timeZone", ""),
        ):
            with self.subTest(key=key, value=value):
                spec, errors = settingsctl.parse({**HOST, key: value})
                self.assertEqual(spec, {})
                self.assertEqual(len(errors), 1, errors)


PADDED = b"Europe/Helsinki" + b" " * 241 + b"rest"


class ZoneFileTest(HostCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "zone")
        self.raw = {"timeZoneFile": self.path}
        self.fake.zone, self.fake.matches = "Europe/Berlin", False

    def write(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def test_sets_and_records_the_zone_in_the_file(self):
        self.write(b"Europe/Helsinki\n")
        state = {}
        self.assertEqual(
            self.diff(self.raw),
            ["  ~ settings timezone set Europe/Helsinki (now 'Europe/Berlin')"],
        )
        self.assertTrue(self.install(self.raw, state=state))
        self.assertEqual(self.fake.sets(), [["timezone", "set", "Europe/Helsinki"]])
        self.assertEqual(
            state["settingsctl"]["previous"],
            {"timeZone": {"prior": "Europe/Berlin", "written": "Europe/Helsinki"}},
        )

    def test_unusable_file_fails_and_keeps_the_record(self):
        record = {"timeZone": {"prior": "Etc/UTC", "written": "Europe/Berlin"}}
        for data in (None, b"", b"not a zone\n", b"-x", b"../etc", b"\xff", b"A" * 300, PADDED):
            with self.subTest(data=data):
                if data is not None:
                    self.write(data)
                state = {"settingsctl": {"previous": {"timeZone": dict(record["timeZone"])}}}
                rows = self.diff(self.raw, state=state)
                self.assertEqual(len(rows), 1, rows)
                self.assertTrue(rows[0].startswith("  ? timeZone: timeZoneFile "), rows)
                self.assertNotIn("not a zone", rows[0])
                self.assertFalse(self.install(self.raw, state=state))
                self.assertEqual(self.fake.sets(), [])
                self.assertEqual(state["settingsctl"]["previous"], record)

    def test_unknown_zone_is_not_quoted(self):
        self.write(b"Hunter2")

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["timezone", "get"]:
                return 1, "", f"Error: unknown time zone '{cmd[4]}'"
            return self.fake.run(cmd, env, cwd)

        rows = self.diff(self.raw, run=run)
        self.assertEqual(
            rows,
            [
                "  ? timeZone: settings timezone get <zone>: "
                f"Error: unknown time zone '<zone>' (from timeZoneFile {self.path})"
            ],
        )
        with mock.patch.object(settingsctl, "log") as log:
            self.assertFalse(self.install(self.raw, run=run))
            self.install(self.raw, root=False, run=run)
        self.assertNotIn("Hunter2", str(log.call_args_list))
        self.assertEqual(self.fake.sets(), [])

    def test_unusable_file_leaves_other_keys_working(self):
        self.fake.names["hostName"] = "old"
        self.assertFalse(self.install({**self.raw, "hostName": "new"}))
        self.assertEqual(self.fake.sets(), [["hostname", "set", "--host-name", "new"]])

    def test_moving_from_a_literal_zone_keeps_the_record(self):
        self.write(b"Europe/Helsinki")
        self.fake.matches = True
        record = {"timeZone": {"prior": "Etc/UTC", "written": "Europe/Helsinki"}}
        state = {"settingsctl": {"previous": {"timeZone": dict(record["timeZone"])}}}
        self.assertTrue(self.install(self.raw, state=state))
        self.assertEqual(self.fake.sets(), [])
        self.assertEqual(state["settingsctl"]["previous"], record)

    def test_config_errors(self):
        self.assertEqual(settingsctl.parse(self.raw), (self.raw, []))
        for raw in ({"timeZoneFile": "zone"}, {**self.raw, "timeZone": "Etc/UTC"}):
            spec, errors = settingsctl.parse(raw)
            self.assertEqual((spec, len(errors)), ({}, 1))

    def test_user_run_only_reports(self):
        self.write(b"Europe/Helsinki")
        self.assertTrue(self.install(self.raw, root=False))
        self.assertEqual(self.fake.sets(), [])


class RestoreTest(HostCase):
    def prior(self, state):
        return state["settingsctl"]["previous"]

    def test_first_set_records_prior_and_removal_restores_it(self):
        self.fake.names["hostName"] = "old"
        self.fake.zone, self.fake.matches = "Europe/Berlin", False
        self.fake.sleep["AC Power"]["display"] = 5
        self.fake.sshd = {"enabled": False, "loaded": False}
        state = {}
        self.assertTrue(self.install(HOST, state=state))
        self.assertEqual(
            self.prior(state),
            {
                "hostName": {"prior": "old", "written": "Example-Mac-01"},
                "timeZone": {"prior": "Europe/Berlin", "written": "Europe/Helsinki"},
                "sleep.display": {"prior": {"AC Power": 5}, "written": 10},
                "remoteLogin": {"prior": False, "written": True},
            },
        )
        # A later set keeps the first prior.
        self.fake.names["hostName"] = "Example-Mac-01"
        self.assertTrue(self.install({**HOST, "hostName": "new"}, state=state))
        self.assertEqual(self.prior(state)["hostName"], {"prior": "old", "written": "new"})

        self.fake.names["hostName"] = "new"
        self.fake.sleep["AC Power"]["display"] = 10
        self.fake.sshd = {"enabled": True, "loaded": True}
        self.fake.calls = []
        live_zone = {"Europe/Helsinki": True, "Europe/Berlin": False}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            args = cmd[2:]
            if args[:2] == ["timezone", "get"] and len(args) == 4:
                self.fake.matches = live_zone[args[2]]
            return orig(cmd, env, cwd)

        rows = self.diff(None, state=state, run=run)
        self.assertEqual(
            rows,
            [
                "  - settings hostname set --host-name old (restore hostName)",
                "  - settings timezone set Europe/Berlin (restore timeZone)",
                "  - settings sleep set --display 5 (restore sleep.display)",
                "  ~ forget remoteLogin (cannot restore off: turning Remote Login off could"
                " cut off SSH; turn it off by hand with `sudo settings remotelogin set off`;"
                " left as is)",
            ],
        )
        self.fake.calls = []
        self.assertTrue(self.install(None, state=state, run=run))
        self.assertEqual(
            self.fake.sets(),
            [
                ["hostname", "set", "--host-name", "old"],
                ["timezone", "set", "Europe/Berlin"],
                ["sleep", "set", "--display", "5"],
            ],
        )
        self.assertEqual(state, {})

    def test_hand_changed_already_gone_and_unrestorable_are_forgotten(self):
        state = {
            "settingsctl": {
                "previous": {
                    "hostName": {"prior": "Example-Mac-01", "written": "x"},
                    "localHostName": {"prior": "a", "written": "b"},
                    "computerName": {"prior": None, "written": "Mac"},
                    "sleep.display": {"prior": {"AC Power": 5, "Battery": 2}, "written": 10},
                }
            }
        }
        rows = self.diff(None, state=state)
        self.assertEqual(
            rows,
            [
                "  ~ forget localHostName (changed by hand; left as is)",
                "  ~ forget computerName (cannot restore (not set): it was not set and settings"
                " cannot unset it; left as is)",
                "  ~ forget sleep.display (cannot restore AC Power 5, Battery 2: it differed per"
                " power source and settings sets all of them at once; left as is)",
            ],
        )
        self.assertTrue(self.install(None, state=state))
        self.assertEqual(self.fake.sets(), [])
        self.assertEqual(state, {})

    def test_remote_login_is_restored_on_but_never_off(self):
        self.fake.sshd = {"enabled": False, "loaded": False}
        state = {"settingsctl": {"previous": {"remoteLogin": {"prior": True, "written": False}}}}
        self.assertTrue(self.install(None, state=state))
        self.assertEqual(self.fake.sets(), [["remotelogin", "set", "on"]])
        self.assertEqual(state, {})

    def test_failed_restore_fails_once_and_is_forgotten(self):
        prior = {"sleep.display": {"prior": {"AC Power": 5}, "written": 10}}
        state = {"settingsctl": {"previous": prior}}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["sleep", "set"]:
                return 1, "", "boom"
            return orig(cmd, env, cwd)

        self.assertFalse(self.install(None, state=state, run=run))
        self.assertEqual(state, {})
        self.assertTrue(self.install(None, state=state, run=run))

    def test_zone_settings_no_longer_knows_is_forgotten(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "Gone/Zone", "written": "B"}}}}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            args = cmd[2:]
            if args[:2] == ["timezone", "get"] and len(args) == 4:
                if args[2] == "Gone/Zone":
                    return 1, "", "unknown time zone"
                self.fake.matches = args[2] == "B"
            return orig(cmd, env, cwd)

        rows = self.diff(None, state=state, run=run)
        self.assertEqual(
            rows,
            ["  ~ forget timeZone (settings no longer knows zone 'Gone/Zone'; left as is)"],
        )
        self.assertTrue(self.install(None, state=state, run=run))
        self.assertEqual(self.fake.sets(), [])
        self.assertEqual(state, {})

    def test_partial_host_name_restore(self):
        self.fake.names = {"hostName": "new", "localHostName": "new", "computerName": "Mac"}
        records = {
            "hostName": {"prior": "old", "written": "new"},
            "localHostName": {"prior": None, "written": "new"},
        }
        state = {"settingsctl": {"previous": records}}
        self.assertEqual(
            self.diff(None, state=state),
            [
                "  - settings hostname set --host-name old (restore hostName)",
                "  ~ forget localHostName (cannot restore (not set): it was not set and"
                " settings cannot unset it; left as is)",
            ],
        )
        self.assertTrue(self.install(None, state=state))
        self.assertEqual(self.fake.sets(), [["hostname", "set", "--host-name", "old"]])
        self.assertEqual(state, {})

    def test_user_phase_hints_sudo_for_root_records(self):
        root = {"settingsctl": {"previous": {"timeZone": {"prior": "A", "written": "B"}}}}
        state = {"system": root}
        self.assertTrue(settingsctl.has_work(None, state))
        with mock.patch.object(settingsctl, "log") as log:
            self.assertEqual(self.diff(None, root=False, state=state), [])
            self.assertTrue(self.install(None, root=False, state=state))
        hints = [c.args[0] for c in log.call_args_list if settingsctl.ROOT_HINT in c.args[0]]
        self.assertEqual(len(hints), 2, log.call_args_list)
        self.assertIn("timeZone", hints[0])
        self.assertEqual(state, {"system": root})
        self.assertEqual(self.fake.calls, [])

    def test_no_sudo_hint_under_sudo_or_while_declared(self):
        root = {"settingsctl": {"previous": {"timeZone": {"prior": "A", "written": "B"}}}}
        state = {"system": root}
        with mock.patch.object(settingsctl, "log") as log:
            self.install({"timeZone": "B"}, root=False, state=state)
            with mock.patch.object(privilege, "UNDER_SUDO", True):
                self.install(None, root=False, state=state)
        self.assertFalse(
            [c for c in log.call_args_list if "root's records" in c.args[0]],
            log.call_args_list,
        )

    def test_untracked_key_leaving_config_is_left_as_is(self):
        state = {}
        self.assertTrue(self.install(HOST, state=state))
        self.assertEqual(state, {})
        self.assertFalse(settingsctl.has_root_work(None, state))

    def test_default_browser_restore_as_user(self):
        self.fake.browser["defaultBrowser"] = "safari"
        state = {}
        self.assertTrue(self.install({"defaultBrowser": "firefox"}, root=False, state=state))
        self.assertEqual(
            self.prior(state), {"defaultBrowser": {"prior": "safari", "written": "firefox"}}
        )
        self.fake.browser["defaultBrowser"] = "firefox"
        self.assertTrue(settingsctl.has_work(None, state))
        self.assertEqual(
            self.diff(None, root=False, state=state),
            ["  - settings defaultbrowser set safari (restore defaultBrowser)"],
        )
        self.assertTrue(self.install(None, root=False, state=state))
        self.assertEqual(self.fake.sets()[-1], ["defaultbrowser", "set", "safari"])
        # Forgotten after one attempt: declining the macOS dialog is the user's choice.
        self.assertEqual(state, {})
        self.assertEqual(self.diff(None, root=False, state=state), [])

    def test_unnamed_browser_still_restores_the_prior_one(self):
        self.fake.browser = {"defaultBrowser": None, "browsers": ["safari", "chrome"]}
        prev = {"defaultBrowser": {"prior": "safari", "written": "chrome"}}
        state = {"settingsctl": {"previous": prev}}
        self.assertEqual(
            self.diff(None, root=False, state=state),
            ["  - settings defaultbrowser set safari (restore defaultBrowser)"],
        )
        self.assertTrue(self.install(None, root=False, state=state))
        self.assertEqual(self.fake.sets()[-1], ["defaultbrowser", "set", "safari"])
        self.assertEqual(state, {})

    def test_unknown_written_zone_is_forgotten(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "A", "written": "Gone/Zone"}}}}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["timezone", "get"] and cmd[4:5] == ["Gone/Zone"]:
                return 1, "", "unknown time zone"
            return orig(cmd, env, cwd)

        self.assertEqual(
            self.diff(None, state=state, run=run),
            ["  ~ forget timeZone (settings no longer knows zone 'Gone/Zone'; left as is)"],
        )
        self.assertTrue(self.install(None, state=state, run=run))
        self.assertEqual(state, {})

    def test_unreadable_zone_keeps_record(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "A", "written": "B"}}}}
        self.fake.fail.add("timezone")
        self.assertEqual(len(self.diff(None, state=state)), 1)
        self.assertFalse(self.install(None, state=state))
        self.assertIn("timeZone", self.prior(state))

    def test_sleep_without_power_sources_keeps_record(self):
        prior = {"sleep.display": {"prior": {"AC Power": 5}, "written": 10}}
        state = {"settingsctl": {"previous": prior}}
        self.fake.sleep = {}
        self.assertTrue(self.diff(None, state=state)[0].startswith("  ? sleep.display"))
        self.assertFalse(self.install(None, state=state))
        self.assertEqual(self.prior(state), prior)

    def test_failed_read_keeps_written(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "P", "written": "A"}}}}
        self.fake.fail.add("timezone")
        self.assertFalse(self.install({"timeZone": "B"}, state=state))
        self.assertEqual(self.prior(state)["timeZone"], {"prior": "P", "written": "A"})

    def test_partly_applied_set_records_what_changed(self):
        self.fake.names.update(hostName="a", localHostName="a")
        records = {
            "hostName": {"prior": "p", "written": "a"},
            "localHostName": {"prior": "p", "written": "a"},
        }
        state = {"settingsctl": {"previous": records}}
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["hostname", "set"]:
                self.fake.names["hostName"] = "h"
                return 1, "", "boom"
            return orig(cmd, env, cwd)

        raw = {"hostName": "h", "localHostName": "l"}
        self.assertFalse(self.install(raw, state=state, run=run))
        self.assertEqual(self.prior(state)["hostName"]["written"], "h")
        self.assertEqual(self.prior(state)["localHostName"]["written"], "a")

    def test_failed_set_keeps_last_written_value(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "P", "written": "A"}}}}
        self.fake.matches = False
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["timezone", "set"]:
                return 1, "", "boom"
            return orig(cmd, env, cwd)

        self.assertFalse(self.install({"timeZone": "B"}, state=state, run=run))
        self.assertEqual(self.prior(state)["timeZone"], {"prior": "P", "written": "A"})
        self.fake.matches = True
        self.assertTrue(self.install({"timeZone": "B"}, state=state))
        self.assertEqual(self.prior(state)["timeZone"], {"prior": "P", "written": "B"})

    def test_root_records_with_missing_cli_are_kept_when_section_is_gone(self):
        state = {"settingsctl": {"previous": {"timeZone": {"prior": "A", "written": "B"}}}}
        kw = {"executable": lambda _: False}
        rows = self.diff(None, state=state, **kw)
        self.assertTrue(rows[0].startswith("  ! `settings` not found"), rows)
        self.assertFalse(self.install(None, state=state, **kw))
        self.assertEqual(self.prior(state), {"timeZone": {"prior": "A", "written": "B"}})

    def test_failed_first_set_records_no_written(self):
        self.fake.zone, self.fake.matches = "P", False
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["timezone", "set"]:
                return 1, "", "boom"
            return orig(cmd, env, cwd)

        state = {}
        self.assertFalse(self.install({"timeZone": "B"}, state=state, run=run))
        self.assertEqual(self.prior(state), {"timeZone": {"prior": "P"}})

    def test_user_records_prior_before_applying(self):
        self.fake.browser["defaultBrowser"] = "safari"
        state = {}
        seen = []
        orig = self.fake.run

        def run(cmd, env=None, cwd=None):
            if cmd[2:4] == ["defaultbrowser", "set"]:
                seen.append(json.loads(json.dumps(state)))
            return orig(cmd, env, cwd)

        self.assertTrue(
            self.install({"defaultBrowser": "firefox"}, root=False, state=state, run=run)
        )
        self.assertEqual(
            seen, [{"settingsctl": {"previous": {"defaultBrowser": {"prior": "safari"}}}}]
        )


class WiringTest(unittest.TestCase):
    def _deploy(self, config):
        with (
            mock.patch.object(cli, "load_json", return_value={}),
            mock.patch.object(cli, "migrate_state_file"),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_settingsctl", return_value=True) as inst,
        ):
            self.assertTrue(cli._deploy(config, "/tmp"))
        return inst

    def test_known_key(self):
        self.assertIn("settingsctl", TOP_LEVEL_KEYS)

    def test_deploy_skips_absent_section(self):
        self._deploy({}).assert_not_called()

    def test_deploy_runs_declared_section(self):
        inst = self._deploy({"settingsctl": SPEC})
        inst.assert_called_once()
        self.assertEqual(inst.call_args.args, (SPEC, None))
        self.assertIn("state", inst.call_args.kwargs)

    def test_deploy_runs_removed_section_with_records(self):
        state = {"version": 2, "settingsctl": {"accessibility": ["A"]}}
        with (
            mock.patch.object(cli, "load_json", return_value=state),
            mock.patch.object(cli, "migrate_state_file"),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_settingsctl", return_value=True) as inst,
        ):
            self.assertTrue(cli._deploy({}, "/tmp"))
        inst.assert_called_once()
        self.assertIsNone(inst.call_args.args[0])

    def test_root_phase_runs_only_with_root_keys(self):
        with (
            mock.patch.object(cli, "load_json", return_value={}),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_settingsctl", return_value=True) as inst,
        ):
            self.assertTrue(cli._deploy({"settingsctl": SPEC}, "/tmp", root=True))
            inst.assert_not_called()
            raw = {**SPEC, "timeZone": "Etc/Linked"}
            paths = {"uvBin": "/x"}
            self.assertTrue(cli._deploy({"settingsctl": raw, "paths": paths}, "/tmp", root=True))
            inst.assert_called_once_with(raw, paths, state={})

    def test_root_phase_runs_for_recorded_priors(self):
        full = {"version": 3, "system": {"settingsctl": {"previous": {"timeZone": {"prior": "X"}}}}}
        with (
            mock.patch.object(cli, "load_json", return_value=full),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "_save_as_user"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_settingsctl", return_value=True) as inst,
        ):
            self.assertTrue(cli._deploy({}, "/tmp", root=True))
        inst.assert_called_once()
        self.assertIsNone(inst.call_args.args[0])
        self.assertEqual(inst.call_args.kwargs["state"], full["system"])

    def test_root_section(self):
        self.assertIn("settingsctl", privilege.ROOT_SECTIONS)


if __name__ == "__main__":
    unittest.main()


class OldCliTest(unittest.TestCase):
    def test_cli_without_no_state_gets_a_clear_error(self):
        def run(cmd, env=None):
            return 2, "", "Error: No such option: --no-state"

        rc, _, stderr = settingsctl.Runner("/old/settings", run).call("login", "list")
        self.assertEqual(rc, 2)
        self.assertIn("too old for --no-state", stderr)
