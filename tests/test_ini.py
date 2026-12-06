import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from click.testing import CliRunner

from tools import cli, privilege
from tools.config import TOP_LEVEL_KEYS, null_section_errors
from tools.user import ini
from tools.user.defaults import MISSING
from tools.user.ini import kconfig as kbackend
from tools.validate import section_errors

KREAD, KWRITE = "/usr/bin/kreadconfig6", "/usr/bin/kwriteconfig6"


class FakeKde:
    """kreadconfig6/kwriteconfig6 over real files holding JSON
    {[groups, key, locale]: value}, so copies read the same. Models KConfig's
    /etc/xdg cascade for relative names (a write equal to the system default is
    a no-op), the system kdeglobals merged into $XDG_CONFIG_HOME/kdeglobals, and
    `key[uk]` preferred over `key` unless LC_ALL=C."""

    def __init__(self):
        self.system = {}  # file name -> {(groups, key): value}
        self.immutable = set()  # (path, groups, key); groups also covers child groups
        self.silent = False  # an immutable write exits 0 without writing
        self.calls = []
        self.envs = []

    @staticmethod
    def _load(path):
        try:
            with open(path) as f:
                text = f.read()
        except FileNotFoundError:
            return {}
        out = {}
        for k, v in (json.loads(text) if text else {}).items():
            groups, key, locale = json.loads(k)
            out[(tuple(groups), key, locale)] = v
        return out

    @staticmethod
    def _save(path, data):
        with open(path, "w") as f:
            json.dump({json.dumps([list(g), k, loc]): v for (g, k, loc), v in data.items()}, f)

    def set(self, path, groups, key, value, locale=""):
        data = self._load(path)
        data[(tuple(groups), key, locale)] = value
        self._save(path, data)

    def get(self, path, groups, key):
        return self._load(path).get((tuple(groups), key, ""), MISSING)

    def _parse(self, cmd):
        opts = {"group": []}
        rest = cmd[1:]
        while rest:
            arg = rest.pop(0)
            if arg == "--":
                opts["value"] = rest.pop(0)
                break
            name, _, val = arg[2:].partition("=")
            if name == "group":
                opts["group"].append(val)
            else:
                opts[name] = val
        groups = tuple(g for g in opts["group"] if g != kbackend.ROOT_GROUP)
        name = opts["file"]
        path = name if os.path.isabs(name) else os.path.join(os.environ["XDG_CONFIG_HOME"], name)
        return opts, name, (path, groups, opts["key"])

    def _immutable(self, path, groups, key):
        return any(
            p == path and groups[: len(g)] == g and (k is None or k == key)
            for p, g, k in self.immutable
        )

    def _default(self, name, groups, key):
        if not os.path.isabs(name):
            return self.system.get(name, {}).get((groups, key), MISSING)
        if name == os.path.join(os.environ["XDG_CONFIG_HOME"], "kdeglobals"):
            return self.system.get("kdeglobals", {}).get((groups, key), MISSING)
        return MISSING

    def run(self, cmd, env=None):
        env = os.environ if env is None else env
        self.calls.append(cmd)
        self.envs.append(env)
        opts, name, (path, groups, key) = self._parse(cmd)
        data = self._load(path)
        if cmd[0] == KREAD:
            value = data.get((groups, key, ""), MISSING)
            if env.get("LC_ALL") != "C" and (groups, key, "uk") in data:
                value = data[(groups, key, "uk")]
            if value is MISSING:
                value = self._default(name, groups, key)
            return 0, (opts["default"] if value is MISSING else value) + "\n", ""
        if self._immutable(path, groups, key):
            return (0 if self.silent else 2), "", ""
        if "delete" in opts:
            data.pop((groups, key, ""), None)
        elif (groups, key, "") in data or opts["value"] != self._default(name, groups, key):
            # KConfig skips a new key equal to the default it merged in.
            data[(groups, key, "")] = opts["value"]
        self._save(path, data)
        return 0, "", ""

    def writes(self):
        return [c for c in self.calls if c[0] == KWRITE]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.kwinrc = os.path.join(self.dir, "kwinrc")


class ParseTest(Base):
    def test_nested_groups_root_keys_and_values(self):
        entries, errors = ini.parse(
            {
                "kwinrc": {
                    "Windows": {"FocusPolicy": "FocusFollowsMouse"},
                    "Plugins": {"blurEnabled": False, "speed": 2, "accel": -0.65},
                    "Top": "x",
                },
                "plasma-org.kde.plasma.desktop-appletsrc": {
                    "Containments": {1: {"General": {"wallpaperplugin": "org.kde.image"}}}
                },
            }
        )
        self.assertEqual(errors, [])
        applets = os.path.join(self.dir, "plasma-org.kde.plasma.desktop-appletsrc")
        self.assertEqual(
            entries,
            [
                ini.Entry(self.kwinrc, ("Windows",), "FocusPolicy", "FocusFollowsMouse"),
                ini.Entry(self.kwinrc, ("Plugins",), "blurEnabled", "false"),
                ini.Entry(self.kwinrc, ("Plugins",), "speed", "2"),
                ini.Entry(self.kwinrc, ("Plugins",), "accel", "-0.65"),
                ini.Entry(self.kwinrc, (), "Top", "x"),
                ini.Entry(applets, ("Containments", "1", "General"), "wallpaperplugin",
                              "org.kde.image"),
            ],
        )  # fmt: skip

    def test_symlink_and_target_are_one_file(self):
        target = os.path.join(self.dir, "real-kwinrc")
        open(target, "w").close()
        os.symlink(target, self.kwinrc)
        entries, errors = ini.parse({"kwinrc": {"G": {"k": 1}}})
        self.assertEqual(errors, [])
        self.assertEqual(entries[0].path, target)
        self.assertEqual(entries[0].shown, self.kwinrc)
        entries, errors = ini.parse({"kwinrc": {"G": {"k": 1}}, target: {"G": {"j": 1}}})
        self.assertEqual(entries, [])
        self.assertIn("declared more than once", errors[0])
        raw = {"ini": {"kwinrc": {"G": {"k": 1}}, target: {"G": {"j": 1}}}}
        self.assertIn("ini", section_errors(raw, "/tmp", "linux"))

    def test_tilde_and_absolute_paths(self):
        with mock.patch.dict(os.environ, {"HOME": self.dir}):
            entries, errors = ini.parse({"~/kwinrc": {"G": {"k": 1}}})
        self.assertEqual(errors, [])
        self.assertEqual(entries[0].path, self.kwinrc)

    def test_errors_hold_the_section(self):
        for raw in (
            [],
            {"kwinrc": None},
            {"kwinrc": {}},
            {"kwinrc": {"G": {}}},
            {"kwinrc": {"G": {"k": None}}},
            {"kwinrc": {"G": {"k": "a\rb"}}},
            {"kwinrc": {"_backend": "nope", "G": {"k": 1}}},
            {"kwinrc": {"_backend": ["kconfig"], "G": {"k": 1}}},
            {"kwinrc": {"_backend": {"a": 1}, "G": {"k": 1}}},
            {"kwinrc": {"_backend": "kconfig"}},
            {"kwinrc": {"G": {"k": [1]}}},
            {"kwinrc": {"G]": {"k": 1}}},
            {"kwinrc": {"<default>": {"k": 1}}},
            {"kwinrc": {"G": {"k[de]": 1}}},
            {"kwinrc": {"G": {"k=v": 1}}},
            {"kwinrc": {"G": {" k": 1}}},
            {"../kwinrc": {"G": {"k": 1}}},
            {"kwinrc": {"G": {"k": 1}}, self.kwinrc: {"G": {"j": 1}}},
            {"kwinrc": {"G": {"k": 1}, "H": {"k": None}}},
            {"kwinrc": {"#G": {"k": 1}}},
            {"kwinrc": {"$i": {"k": 1}}},
            {"kwinrc": {"G": {"#k": 1}}},
            {"kwinrc": {"G": {"$k": 1}}},
            {"kwinrc": {"G": {"k[$i]": 1}}},
            {"kwinrc": {"G\\x": {"k": 1}}},
            {"kwinrc": {"G": {"a\\b": 1}}},
            {"kwinrc": {"G=": {"k": 1}}},
            {"kwinrc": {"G\n": {"k": 1}}},
            {"kwinrc": {" G": {"k": 1}}},
            {"kwinrc": {"": {"k": 1}}},
            {"kwinrc": {"G": {"": 1}}},
            {"kwinrc": {1: {"k": 1}, "1": {"j": 1}}},
            {"kwinrc": {"G": {1: "a", "1": "b"}}},
            {"kwinrc": {"C": {2: {"k": 1}, "2": {"j": 1}}}},
        ):
            with self.subTest(raw=raw):
                entries, errors = ini.parse(raw)
                self.assertEqual(entries, [])
                self.assertTrue(errors)

    def test_group_and_key_may_share_a_name(self):
        entries, errors = ini.parse({"kwinrc": {"A": {"A": 1, "B": {"A": 2}}}})
        self.assertEqual(errors, [])
        self.assertEqual(len(entries), 2)

    def test_group_labels_round_trip(self):
        for groups in ((), ("A",), ("Containments", "1", "General")):
            self.assertEqual(ini.parse_label(ini.group_label(groups)), groups)


class KdeTest(Base):
    def setUp(self):
        super().setUp()
        self.kde = FakeKde()
        self.cli = kbackend.KConfigBackend(KREAD, KWRITE, run=self.kde.run)
        self.raw = {"kwinrc": {"Windows": {"FocusPolicy": "FocusFollowsMouse"}}}

    def deploy(self, raw, state):
        return ini.install_ini(raw, state, backends={"kconfig": self.cli})

    def diff(self, raw, state):
        return ini.diff_ini(raw, state, backends={"kconfig": self.cli})

    def value(self, groups=("Windows",), key="FocusPolicy"):
        return self.kde.get(self.kwinrc, groups, key)

    def touch(self):
        open(self.kwinrc, "w").close()

    def test_writes_once_and_is_idempotent(self):
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "ClickToFocus")
        state = {}
        self.assertEqual(
            self.diff(self.raw, state),
            ["  ~ write kwinrc-path [Windows] FocusPolicy: \"ClickToFocus\" -> "
             "\"FocusFollowsMouse\"".replace("kwinrc-path", self.kwinrc)],
        )  # fmt: skip
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(self.value(), "FocusFollowsMouse")
        self.assertEqual(
            state["ini"]["managed"][self.kwinrc]["[Windows]"]["FocusPolicy"],
            {"prior": "ClickToFocus", "written": "FocusFollowsMouse",
             "confirmed": "FocusFollowsMouse", "backend": "kconfig"},
        )  # fmt: skip
        self.assertEqual(self.diff(self.raw, state), [])
        writes = len(self.kde.writes())
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(len(self.kde.writes()), writes)

    def test_argv_uses_absolute_file_nested_groups_and_ends_options(self):
        raw = {"kwinrc": {"A": {"B": {"accel": -0.65}}, "top": ""}}
        self.assertTrue(self.deploy(raw, {}))
        self.assertIn(
            [KWRITE, f"--file={self.kwinrc}", "--group=A", "--group=B", "--key=accel",
             "--", "-0.65"],
            self.kde.calls,
        )  # fmt: skip
        self.assertIn(
            [KWRITE, f"--file={self.kwinrc}", "--group=<default>", "--key=top", "--", ""],
            self.kde.calls,
        )  # fmt: skip
        reads = [c[1] for c in self.kde.calls if c[0] == KREAD]
        self.assertTrue(reads)
        self.assertTrue(all(r.endswith("/probe.rc") and self.dir not in r for r in reads))
        self.assertTrue(all(e["LC_ALL"] == "C" and "LANGUAGE" not in e for e in self.kde.envs))
        self.assertEqual(self.value(("A", "B"), "accel"), "-0.65")
        self.assertEqual(self.value((), "top"), "")

    def test_empty_value_is_not_missing(self):
        self.kde.set(self.kwinrc, (), "top", "")
        self.assertEqual(self.diff({"kwinrc": {"top": ""}}, {}), [])

    def test_dropped_key_gets_prior_back(self):
        self.touch()
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "ClickToFocus")
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        self.assertTrue(ini.has_work(None, state))
        self.assertEqual(
            self.diff(None, state),
            [f'  - restore {self.kwinrc} [Windows] FocusPolicy -> "ClickToFocus"'],
        )
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.value(), "ClickToFocus")
        self.assertEqual(state, {})

    def test_dropped_key_that_was_absent_is_deleted(self):
        self.touch()
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(self.diff({}, state), [f"  - delete {self.kwinrc} [Windows] FocusPolicy"])
        self.assertTrue(self.deploy({}, state))
        self.assertIs(self.value(), MISSING)
        self.assertIn(
            [KWRITE, f"--file={self.kwinrc}", "--group=Windows", "--key=FocusPolicy",
             "--delete"],
            self.kde.calls,
        )  # fmt: skip
        self.assertEqual(state, {})

    def test_key_changed_by_hand_is_left_and_forgotten(self):
        self.touch()
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "Mine")
        self.assertEqual(
            self.diff(None, state),
            [f"  ~ forget {self.kwinrc} [Windows] FocusPolicy (changed by hand; left as is)"],
        )
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.value(), "Mine")
        self.assertEqual(state, {})

    def test_gone_file_is_forgotten_not_created(self):
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        os.remove(self.kwinrc)
        writes = len(self.kde.writes())
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(len(self.kde.writes()), writes)
        self.assertEqual(state, {})

    def test_value_change_keeps_first_prior(self):
        self.touch()
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "ClickToFocus")
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        self.assertTrue(self.deploy({"kwinrc": {"Windows": {"FocusPolicy": "Other"}}}, state))
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.value(), "ClickToFocus")

    def test_immutable_key_fails_and_is_not_owned(self):
        self.kde.immutable.add((self.kwinrc, ("Windows",), "FocusPolicy"))
        state = {}
        self.assertFalse(self.deploy(self.raw, state))
        self.assertEqual(state, {})

    def test_immutable_parent_group_fails_child_writes(self):
        # KConfigGroup: child groups are immutable if the parent is.
        raw = {"appletsrc": {"Containments": {"1": {"General": {"k": "v"}}}}}
        path = os.path.join(self.dir, "appletsrc")
        self.kde.immutable.add((path, ("Containments",), None))
        for silent in (False, True):
            with self.subTest(silent=silent):
                self.kde.silent = silent
                state = {}
                self.assertFalse(self.deploy(raw, state))
                self.assertEqual(self.kde._load(path), {})
                if not silent:
                    self.assertEqual(state, {})
                    continue
                # Exit 0 but nothing landed: kept, prior unset, so removal forgets it.
                slot = state["ini"]["managed"][path]["[Containments][1][General]"]["k"]
                self.assertIsNone(slot["prior"])
                self.assertTrue(self.deploy(None, state))
                self.assertEqual(state, {})

    def test_value_equal_to_system_default_lands_in_user_file(self):
        self.kde.system["kwinrc"] = {(("Windows",), "FocusPolicy"): "FocusFollowsMouse"}
        state = {}
        self.assertEqual(len(self.diff(self.raw, state)), 1)
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(self.value(), "FocusFollowsMouse")
        self.assertEqual(self.diff(self.raw, state), [])

    def test_system_kdeglobals_is_not_the_users_prior(self):
        path = os.path.join(self.dir, "kdeglobals")
        self.kde.system["kdeglobals"] = {(("General",), "ColorScheme"): "BreezeLight"}
        self.kde.set(path, ("General",), "other", "1")
        raw = {"kdeglobals": {"General": {"ColorScheme": "BreezeDark"}}}
        state = {}
        self.assertTrue(self.deploy(raw, state))
        self.assertIsNone(state["ini"]["managed"][path]["[General]"]["ColorScheme"]["prior"])
        self.assertTrue(self.deploy(None, state))
        self.assertIs(self.kde.get(path, ("General",), "ColorScheme"), MISSING)
        self.assertEqual(state, {})

    def test_kdeglobals_value_set_by_system_kdeglobals_needs_no_write(self):
        # desktop, 2026-12-06: kwriteconfig6 on an absolute kdeglobals leaves a missing key
        # out when the system kdeglobals already has that value.
        path = os.path.join(self.dir, "kdeglobals")
        self.kde.system["kdeglobals"] = {(("General",), "ColorScheme"): "BreezeDark"}
        self.kde.set(path, ("Other",), "x", "1")
        raw = {"kdeglobals": {"General": {"ColorScheme": "BreezeDark"}}}
        state = {}
        self.assertEqual(self.diff(raw, state), [])
        self.assertTrue(self.deploy(raw, state))
        self.assertEqual(self.kde.writes(), [])
        self.assertEqual(state, {})
        other = {"kdeglobals": {"General": {"ColorScheme": "BreezeLight"}}}
        self.assertTrue(self.deploy(other, state))
        self.assertEqual(self.kde.get(path, ("General",), "ColorScheme"), "BreezeLight")
        self.assertTrue(self.deploy(raw, state))
        self.assertEqual(self.kde.get(path, ("General",), "ColorScheme"), "BreezeDark")

    def test_kdeglobals_elsewhere_gets_no_system_merge(self):
        other = os.path.join(self.dir, "sub", "kdeglobals")
        self.assertIs(self.cli.inherited(other, ("General",), "ColorScheme"), MISSING)
        self.assertEqual(self.kde.calls, [])

    def test_moving_a_declaration_between_symlink_spellings_keeps_ownership(self):
        target = os.path.join(self.dir, "real-kwinrc")
        self.kde.set(target, ("Windows",), "FocusPolicy", "ClickToFocus")
        os.symlink(target, self.kwinrc)
        state = {}
        self.assertTrue(self.deploy({target: {"Windows": {"FocusPolicy": "A"}}}, state))
        self.assertEqual(self.diff(self.raw, state)[0][:10], "  ~ write ")
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(self.kde.get(target, ("Windows",), "FocusPolicy"), "FocusFollowsMouse")
        self.assertTrue(os.path.islink(self.kwinrc))
        self.assertEqual(list(state["ini"]["managed"]), [target])
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.kde.get(target, ("Windows",), "FocusPolicy"), "ClickToFocus")
        self.assertEqual(state, {})

    def test_localized_key_is_not_preferred(self):
        self.kde.set(self.kwinrc, ("Desktops",), "Name", "Main")
        self.kde.set(self.kwinrc, ("Desktops",), "Name", "Головний", locale="uk")
        raw = {"kwinrc": {"Desktops": {"Name": "Main"}}}
        self.assertEqual(self.diff(raw, {}), [])
        state = {}
        self.assertTrue(self.deploy({"kwinrc": {"Desktops": {"Name": "Work"}}}, state))
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.kde.get(self.kwinrc, ("Desktops",), "Name"), "Main")

    def test_failed_read_back_keeps_ownership(self):
        self.touch()
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "ClickToFocus")
        real = self.kde.run
        reads = []

        def run(cmd, env=None):
            if cmd[0] == KREAD:
                reads.append(cmd)
                if len(reads) > 1:
                    return 1, "", "bus gone"
            return real(cmd, env)

        self.cli.run = run
        state = {}
        self.assertFalse(self.deploy(self.raw, state))
        self.assertEqual(self.value(), "FocusFollowsMouse")
        slot = state["ini"]["managed"][self.kwinrc]["[Windows]"]["FocusPolicy"]
        self.assertEqual(slot["prior"], "ClickToFocus")
        self.assertEqual(slot["written"], "FocusFollowsMouse")
        self.cli.run = real
        self.assertTrue(self.deploy(self.raw, state))
        self.assertEqual(slot["confirmed"], "FocusFollowsMouse")
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.value(), "ClickToFocus")

    def test_delete_that_does_not_take_keeps_ownership(self):
        self.touch()
        state = {}
        self.assertTrue(self.deploy(self.raw, state))
        real = self.kde.run
        self.cli.run = lambda cmd, env=None: (0, "", "") if "--delete" in cmd else real(cmd, env)
        self.assertFalse(self.deploy(None, state))
        self.assertEqual(self.value(), "FocusFollowsMouse")
        self.assertTrue(ini.has_work(None, state))
        self.cli.run = real
        self.assertTrue(self.deploy(None, state))
        self.assertIs(self.value(), MISSING)
        self.assertEqual(state, {})

    def test_value_that_does_not_stick_fails(self):
        real = self.kde.run

        def run(cmd, env=None):
            if cmd[0] == KWRITE:
                self.kde.calls.append(cmd)
                return 0, "", ""
            return real(cmd, env)

        self.cli.run = run
        self.touch()
        self.kde.set(self.kwinrc, ("Windows",), "FocusPolicy", "ClickToFocus")
        state = {}
        self.assertFalse(self.deploy(self.raw, state))
        slot = state["ini"]["managed"][self.kwinrc]["[Windows]"]["FocusPolicy"]
        self.assertEqual(slot["prior"], "ClickToFocus")
        self.cli.run = real
        self.assertTrue(self.deploy(None, state))
        self.assertEqual(self.value(), "ClickToFocus")

    def test_read_error_fails_without_writing(self):
        self.touch()
        self.cli.run = lambda cmd, env=None: (1, "", "boom")
        self.assertEqual(self.diff(self.raw, {}), [f"  ? read {self.kwinrc} [Windows] "
                                                   "FocusPolicy: boom"])  # fmt: skip
        self.assertFalse(self.deploy(self.raw, {}))

    def test_parse_errors_show_in_diff_and_fail_deploy(self):
        self.assertTrue(self.diff({"kwinrc": {"G": {"k": None}}}, {})[0].startswith("  ! "))
        self.assertFalse(self.deploy({"kwinrc": {"G": {"k": None}}}, {}))
        self.assertEqual(self.kde.calls, [])

    def test_missing_kde_tools_mean_no_backend(self):
        with mock.patch.object(kbackend.shutil, "which", side_effect=lambda n: f"/bin/{n}"):
            self.assertEqual(ini.available_backends()["kconfig"].kwrite, "/bin/kwriteconfig6")
        with mock.patch.object(kbackend.shutil, "which", return_value=None):
            self.assertEqual(ini.available_backends(), {})
            self.assertEqual(
                ini.diff_ini(self.raw, {}),
                [f"  ? {self.kwinrc}: no backend for this file ({kbackend.MISSING_TOOLS})"],
            )
            self.assertFalse(ini.install_ini(self.raw, {}))

    def test_explicit_backend_is_used_and_recorded(self):
        raw = {"kwinrc": {"_backend": "kconfig", "Windows": {"FocusPolicy": "X"}}}
        state = {}
        self.assertTrue(self.deploy(raw, state))
        slot = state["ini"]["managed"][self.kwinrc]["[Windows]"]["FocusPolicy"]
        self.assertEqual(slot["backend"], "kconfig")
        self.assertEqual(self.value(), "X")
        self.assertTrue(self.deploy(None, state))
        self.assertIs(self.value(), MISSING)

    def test_explicit_backend_not_available_fails(self):
        raw = {"kwinrc": {"_backend": "kconfig", "Windows": {"FocusPolicy": "X"}}}
        self.assertEqual(
            ini.diff_ini(raw, {}, backends={}),
            [f"  ? {self.kwinrc}: backend kconfig not available: {kbackend.MISSING_TOOLS}"],
        )
        self.assertFalse(ini.install_ini(raw, {}, backends={}))
        state = {"ini": {"managed": {self.kwinrc: {"[G]": {"k": {"backend": "kconfig"}}}}}}
        self.assertFalse(ini.install_ini(None, state, backends={}))
        self.assertTrue(ini.has_work(None, state))


class WiringTest(unittest.TestCase):
    def test_known_user_section(self):
        self.assertIn("ini", TOP_LEVEL_KEYS)
        self.assertNotIn("ini", privilege.ROOT_SECTIONS)

    def test_null_section_is_held(self):
        self.assertIn("ini", null_section_errors({"ini": None}))

    def test_validate_checks_structure(self):
        errors = section_errors({"ini": {"kwinrc": {"G": {"k": None}}}}, "/tmp", "linux")
        self.assertIn("ini", errors)
        self.assertEqual(section_errors({"ini": {"kwinrc": {"G": {"k": 1}}}}, "/tmp", "linux"), {})

    def _deploy(self, config, state):
        with (
            mock.patch.object(cli, "load_json", return_value=state),
            mock.patch.object(cli, "migrate_state_file"),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_ini", return_value=True) as inst,
        ):
            self.assertTrue(cli._deploy(config, "/tmp"))
        return inst

    def test_deploy_runs_declared_section(self):
        raw = {"kwinrc": {"G": {"k": 1}}}
        inst = self._deploy({"ini": raw}, {})
        inst.assert_called_once()
        self.assertEqual(inst.call_args.args[0], raw)

    def test_deploy_runs_on_state_alone(self):
        state = {"ini": {"managed": {"/x/kwinrc": {"[G]": {"k": {"prior": None}}}}}}
        inst = self._deploy({}, state)
        inst.assert_called_once()
        self.assertIsNone(inst.call_args.args[0])
        self._deploy({}, {}).assert_not_called()

    def test_scope_option_accepts_ini(self):
        result = CliRunner().invoke(cli.main, ["diff", "--scope", "nope"])
        self.assertIn("ini", result.output)


if __name__ == "__main__":
    unittest.main()
