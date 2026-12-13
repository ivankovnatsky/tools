import json
import os
import tempfile
import unittest
from unittest import mock

from tools.user import brew

_real_brew_prefixes = brew._brew_prefixes
_prefix_patch = []


def setUpModule():
    # Keep the host's Homebrew prefix (and any nix-homebrew marker) out of the tests.
    tmp = tempfile.TemporaryDirectory()
    patcher = mock.patch.object(brew, "_brew_prefixes", return_value=[tmp.name])
    patcher.start()
    _prefix_patch.extend([patcher, tmp])


def tearDownModule():
    patcher, tmp = _prefix_patch
    patcher.stop()
    tmp.cleanup()
    _prefix_patch.clear()


def _streaming(fake_run):
    """run_streaming stand-in backed by a run_command fake."""

    def run(cmd, env=None, cwd=None):
        rc, _, stderr = fake_run(cmd, env, cwd)
        return rc, stderr

    return run


class BrewBootstrapTest(unittest.TestCase):
    """The installer must be fetched first, then handed to bash as the -c
    script body. Passing the literal `$(curl ...)` makes bash substitute and
    word-split the script, then execute its first token ("#!/bin/bash") as a
    command name — rc 127, every time."""

    def _bootstrap(self, fake_run):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "system_bin", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(brew, "run_command", fake_run),
            mock.patch.object(brew, "run_streaming", _streaming(fake_run)),
            mock.patch.object(brew, "_brew_bin", return_value="/opt/homebrew/bin/brew"),
            mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}),
        ):
            result = brew._bootstrap_brew()
            self.path = os.environ["PATH"]
            return result

    def _ok_run(self, cmd, env=None, cwd=None):
        return (0, "#!/bin/bash\n", "") if cmd[0] == "/usr/bin/curl" else (0, "", "")

    def test_success_puts_brew_on_path_for_the_rest_of_the_run(self):
        # A fresh Mac's PATH has no Homebrew dirs; later sections (sops, go,
        # cargo) must find brew-installed binaries in this same run.
        self.assertEqual(self._bootstrap(self._ok_run), "/opt/homebrew/bin/brew")
        self.assertEqual(self.path, "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/bin:/bin")

    def test_failure_leaves_path_alone(self):
        self._bootstrap(lambda cmd, env=None, cwd=None: (1, "", "boom"))
        self.assertEqual(self.path, "/usr/bin:/bin")

    def test_brew_found_off_path(self):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "system_bin", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(brew, "run_command", self._ok_run),
            mock.patch.object(brew, "run_streaming", _streaming(self._ok_run)),
            mock.patch.object(brew, "_brew_bin", return_value=None),
            mock.patch.object(brew.os, "access", lambda p, m: p == "/opt/homebrew/bin/brew"),
            mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}),
        ):
            self.assertEqual(brew._bootstrap_brew(), "/opt/homebrew/bin/brew")
            self.assertEqual(
                os.environ["PATH"], "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/bin:/bin"
            )

    def test_add_brew_to_path_keeps_existing_order(self):
        env = {"PATH": "/a:/opt/homebrew/bin:/b"}
        brew.add_brew_to_path("/opt/homebrew/bin/brew", env)
        self.assertEqual(env["PATH"], "/opt/homebrew/sbin:/a:/opt/homebrew/bin:/b")

    def test_fetches_script_then_runs_body(self):
        script = "#!/bin/bash\necho install\n"
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[0] == "/usr/bin/curl":
                return 0, script, ""
            return 0, "", ""

        result = self._bootstrap(fake_run)

        self.assertEqual(result, "/opt/homebrew/bin/brew")
        self.assertEqual(calls[0][:2], ["/usr/bin/curl", "-fsSL"])
        self.assertEqual(calls[1][:2], ["/usr/bin/bash", "-c"])
        # bash receives the script body, never an unexpanded substitution.
        self.assertEqual(calls[1][2], script)
        self.assertNotIn("$(", calls[1][2])

    def test_failed_download_never_runs_bash(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 1, "", "curl: (6) no host"

        result = self._bootstrap(fake_run)

        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/usr/bin/curl")

    def test_empty_download_never_runs_bash(self):
        # rc 0 with an empty body must not hand bash an empty script and
        # report success.
        def fake_run(cmd, env=None, cwd=None):
            return 0, "", ""

        result = self._bootstrap(fake_run)

        self.assertIsNone(result)

    def test_installer_runs_streamed_and_failure_names_its_error(self):
        # Captured output showed nothing during the clone; the reason must still be logged.
        progress = "".join(f"Receiving objects: {n}%\r" for n in range(100))
        error = "Insufficient permissions to install Homebrew to /opt/homebrew"

        def fake_run(cmd, env=None, cwd=None):
            if cmd[0] == "/usr/bin/curl":
                return 0, "#!/bin/bash\n", ""
            raise AssertionError("installer must not run captured")

        def fake_stream(cmd, env=None, cwd=None):
            self.assertEqual(cmd[:2], ["/usr/bin/bash", "-c"])
            self.assertEqual(env["NONINTERACTIVE"], "1")
            return 1, f"{progress}\n==> Checking for `sudo` access\n{error}\n"

        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "system_bin", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(brew, "run_command", fake_run),
            mock.patch.object(brew, "run_streaming", fake_stream),
            mock.patch.object(brew, "log") as log,
        ):
            self.assertIsNone(brew._bootstrap_brew())

        message = log.call_args.args[0]
        self.assertIn("exit 1", message)
        self.assertTrue(message.endswith(error), message)
        self.assertNotIn("Receiving objects: 0%", message)


class BrewReconcileTest(unittest.TestCase):
    def _reconcile(self, config, state, fake_run):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            return brew.install_brew_packages(config, state)

    def test_successful_install_records_ownership(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 0, "", ""

        state = {}
        result = self._reconcile({"brews": ["b", "a"]}, state, fake_run)

        self.assertTrue(result)
        self.assertIn(["/brew", "install", "a", "b"], calls)
        self.assertEqual(state["brew"]["brews"], ["a", "b"])

    def test_partial_batch_install_records_what_landed(self):
        # brew installs targets in order; an earlier one can land before a
        # later failure. Those must not stay unowned forever.
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "install":
                return 1, "", "boom"
            if cmd[1] == "list":
                return 0, "a\n", ""
            return 0, "", ""

        state = {}
        result = self._reconcile({"brews": ["a", "b"]}, state, fake_run)

        self.assertFalse(result)
        self.assertEqual(state["brew"]["brews"], ["a"])

    def test_failed_uninstall_with_unqueryable_brew_keeps_ownership(self):
        # "Cannot query" must not read as "nothing installed": the package is
        # still on disk, so dropping ownership would orphan it forever.
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] in ("uninstall", "list"):
                return 1, "", "boom"
            return 0, "", ""

        state = {"version": 2, "brew": {"brews": ["x"], "casks": [], "taps": [], "masApps": {}}}
        result = self._reconcile({"brews": []}, state, fake_run)

        self.assertFalse(result)
        self.assertEqual(state["brew"]["brews"], ["x"])

    def test_successful_uninstall_releases_ownership(self):
        def fake_run(cmd, env=None, cwd=None):
            return 0, "", ""

        state = {"version": 2, "brew": {"brews": ["x"], "casks": [], "taps": [], "masApps": {}}}
        result = self._reconcile({"brews": []}, state, fake_run)

        self.assertTrue(result)
        self.assertEqual(state["brew"]["brews"], [])

    def test_partial_batch_matches_tap_qualified_names(self):
        # Formulae are listed with --full-name (tap ones qualified), casks short.
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] in ("install", "uninstall"):
                return 1, "", "boom"
            if cmd[1] == "list":
                return 0, ("u/t/tool\n" if "--full-name" in cmd else "app\n"), ""
            return 0, "", ""

        state = {}
        config = {"brews": ["u/t/tool", "u/t/other"], "casks": ["u/t/app"]}
        self.assertFalse(self._reconcile(config, state, fake_run))
        self.assertEqual(state["brew"]["brews"], ["u/t/tool"])
        self.assertEqual(state["brew"]["casks"], ["u/t/app"])

        self.assertFalse(self._reconcile({}, state, fake_run))
        self.assertEqual(state["brew"]["brews"], ["u/t/tool"])
        self.assertEqual(state["brew"]["casks"], ["u/t/app"])

    def test_partial_batch_does_not_take_core_for_a_tap_formula(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "install":
                return 1, "", "boom"
            if cmd[1] == "list":
                return 0, "tool\n", ""
            return 0, "", ""

        state = {}
        self.assertFalse(self._reconcile({"brews": ["u/t/tool"]}, state, fake_run))
        self.assertEqual(state["brew"]["brews"], [])

    def test_failed_mas_uninstall_on_id_swap_keeps_old_record(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return (1, "", "boom") if cmd[1] == "uninstall" else (0, "", "")

        state = {"version": 2, "brew": {"brews": [], "casks": [], "taps": [], "masApps": {"A": 1}}}
        with mock.patch.object(brew, "_mas_bin_from_env", return_value="/mas"):
            self.assertFalse(self._reconcile({"masApps": {"A": 2}}, state, fake_run))
        self.assertNotIn(["/mas", "install", "2"], calls)
        self.assertEqual(state["brew"]["masApps"], {"A": 1})

    def test_mas_rename_under_same_id_updates_state(self):
        # Same app id under a new name produces no install/remove work, but
        # state must adopt the new name instead of keeping the stale key.
        state = {
            "version": 2,
            "brew": {"brews": [], "casks": [], "taps": [], "masApps": {"Old": 1}},
        }

        def fake_run(cmd, env=None, cwd=None):
            raise AssertionError("no brew command should run")

        result = self._reconcile({"masApps": {"New": 1}}, state, fake_run)

        self.assertTrue(result)
        self.assertEqual(state["brew"]["masApps"], {"New": 1})

    def test_non_darwin_is_a_noop(self):
        with mock.patch.object(brew.sys, "platform", "linux"):
            self.assertTrue(brew.install_brew_packages({"brews": ["a"]}, {}))


class BrewParseTest(unittest.TestCase):
    def test_unknown_keys_are_errors(self):
        _, errors = brew.parse_brew({"brews": [], "whalebrews": ["x"]})
        self.assertTrue(any("whalebrews" in e for e in errors))
        _, errors = brew.parse_brew({"onActivation": {"upgrade": True}})
        self.assertTrue(any("onActivation" in e and "upgrade" in e for e in errors))
        _, errors = brew.parse_brew({"caskArgs": {"appdir": "~/Apps"}})
        self.assertTrue(any("caskArgs" in e for e in errors))

    def test_bad_values_are_errors(self):
        for raw in (
            {"onActivation": {"cleanup": "none"}},
            {"onActivation": {"autoUpdate": "no"}},
            {"brews": "jq"},
            {"masApps": {"App": "abc"}},
            {"trust": {"taps": "a/b"}},
        ):
            _, errors = brew.parse_brew(raw)
            self.assertTrue(errors, raw)

    def test_valid_spec(self):
        spec, errors = brew.parse_brew(
            {
                "taps": ["user/homebrew-tap"],
                "onActivation": {"autoUpdate": False, "cleanup": "zap"},
                "trust": {"taps": ["user/homebrew-tap"]},
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(spec.taps, {"user/tap"})
        self.assertEqual(spec.trusted_taps, {"user/tap"})
        self.assertEqual(spec.cleanup, "zap")
        self.assertIs(spec.auto_update, False)


class FakeBrew:
    """Stateful brew stand-in for cleanup tests.

    `uninstall` refuses while an installed formula or cask still depends on the
    target, reports "No such keg" for missing ones, and, like Homebrew, runs its
    own autoremove afterwards unless HOMEBREW_NO_AUTOREMOVE is set.
    """

    def __init__(self, formulae=None, casks=None, taps=(), available=None, link_info=False):
        # formulae: name -> {"deps": [...], "on_request": bool, "tap": str, "aliases": [...]}
        self.formulae = {
            n: {"deps": [], "on_request": True, "aliases": [], **v}
            for n, v in (formulae or {}).items()
        }
        # casks: token -> {"tap": str, "formula": [...], "cask": [...]}
        self.casks = {n: {"formula": [], "cask": [], **v} for n, v in (casks or {}).items()}
        self.taps = list(taps)
        # available: not-installed packages brew can resolve -> same shape as above
        self.available = available or {}
        self.calls = []
        self.envs = []
        self.fail = set()
        # Answer single-formula `brew info` with link status (a formula's "linked": bool).
        self.link_info = link_info

    def _short(self, name):
        return name.rsplit("/", 1)[-1]

    def _formula_json(self, name, f):
        return {
            "name": self._short(name),
            "full_name": name,
            "tap": f.get("tap", "homebrew/core"),
            "aliases": f["aliases"],
            "oldnames": [],
            "installed": [
                {
                    "installed_on_request": f["on_request"],
                    "runtime_dependencies": [{"full_name": d} for d in f["deps"]],
                }
            ],
        }

    def _cask_json(self, token, c):
        tap = c.get("tap", "homebrew/cask")
        return {
            "token": self._short(token),
            "full_token": token,
            "tap": tap,
            "old_tokens": [],
            "depends_on": {"formula": c["formula"], "cask": c["cask"]},
        }

    def _users(self, name):
        short = self._short(name)
        hits = [n for n, f in self.formulae.items() if short in map(self._short, f["deps"])]
        for n, c in self.casks.items():
            if short in map(self._short, c["formula"] + c["cask"]):
                hits.append(n)
        return hits

    def _find(self, table, name):
        for n, v in table.items():
            if self._short(name) in {self._short(n), *v.get("aliases", [])}:
                return n
        return None

    def _autoremove(self):
        while True:
            orphans = [
                n for n, f in self.formulae.items() if not f["on_request"] and not self._users(n)
            ]
            if not orphans:
                return
            for n in orphans:
                del self.formulae[n]

    def _deps_closure(self, names):
        out, queue = set(), list(names)
        while queue:
            info = self.available.get(queue.pop(), {})
            for dep in info.get("deps", []) + info.get("formula", []):
                if dep not in out:
                    out.add(dep)
                    queue.append(dep)
        return out

    def __call__(self, cmd, env=None, cwd=None):
        self.calls.append(cmd)
        self.envs.append(env or {})
        args = cmd[1:]
        if args[0] in self.fail or tuple(args) in self.fail:
            return 1, "", "boom"
        if args == ["leaves"]:
            used = {self._short(d) for f in self.formulae.values() for d in f["deps"]}
            used |= {self._short(d) for c in self.casks.values() for d in c["formula"]}
            return 0, "\n".join(n for n in self.formulae if self._short(n) not in used), ""
        if args == ["tap"]:
            return 0, "\n".join(self.taps), ""
        if args == ["info", "--json=v2", "--installed"]:
            data = {
                "formulae": [self._formula_json(n, f) for n, f in self.formulae.items()],
                "casks": [self._cask_json(n, c) for n, c in self.casks.items()],
            }
            return 0, json.dumps(data), ""
        if args[:3] == ["info", "--json=v2", "--cask"]:
            casks = [
                {
                    "token": n,
                    "depends_on": {
                        "formula": self.available.get(n, {}).get("formula", []),
                        "cask": self.available.get(n, {}).get("cask", []),
                    },
                }
                for n in args[3:]
            ]
            return 0, json.dumps({"casks": casks}), ""
        if self.link_info and args[:3] == ["info", "--json=v2", "--formula"]:
            name = args[3]
            found = self._find(self.formulae, name)
            if found:
                f = self.formulae[found]
                info = {
                    **self._formula_json(found, f),
                    "linked_keg": "1.0" if f.get("linked", True) else None,
                    "keg_only": bool(f.get("keg_only")),
                }
            elif self._find(self.available, name):
                info = {"name": name, "installed": [], "linked_keg": None}
            else:
                return 1, "", f'Error: No available formula with the name "{name}".'
            return 0, json.dumps({"formulae": [info]}), ""
        if args[0] == "link":
            f = self.formulae[self._find(self.formulae, args[-1])]
            # Like brew: a file another linked keg owns blocks the link without --overwrite.
            owner = [
                n
                for n, o in self.formulae.items()
                if o is not f
                and f.get("owns")
                and o.get("owns") == f["owns"]
                and o.get("linked", True)
            ]
            if owner and "--overwrite" not in args:
                return 1, "", f"Error: Could not symlink {f['owns']}: {owner[0]} owns it"
            # Like brew: keg-only without --force (or macOS-provided) is skipped, exit 0.
            f["linked"] = not f.get("keg_only") or ("--force" in args and not f.get("by_macos"))
            return 0, "", ""
        if args[0] == "deps":
            names = [a for a in args[1:] if not a.startswith("--")]
            if "--cask" in args:
                # Like brew: cask->cask requirements are not listed.
                deps = {d for n in names for d in self.available.get(n, {}).get("formula", [])}
                deps |= self._deps_closure(deps)
            else:
                deps = self._deps_closure(names)
            return 0, "\n".join(sorted(deps)), ""
        if args[0] == "tap":
            self.taps.append(args[1])
            return 0, "", ""
        if args[0] == "install":
            names = [a for a in args[1:] if not a.startswith("--")]
            for n in names:
                info = self.available.get(n, {})
                if "--cask" in args:
                    self.casks[n] = {
                        "formula": info.get("formula", []),
                        "cask": info.get("cask", []),
                    }
                else:
                    for dep in self._deps_closure([n]):
                        self.formulae.setdefault(
                            dep, {"deps": [], "on_request": False, "aliases": []}
                        )
                    self.formulae[n] = {
                        "deps": info.get("deps", []),
                        "on_request": True,
                        "aliases": [],
                    }
            return 0, "", ""
        if args[0] == "uninstall":
            is_cask = "--cask" in args
            table = self.casks if is_cask else self.formulae
            for name in [a for a in args[1:] if not a.startswith("--")]:
                found = self._find(table, name)
                if not found:
                    return 1, "", f"No such keg: {name}"
                users = [u for u in self._users(found) if u != found]
                if users:
                    return 1, "", f"Refusing to uninstall {name}: required by {users}"
                del table[found]
            if not (env or {}).get("HOMEBREW_NO_AUTOREMOVE"):
                self._autoremove()
            return 0, "", ""
        if args[0] == "list":
            table = self.casks if "--cask" in args else self.formulae
            return 0, "\n".join(table), ""
        return 0, "", ""


def _state(**kw):
    base = {"brews": [], "casks": [], "taps": [], "masApps": {}}
    return {"version": 2, "brew": {**base, **kw}}


class BrewOptionsTest(unittest.TestCase):
    def _run(self, config, state, fake=None):
        fake = fake or FakeBrew()
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            result = brew.install_brew_packages(config, state)
        return result, fake

    def _removed(self, fake):
        return [c[1:] for c in fake.calls if c[:2] == ["/brew", "uninstall"]]

    def test_invalid_config_runs_nothing(self):
        state = _state(brews=["x"])
        result, fake = self._run({"brews": [], "bogus": 1}, state)
        self.assertFalse(result)
        self.assertEqual(fake.calls, [])
        self.assertEqual(state["brew"]["brews"], ["x"])

    def test_auto_update_false_disables_brew_auto_update(self):
        _, fake = self._run({"brews": ["a"], "onActivation": {"autoUpdate": False}}, {})
        self.assertEqual(fake.calls, [["/brew", "install", "a"]])
        self.assertEqual(fake.envs[0]["HOMEBREW_NO_AUTO_UPDATE"], "1")

    def test_auto_update_true_clears_inherited_opt_out(self):
        with mock.patch.dict(brew.os.environ, {"HOMEBREW_NO_AUTO_UPDATE": "1"}):
            _, fake = self._run({"brews": ["a"], "onActivation": {"autoUpdate": True}}, {})
        self.assertNotIn("HOMEBREW_NO_AUTO_UPDATE", fake.envs[0])

    def test_installs_never_upgrade_without_update(self):
        _, fake = self._run({"brews": ["a"]}, {})
        self.assertEqual(fake.envs[0]["HOMEBREW_NO_INSTALL_UPGRADE"], "1")

    def test_installs_keep_homebrew_dependents_check(self):
        with mock.patch.dict(brew.os.environ, {}, clear=False):
            brew.os.environ.pop("HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK", None)
            _, fake = self._run({"brews": ["a"]}, {})
        self.assertNotIn("HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK", fake.envs[0])

    def test_tracked_packages_are_upgraded_only_with_update(self):
        config = {"brews": ["a", "new"], "casks": ["c"]}
        _, fake = self._run(config, _state(brews=["a"], casks=["c"]))
        self.assertEqual(fake.calls, [["/brew", "install", "new"]])

        with mock.patch.object(brew, "run_command", FakeBrew()) as fake:
            with (
                mock.patch.object(brew.sys, "platform", "darwin"),
                mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            ):
                state = _state(brews=["a"], casks=["c"])
                self.assertTrue(brew.install_brew_packages(config, state, update=True))
        self.assertEqual(
            fake.calls,
            [
                ["/brew", "update"],
                ["/brew", "upgrade", "--formula", "a"],
                ["/brew", "upgrade", "--cask", "c"],
                ["/brew", "install", "new"],
            ],
        )
        self.assertNotIn("HOMEBREW_NO_INSTALL_UPGRADE", fake.envs[0])

    def test_update_refreshes_homebrew_even_with_auto_update_off(self):
        config = {"brews": ["a"], "onActivation": {"autoUpdate": False}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", FakeBrew()) as fake,
        ):
            self.assertTrue(brew.install_brew_packages(config, _state(brews=["a"]), update=True))
            self.assertEqual(
                dict(brew.diff_brew(config, _state(brews=["a"]), True))["homebrew"],
                ["    ~ update Homebrew (brew update)"],
            )
        self.assertEqual(fake.calls, [["/brew", "update"], ["/brew", "upgrade", "--formula", "a"]])
        self.assertEqual(fake.envs[0]["HOMEBREW_NO_AUTO_UPDATE"], "1")

    def test_update_without_brew_upgrades_skips_brew_update(self):
        config = {"masApps": {"App": 1}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "_mas_bin_from_env", return_value="/mas"),
            mock.patch.object(brew, "run_command", FakeBrew()) as fake,
        ):
            state = _state(masApps={"App": 1})
            self.assertTrue(brew.install_brew_packages(config, state, update=True))
            self.assertNotIn("homebrew", dict(brew.diff_brew(config, state, True)))
        self.assertEqual(fake.calls, [["/mas", "upgrade", "1"]])

    def test_failed_brew_update_still_upgrades(self):
        fake = FakeBrew()
        fake.fail.add("update")
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            result = brew.install_brew_packages({"brews": ["a"]}, _state(brews=["a"]), update=True)
        self.assertFalse(result)
        self.assertIn(["/brew", "upgrade", "--formula", "a"], fake.calls)

    def test_core_qualified_rename_only_renames_state(self):
        pairs = (
            ("brews", "homebrew/core/foo", "foo"),
            ("brews", "homebrew/homebrew-core/foo", "foo"),
            ("casks", "homebrew/cask/foo", "foo"),
            ("brews", "User/homebrew-tap/foo", "user/tap/foo"),
        )
        for key, qualified, short in pairs:
            for config_name, state_name in ((qualified, short), (short, qualified)):
                with self.subTest(key=key, config=config_name):
                    state = _state(**{key: [state_name]})
                    config = {key: [config_name]}
                    with (
                        mock.patch.object(brew.sys, "platform", "darwin"),
                        mock.patch.object(brew, "_brew_bin", return_value="/brew"),
                        mock.patch.object(brew, "run_command", FakeBrew()) as fake,
                    ):
                        self.assertEqual(brew.diff_brew(config, state), [])
                        self.assertTrue(brew.install_brew_packages(config, state))
                    self.assertEqual(fake.calls, [])
                    self.assertEqual(state["brew"][key], [config_name])

    def test_move_between_core_and_a_tap_replaces_the_package(self):
        # Same short name, another tap: a different package, and brew can't
        # have both, so the old one is uninstalled before the new install.
        for old, new in (("terraform", "hashicorp/tap/terraform"), ("u/t/foo", "foo")):
            for key, kind in (("brews", "--formula"), ("casks", "--cask")):
                with self.subTest(old=old, key=key):
                    table = "formulae" if key == "brews" else "casks"
                    fake = FakeBrew(**{table: {old: {}}})
                    state = _state(**{key: [old]})
                    result, fake = self._run({key: [new]}, state, fake)
                    self.assertTrue(result)
                    changes = [c[1:] for c in fake.calls if c[1] in ("install", "uninstall")]
                    self.assertEqual(changes[0], ["uninstall", kind, old])
                    self.assertEqual(changes[1][0], "install")
                    self.assertEqual(changes[1][-1], new)
                    self.assertEqual(len(changes), 2)
                    self.assertEqual(state["brew"][key], [new])

    def test_move_of_a_hand_removed_package_installs_the_new_one(self):
        state = _state(brews=["terraform"])
        result, fake = self._run({"brews": ["hashicorp/tap/terraform"]}, state)
        self.assertIn(["/brew", "install", "hashicorp/tap/terraform"], fake.calls)
        self.assertEqual(state["brew"]["brews"], ["hashicorp/tap/terraform"])
        self.assertTrue(result)

    def test_formula_move_does_not_keep_a_dropped_cask_of_the_same_name(self):
        fake = FakeBrew(formulae={"foo": {}}, casks={"foo": {}})
        state = _state(brews=["foo"], casks=["foo"])
        result, fake = self._run({"brews": ["u/t/foo"]}, state, fake)
        self.assertTrue(result)
        self.assertIn(["/brew", "uninstall", "--cask", "foo"], fake.calls)
        self.assertEqual(state["brew"]["casks"], [])

    def test_failed_move_fails_the_install_phase(self):
        fake = FakeBrew(formulae={"terraform": {}, "user": {"deps": ["terraform"]}})
        state = _state(brews=["terraform"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            config = {"brews": ["hashicorp/tap/terraform"]}
            self.assertFalse(brew.install_brew_packages(config, state, phase=brew.INSTALL))
        self.assertFalse([c for c in fake.calls if c[1] == "install"])

    def test_cleanup_keeps_deps_of_the_moved_package(self):
        fake = FakeBrew(
            formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}},
            taps=["u/t"],
            available={"u/t/foo": {"deps": ["libx"]}},
        )
        state = _state(brews=["foo"], taps=["u/t"])
        config = {"brews": ["u/t/foo"], "taps": ["u/t"], "onActivation": {"cleanup": "uninstall"}}
        result, fake = self._run(config, state, fake)
        self.assertTrue(result)
        self.assertNotIn("libx", [c[-1] for c in fake.calls if c[1] == "uninstall"])
        self.assertIn("libx", fake.formulae)

    def test_short_name_of_the_same_tap_package_is_a_rename(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[1:3] == ["list", "--formula"]:
                return 0, "u/t/foo\n", ""
            return 0, "", ""

        for name in ("u/t/foo", "U/homebrew-t/foo"):
            with self.subTest(name=name):
                calls.clear()
                state = _state(brews=["foo"])
                with (
                    mock.patch.object(brew.sys, "platform", "darwin"),
                    mock.patch.object(brew, "_brew_bin", return_value="/brew"),
                    mock.patch.object(brew, "run_command", fake_run),
                ):
                    self.assertTrue(brew.install_brew_packages({"brews": [name]}, state))
                self.assertEqual([c for c in calls if c[1] not in ("info", "list")], [])
                self.assertEqual(state["brew"]["brews"], [name])

    def test_short_name_brew_now_resolves_to_the_tap_is_still_a_move(self):
        # core foo is installed; brew info foo would name u/t/foo after a migration
        fake = FakeBrew(formulae={"foo": {}})
        state = _state(brews=["foo"])
        result, fake = self._run({"brews": ["u/t/foo"]}, state, fake)
        self.assertTrue(result)
        self.assertIn(["/brew", "uninstall", "--formula", "foo"], fake.calls)
        self.assertIn(["/brew", "install", "u/t/foo"], fake.calls)

    def test_failed_uninstall_keeps_a_short_name_installed_from_a_tap(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "uninstall":
                return 1, "", "refused"
            if cmd[1] == "list":
                return 0, "u/t/foo\n", ""
            return 0, "", ""

        state = _state(brews=["foo"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertFalse(brew.install_brew_packages({"brews": []}, state))
        self.assertEqual(state["brew"]["brews"], ["foo"])

    def test_move_autoremoves_the_old_package_deps(self):
        fake = FakeBrew(formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}})
        state = _state(brews=["foo"])
        result, fake = self._run({"brews": ["u/t/foo"]}, state, fake)
        self.assertTrue(result)
        self.assertEqual(fake.calls[-1], ["/brew", "autoremove"])

    def test_failed_tap_keeps_the_old_package_across_phases(self):
        for cleanup in ({}, {"onActivation": {"cleanup": "uninstall"}}):
            with self.subTest(cleanup=cleanup):
                fake = FakeBrew(formulae={"terraform": {}})
                fake.fail.add("tap")
                state = _state(brews=["terraform"])
                config = {
                    "brews": ["hashicorp/tap/terraform"],
                    "taps": ["hashicorp/tap"],
                    **cleanup,
                }
                with (
                    mock.patch.object(brew.sys, "platform", "darwin"),
                    mock.patch.object(brew, "_brew_bin", return_value="/brew"),
                    mock.patch.object(brew, "run_command", fake),
                ):
                    brew.install_brew_packages(config, state, phase=brew.INSTALL)
                    brew.install_brew_packages(config, state, phase=brew.REMOVE)
                self.assertIn("terraform", fake.formulae)
                self.assertEqual(state["brew"]["brews"], ["terraform"])

    def test_cleanup_keeps_deps_of_a_kept_old_package(self):
        fake = FakeBrew(formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}})
        fake.fail.add("tap")
        state = _state(brews=["foo"])
        config = {"brews": ["u/t/foo"], "taps": ["u/t"], "onActivation": {"cleanup": "uninstall"}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            brew.install_brew_packages(config, state, phase=brew.INSTALL)
            brew.install_brew_packages(config, state, phase=brew.REMOVE)
            brew.install_brew_packages(config, state)
        self.assertFalse([c for c in fake.calls if c[1] == "uninstall"])
        self.assertIn("libx", fake.formulae)

    def test_failed_tap_keeps_the_old_package(self):
        fake = FakeBrew(formulae={"terraform": {}})
        fake.fail.add("tap")
        state = _state(brews=["terraform"])
        config = {"brews": ["hashicorp/tap/terraform"], "taps": ["hashicorp/tap"]}
        result, fake = self._run(config, state, fake)
        self.assertFalse(result)
        self.assertIn("terraform", fake.formulae)
        self.assertFalse([c for c in fake.calls if c[1] in ("install", "uninstall")])

    def test_failed_uninstall_matches_another_tap_spelling(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "uninstall":
                return 1, "", "refused"
            if cmd[1] == "list":
                return 0, "user/tap/foo\n", ""
            return 0, "", ""

        state = _state(brews=["User/homebrew-tap/foo"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertFalse(brew.install_brew_packages({"brews": []}, state))
        self.assertEqual(state["brew"]["brews"], ["User/homebrew-tap/foo"])

    def test_failed_owed_autoremove_stays_owed(self):
        fake = FakeBrew(formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}})
        state = _state(brews=["foo"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            config = {"brews": ["u/t/foo"]}
            brew.install_brew_packages(config, state, phase=brew.INSTALL)
            fake.fail.add("autoremove")
            brew.install_brew_packages(config, state, phase=brew.REMOVE)
            self.assertTrue(state["brew"].get("autoremoveOwed"))
            fake.fail.discard("autoremove")
            brew.install_brew_packages(config, state, phase=brew.REMOVE)
        self.assertEqual(fake.calls[-1], ["/brew", "autoremove"])
        self.assertNotIn("autoremoveOwed", state["brew"])

    def test_failed_cleanup_keeps_the_autoremove_owed(self):
        fake = FakeBrew(formulae={"bar": {}, "u/t/foo": {}}, taps=["u/t"])
        fake.fail.add("uninstall")
        state = _state(brews=["u/t/foo"])
        state["brew"]["autoremoveOwed"] = True
        config = {"brews": ["u/t/foo"], "onActivation": {"cleanup": "uninstall"}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            self.assertFalse(brew.install_brew_packages(config, state, phase=brew.REMOVE))
        self.assertIn(["/brew", "uninstall", "bar"], fake.calls)
        self.assertTrue(state["brew"].get("autoremoveOwed"))

    def test_tap_package_renamed_to_its_short_name_is_a_rename(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1:4] == ["info", "--json=v2", "--formula"]:
                entry = {"name": "foo", "full_name": "u/t/foo", "aliases": [], "oldnames": []}
                return 0, json.dumps({"formulae": [entry]}), ""
            if cmd[1] in ("install", "uninstall"):
                raise AssertionError(cmd)
            return 0, "", ""

        state = _state(brews=["u/t/foo"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertTrue(brew.install_brew_packages({"brews": ["foo"]}, state))
        self.assertEqual(state["brew"]["brews"], ["foo"])

    def test_failed_autoremove_after_a_move_is_owed(self):
        fake = FakeBrew(formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}})
        fake.fail.add("autoremove")
        state = _state(brews=["foo"])
        result, fake = self._run({"brews": ["u/t/foo"]}, state, fake)
        self.assertTrue(state["brew"].get("autoremoveOwed"))

    def test_move_autoremoves_in_the_remove_phase(self):
        fake = FakeBrew(formulae={"foo": {"deps": ["libx"]}, "libx": {"on_request": False}})
        state = _state(brews=["foo"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            config = {"brews": ["u/t/foo"]}
            self.assertTrue(brew.install_brew_packages(config, state, phase=brew.INSTALL))
            self.assertNotIn(["/brew", "autoremove"], fake.calls)
            self.assertTrue(brew.install_brew_packages(config, state, phase=brew.REMOVE))
        self.assertEqual(fake.calls[-1], ["/brew", "autoremove"])
        self.assertNotIn("autoremoveOwed", state["brew"])

    def test_failed_uninstall_of_moved_package_skips_the_install(self):
        fake = FakeBrew(formulae={"terraform": {}, "user": {"deps": ["terraform"]}})
        state = _state(brews=["terraform"])
        result, fake = self._run({"brews": ["hashicorp/tap/terraform"]}, state, fake)
        self.assertFalse(result)
        self.assertFalse([c for c in fake.calls if c[1] == "install"])
        self.assertEqual(state["brew"]["brews"], ["terraform"])

    def test_ambiguous_short_name_is_not_a_rename(self):
        state = _state(brews=["foo"])
        result, fake = self._run({"brews": ["a/b/foo", "c/d/foo"]}, state)
        self.assertTrue(result)
        self.assertIn(["/brew", "install", "a/b/foo", "c/d/foo"], fake.calls)
        self.assertIn(["/brew", "uninstall", "foo"], fake.calls)

    def test_move_to_another_tap_is_not_a_rename(self):
        state = _state(brews=["a/b/foo"])
        result, fake = self._run({"brews": ["c/d/foo"]}, state, FakeBrew(formulae={"a/b/foo": {}}))
        self.assertTrue(result)
        changes = [c for c in fake.calls if c[1] in ("install", "uninstall")]
        self.assertEqual(
            changes,
            [["/brew", "uninstall", "--formula", "a/b/foo"], ["/brew", "install", "c/d/foo"]],
        )

    def test_renamed_cask_token_only_renames_state(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[1:4] == ["info", "--json=v2", "--cask"]:
                entry = {"token": "new-app", "full_token": "new-app", "old_tokens": ["old-app"]}
                return 0, json.dumps({"casks": [entry]}), ""
            if cmd[1:4] == ["info", "--json=v2", "--formula"]:
                entry = {"name": "newf", "full_name": "newf", "aliases": [], "oldnames": ["oldf"]}
                return 0, json.dumps({"formulae": [entry]}), ""
            raise AssertionError(f"unexpected {cmd}")

        config = {"brews": ["newf"], "casks": ["new-app"]}
        state = _state(brews=["oldf"], casks=["old-app"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertEqual(brew.diff_brew(config, state), [])
            self.assertTrue(brew.install_brew_packages(config, state))
        self.assertEqual(state["brew"]["brews"], ["newf"])
        self.assertEqual(state["brew"]["casks"], ["new-app"])
        self.assertTrue(all(c[1] == "info" for c in calls))

    def test_cask_old_token_never_renames_a_formula(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[1:4] == ["info", "--json=v2", "--cask"]:
                entry = {"token": "foo", "full_token": "foo", "old_tokens": ["bar"]}
                return 0, json.dumps({"casks": [entry]}), ""
            if cmd[1:4] == ["info", "--json=v2", "--formula"]:
                entry = {"name": "foo", "full_name": "foo", "aliases": [], "oldnames": []}
                return 0, json.dumps({"formulae": [entry]}), ""
            return 0, "", ""

        config = {"brews": ["foo"], "casks": ["foo", "baz"]}
        state = _state(brews=["bar"], casks=["baz", "qux"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertTrue(brew.install_brew_packages(config, state))
        self.assertIn(["/brew", "install", "foo"], calls)
        self.assertIn(["/brew", "uninstall", "bar"], calls)

    def test_unrelated_swap_still_installs_and_removes(self):
        fake = FakeBrew(casks={"old-app": {}})
        result, fake = self._run({"casks": ["new-app"]}, _state(casks=["old-app"]), fake)
        self.assertTrue(result)
        self.assertIn(["/brew", "install", "--cask", "new-app"], fake.calls)
        self.assertIn(["/brew", "uninstall", "--cask", "old-app"], fake.calls)

    def test_without_cleanup_unmanaged_items_are_never_queried(self):
        result, fake = self._run({"brews": ["a"]}, _state(brews=["a"]))
        self.assertTrue(result)
        self.assertEqual(fake.calls, [])

    def test_without_cleanup_owned_removals_stay_one_batch(self):
        fake = FakeBrew(formulae={"app": {"deps": ["lib"]}, "lib": {}})
        result, fake = self._run({}, _state(brews=["app", "lib"]), fake)
        self.assertTrue(result)
        self.assertEqual(self._removed(fake), [["uninstall", "app", "lib"]])
        self.assertIn(["/brew", "autoremove"], fake.calls)

    def test_zap_cleanup_removes_unmanaged_items(self):
        fake = FakeBrew(
            formulae={
                "kubernetes-cli": {"aliases": ["kubectl"]},
                "stray": {},
                "owned": {},
                "x/y/tapped": {"tap": "x/y"},
            },
            casks={"kitty": {}, "junk": {}, "m/tap/muxy": {"tap": "m/tap"}},
            taps=["homebrew/core", "homebrew/cask", "homebrew/bundle", "x/y", "z/w", "m/tap"],
        )
        config = {
            "brews": ["kubectl", "x/y/tapped"],
            "casks": ["kitty", "m/tap/muxy"],
            "onActivation": {"cleanup": "zap"},
        }
        result, fake = self._run(config, _state(brews=["owned"]), fake)

        self.assertTrue(result)
        self.assertEqual(
            self._removed(fake),
            [
                ["uninstall", "--cask", "--zap", "junk"],
                ["uninstall", "owned"],
                ["uninstall", "stray"],
            ],
        )
        # Built-in taps are never untapped; x/y and m/tap back configured packages.
        self.assertEqual([c[2] for c in fake.calls if c[1] == "untap"], ["z/w"])
        self.assertNotIn(["/brew", "autoremove"], fake.calls)

    def test_cleanup_removes_dependents_before_dependencies(self):
        # stray -> lib -> base: brew refuses lib while stray is installed, and its
        # own autoremove would delete lib and base before tools gets to them.
        fake = FakeBrew(
            formulae={
                "stray": {"deps": ["lib"]},
                "lib": {"deps": ["base"], "on_request": False},
                "base": {"on_request": False},
                "kept": {"deps": ["base2"]},
                "base2": {"on_request": False},
            }
        )
        config = {"brews": ["kept"], "onActivation": {"cleanup": "uninstall"}}
        result, fake = self._run(config, _state(brews=["kept"]), fake)
        self.assertTrue(result)
        self.assertEqual(
            self._removed(fake),
            [["uninstall", "stray"], ["uninstall", "lib"], ["uninstall", "base"]],
        )
        uninstall_envs = [e for c, e in zip(fake.calls, fake.envs) if c[1] == "uninstall"]
        self.assertTrue(all(e.get("HOMEBREW_NO_AUTOREMOVE") == "1" for e in uninstall_envs))
        self.assertEqual(set(fake.formulae), {"kept", "base2"})

    def test_owned_removals_under_cleanup_are_ordered_too(self):
        fake = FakeBrew(formulae={"app": {"deps": ["lib"]}, "lib": {}})
        result, fake = self._run(
            {"onActivation": {"cleanup": "zap"}}, _state(brews=["lib", "app"]), fake
        )
        self.assertTrue(result)
        self.assertEqual(self._removed(fake), [["uninstall", "app"], ["uninstall", "lib"]])

    def test_dependencies_of_kept_casks_are_never_targeted(self):
        fake = FakeBrew(
            formulae={"helper": {}},
            casks={"app": {"formula": ["helper"], "cask": ["runtime"]}, "runtime": {}},
        )
        config = {"casks": ["app"], "onActivation": {"cleanup": "zap"}}
        _, fake = self._run(config, _state(casks=["app"]), fake)
        self.assertEqual(self._removed(fake), [])

    def test_dependencies_of_pending_installs_are_never_targeted(self):
        fake = FakeBrew(formulae={"libfoo": {}}, available={"newtool": {"deps": ["libfoo"]}})
        config = {"brews": ["newtool"], "onActivation": {"cleanup": "zap"}}
        result, fake = self._run(config, {}, fake)
        self.assertTrue(result)
        self.assertIn(["/brew", "install", "newtool"], fake.calls)
        self.assertEqual(self._removed(fake), [])
        self.assertIn("libfoo", fake.formulae)

    def test_cask_requirements_of_pending_casks_are_never_targeted(self):
        fake = FakeBrew(casks={"runtime": {}}, available={"app": {"cask": ["runtime"]}})
        config = {"casks": ["app"], "onActivation": {"cleanup": "zap"}}
        _, fake = self._run(config, {}, fake)
        self.assertEqual(self._removed(fake), [])

    def test_cleanup_waits_for_new_taps(self):
        fake = FakeBrew(formulae={"stray": {}}, available={"u/t/tool": {"deps": ["stray"]}})
        config = {"taps": ["u/t"], "brews": ["u/t/tool"], "onActivation": {"cleanup": "zap"}}
        result, fake = self._run(config, {}, fake)
        self.assertTrue(result)
        self.assertIn(["/brew", "tap", "u/t"], fake.calls)
        self.assertFalse([c for c in fake.calls if c[1] == "deps"])
        self.assertEqual(self._removed(fake), [])

    def test_mas_is_kept_while_mas_apps_are_configured(self):
        fake = FakeBrew(formulae={"mas": {}})
        config = {"masApps": {"Pages": 1}, "onActivation": {"cleanup": "zap"}}
        with mock.patch.object(brew, "_mas_bin_from_env", return_value="/mas"):
            _, fake = self._run(config, _state(masApps={"Pages": 1}), fake)
        self.assertEqual(self._removed(fake), [])

    def test_owned_removals_run_when_cleanup_is_deferred(self):
        fake = FakeBrew(formulae={"old": {}, "stray": {}}, casks={"gone": {}})
        config = {"taps": ["u/t"], "onActivation": {"cleanup": "zap"}}
        state = _state(brews=["old"], casks=["gone"])
        result, fake = self._run(config, state, fake)
        self.assertTrue(result)
        self.assertEqual(
            self._removed(fake), [["uninstall", "old"], ["uninstall", "--cask", "--zap", "gone"]]
        )
        self.assertIn("stray", fake.formulae)
        self.assertEqual((state["brew"]["brews"], state["brew"]["casks"]), ([], []))

    def test_owned_removals_run_when_cleanup_query_fails(self):
        fake = FakeBrew(formulae={"old": {}})
        fake.fail.add("info")
        state = _state(brews=["old"])
        result, fake = self._run({"onActivation": {"cleanup": "uninstall"}}, state, fake)
        self.assertFalse(result)
        self.assertEqual(self._removed(fake), [["uninstall", "old"]])
        self.assertEqual(state["brew"]["brews"], [])

    def test_cask_requirements_resolve_transitively(self):
        # app (pending) -> mid (pending) -> runtime (installed cask) and libx (installed leaf).
        fake = FakeBrew(
            formulae={"libx": {}},
            casks={"runtime": {}},
            available={"app": {"cask": ["mid"]}, "mid": {"cask": ["runtime"], "formula": ["libx"]}},
        )
        config = {"casks": ["app"], "onActivation": {"cleanup": "zap"}}
        _, fake = self._run(config, {}, fake)
        self.assertEqual(self._removed(fake), [])

    def test_mas_is_kept_while_mas_apps_are_being_removed(self):
        fake = FakeBrew(formulae={"mas": {}})
        with mock.patch.object(brew, "_mas_bin_from_env", return_value="/mas"):
            _, fake = self._run(
                {"onActivation": {"cleanup": "zap"}}, _state(masApps={"Pages": 1}), fake
            )
        self.assertEqual(self._removed(fake), [])
        self.assertIn(["/mas", "uninstall", "1"], fake.calls)

    def test_missing_mas_with_pending_work_fails(self):
        state = {}
        with mock.patch.object(brew, "_mas_bin_from_env", return_value=None):
            result, _ = self._run({"masApps": {"Pages": 1}}, state)
        self.assertFalse(result)
        self.assertEqual(state["brew"]["masApps"], {})

    def test_dropped_core_tap_is_forgotten_not_untapped(self):
        state = _state(taps=["homebrew/core", "u/t"])
        result, fake = self._run({"taps": ["u/t"]}, state)
        self.assertTrue(result)
        self.assertEqual(fake.calls, [])
        self.assertEqual(state["brew"]["taps"], ["u/t"])
        self.assertEqual(
            brew._plan(brew.parse_brew({})[0], _state(taps=["homebrew/core"])["brew"])[
                "taps_remove"
            ],
            [],
        )

    def test_one_failed_removal_does_not_block_others(self):
        fake = FakeBrew(formulae={"a": {}, "b": {}})
        fake.fail.add(("uninstall", "a"))
        result, fake = self._run({"onActivation": {"cleanup": "zap"}}, {}, fake)
        self.assertFalse(result)
        self.assertIn(["/brew", "uninstall", "b"], fake.calls)

    def test_trusted_only_tap_is_kept(self):
        fake = FakeBrew(taps=["u/t"])
        config = {"trust": {"taps": ["u/homebrew-t"]}, "onActivation": {"cleanup": "zap"}}
        _, fake = self._run(config, _state(trustedTaps=["u/t"]), fake)
        self.assertFalse([c for c in fake.calls if c[1] in ("untap", "untrust")])

    def test_tap_of_full_entry_is_normalized_and_kept(self):
        fake = FakeBrew(casks={"u/t/app": {"tap": "u/t"}}, taps=["u/t"])
        config = {"casks": ["u/homebrew-t/app"], "onActivation": {"cleanup": "zap"}}
        _, fake = self._run(config, _state(casks=["u/homebrew-t/app"]), fake)
        self.assertFalse([c for c in fake.calls if c[1] == "untap"])

    def test_core_tap_is_never_untapped(self):
        _, fake = self._run({"taps": []}, _state(taps=["homebrew/core"]))
        self.assertFalse([c for c in fake.calls if c[1] == "untap"])

    def test_failed_tap_is_not_trusted(self):
        fake = FakeBrew()
        fake.fail.add("tap")
        state = {}
        result, fake = self._run({"taps": ["u/t"], "trust": {"taps": ["u/t"]}}, state, fake)
        self.assertFalse(result)
        self.assertNotIn(["/brew", "trust", "--tap", "u/t"], fake.calls)
        self.assertEqual(state["brew"]["trustedTaps"], [])

    def test_uninstall_cleanup_does_not_zap(self):
        fake = FakeBrew(casks={"junk": {}})
        _, fake = self._run({"onActivation": {"cleanup": "uninstall"}}, {}, fake)
        self.assertEqual(self._removed(fake), [["uninstall", "--cask", "junk"]])

    def test_zap_applies_to_owned_cask_removals(self):
        fake = FakeBrew(casks={"old": {}})
        _, fake = self._run({"onActivation": {"cleanup": "zap"}}, _state(casks=["old"]), fake)
        self.assertEqual(self._removed(fake), [["uninstall", "--cask", "--zap", "old"]])

    def test_cleanup_with_nothing_unmanaged_only_queries(self):
        fake = FakeBrew(formulae={"a": {}}, taps=["homebrew/core"])
        config = {"brews": ["a"], "onActivation": {"cleanup": "zap"}}
        result, fake = self._run(config, _state(brews=["a"]), fake)
        self.assertTrue(result)
        self.assertEqual({c[1] for c in fake.calls}, {"leaves", "tap", "info"})

    def test_failed_cleanup_query_removes_nothing_but_still_installs(self):
        fake = FakeBrew(formulae={"stray": {}})
        fake.fail.add("leaves")
        result, fake = self._run({"brews": ["a"], "onActivation": {"cleanup": "zap"}}, {}, fake)
        self.assertFalse(result)
        self.assertIn(["/brew", "install", "a"], fake.calls)
        self.assertEqual(self._removed(fake), [])

    def test_trust_taps_before_install_and_untrust_on_removal(self):
        state = {}
        config = {"taps": ["u/homebrew-t"], "trust": {"taps": ["u/homebrew-t"]}, "brews": ["u/t/f"]}
        _, fake = self._run(config, state)
        self.assertEqual(
            fake.calls[:3],
            [
                ["/brew", "tap", "u/t"],
                ["/brew", "trust", "--tap", "u/t"],
                ["/brew", "install", "u/t/f"],
            ],
        )
        self.assertEqual(state["brew"]["trustedTaps"], ["u/t"])

        _, fake = self._run({"taps": ["u/t"], "brews": ["u/t/f"]}, state)
        self.assertEqual(fake.calls, [["/brew", "untrust", "--tap", "u/t"]])
        self.assertEqual(state["brew"]["trustedTaps"], [])


class BrewMoveNeverZapsTest(unittest.TestCase):
    """A package moving to another tap is replaced with a plain uninstall:
    `cleanup: zap` must never delete its app data, whatever fails."""

    MOVES = (("a/b/foo", "c/d/foo"), ("foo", "c/d/foo"), ("a/b/foo", "foo"))
    KINDS = (("brews", "formulae", "--formula"), ("casks", "casks", "--cask"))
    SPLIT = (brew.INSTALL, brew.REMOVE)

    def _run(self, key, table, old, new, cleanup, phases, fail=(), live_taps=("a/b", "c/d")):
        # junk: an unmanaged cask, so a zap cleanup visibly ran
        packages = {"formulae": {}, "casks": {"junk": {}}}
        packages[table][old] = {}
        fake = FakeBrew(**packages, taps=list(live_taps))
        fake.fail |= set(fail)
        state = _state(**{key: [old]}, taps=["a/b"] if "/" in old else [])
        taps = [new.rsplit("/", 1)[0]] if "/" in new else []
        config = {key: [new], "taps": taps, "onActivation": {"cleanup": cleanup}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            for phase in phases:
                brew.install_brew_packages(config, state, phase=phase)
        return fake, state

    def _cases(self, phase_sets):
        return [
            (old, new, key, table, kind, cleanup, phases)
            for old, new in self.MOVES
            for key, table, kind in self.KINDS
            for cleanup in brew.CLEANUP_MODES
            for phases in phase_sets
        ]

    def _assert_never_zapped(self, fake, old, kind, cleanup, cleaned=True):
        uninstalls = [c for c in fake.calls if c[1] == "uninstall"]
        # Only the move itself removes `foo`, under either spelling.
        for cmd, env in zip(fake.calls, fake.envs):
            if cmd not in uninstalls or cmd[-1] == "junk":
                continue
            self.assertEqual(cmd, ["/brew", "uninstall", kind, old])
            self.assertEqual(env.get("HOMEBREW_NO_AUTOREMOVE"), "1")
        junk = ["/brew", "uninstall", "--cask"] + (["--zap"] if cleanup == "zap" else []) + ["junk"]
        if cleaned:
            self.assertIn(junk, uninstalls)
        else:
            self.assertFalse([c for c in uninstalls if c[-1] == "junk"])

    def test_move_replaces_the_old_package_without_zapping(self):
        for old, new, key, table, kind, cleanup, phases in self._cases(((None,), self.SPLIT)):
            with self.subTest(old=old, new=new, key=key, cleanup=cleanup, ph=phases):
                fake, state = self._run(key, table, old, new, cleanup, phases)
                self._assert_never_zapped(fake, old, kind, cleanup)
                self.assertIn(["/brew", "uninstall", kind, old], fake.calls)
                self.assertNotIn(old, getattr(fake, table))
                self.assertIn(new, getattr(fake, table))
                self.assertEqual(state["brew"][key], [new])

    def test_failed_install_of_the_new_package_never_zaps_the_old_one(self):
        for old, new, key, table, kind, cleanup, phases in self._cases(((None,), self.SPLIT)):
            with self.subTest(old=old, new=new, key=key, cleanup=cleanup, ph=phases):
                fake, state = self._run(key, table, old, new, cleanup, phases, {"install"})
                self._assert_never_zapped(fake, old, kind, cleanup)
                self.assertIn(["/brew", "uninstall", kind, old], fake.calls)

    def test_failed_uninstall_keeps_the_old_package_unzapped(self):
        phase_sets = ((None,), self.SPLIT, (brew.REMOVE,))
        for old, new, key, table, kind, cleanup, phases in self._cases(phase_sets):
            with self.subTest(old=old, new=new, key=key, cleanup=cleanup, ph=phases):
                fail = {("uninstall", kind, old)}
                fake, state = self._run(key, table, old, new, cleanup, phases, fail)
                self._assert_never_zapped(fake, old, kind, cleanup)
                self.assertIn(old, getattr(fake, table))
                self.assertEqual(state["brew"][key], [old])

    def test_failed_tap_keeps_the_old_package_unzapped(self):
        for old, new, key, table, kind, cleanup, phases in self._cases(((None,), self.SPLIT)):
            with self.subTest(old=old, new=new, key=key, cleanup=cleanup, ph=phases):
                if "/" not in new:
                    continue
                fail = {("tap", "c/d")}
                fake, state = self._run(key, table, old, new, cleanup, phases, fail, ["a/b"])
                # cleanup waits for the configured tap, so it zaps nothing
                self._assert_never_zapped(fake, old, kind, cleanup, cleaned=False)
                self.assertIn(old, getattr(fake, table))
                self.assertEqual(state["brew"][key], [old])

    def test_remove_phase_alone_keeps_the_pending_move_unzapped(self):
        for old, new, key, table, kind, cleanup, phases in self._cases(((brew.REMOVE,),)):
            with self.subTest(old=old, new=new, key=key, cleanup=cleanup, ph=phases):
                fake, state = self._run(key, table, old, new, cleanup, phases)
                self._assert_never_zapped(fake, old, kind, cleanup)
                self.assertNotIn(["/brew", "uninstall", kind, old], fake.calls)
                self.assertIn(old, getattr(fake, table))
                self.assertEqual(state["brew"][key], [old])


class BrewDiffTest(unittest.TestCase):
    def _diff(self, config, state, fake):
        def read_only(cmd, env=None, cwd=None):
            if cmd[1] in ("install", "uninstall", "untap", "trust", "untrust", "autoremove") or (
                cmd[1] == "tap" and len(cmd) > 2
            ):
                raise AssertionError(f"diff ran a mutating command: {cmd}")
            return fake(cmd, env, cwd)

        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", read_only),
        ):
            return dict(brew.diff_brew(config, state))

    def test_cleanup_rows_are_marked_unowned(self):
        fake = FakeBrew(
            formulae={"stray": {"deps": ["dep"]}, "dep": {"on_request": False}},
            casks={"junk": {}},
            taps=["homebrew/core", "z/w"],
        )
        rows = self._diff({"onActivation": {"cleanup": "zap"}}, {}, fake)
        self.assertEqual(
            rows["brews"],
            [
                "    - remove stray (not installed by tools)",
                "    - remove dep (dependency nothing else needs)",
            ],
        )
        self.assertEqual(rows["casks"], ["    - zap junk (not installed by tools)"])
        self.assertEqual(rows["taps"], ["    - untap z/w (not installed by tools)"])

    def test_deferred_cleanup_is_shown(self):
        fake = FakeBrew(formulae={"stray": {}})
        rows = self._diff({"taps": ["u/t"], "onActivation": {"cleanup": "zap"}}, {}, fake)
        self.assertEqual(rows["cleanup"], ["    ? cleanup deferred until tapped: u/t"])
        self.assertNotIn("brews", rows)

    def test_deferred_cleanup_still_lists_owned_removals_and_autoremove(self):
        fake = FakeBrew(formulae={"old": {}})
        rows = self._diff(
            {"taps": ["u/t"], "onActivation": {"cleanup": "zap"}}, _state(brews=["old"]), fake
        )
        self.assertEqual(
            rows["brews"], ["    - remove old", "    - autoremove dependencies nothing else needs"]
        )

    def test_errors_are_shown(self):
        rows = self._diff({"onActivation": {"cleanup": "all"}}, {}, FakeBrew())
        self.assertIn("errors", rows)


class BrewNixManagedTest(unittest.TestCase):
    """While nix-homebrew owns the prefix, brew is refused before any command."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = tmp.name
        os.makedirs(os.path.join(self.prefix, "Library", ".homebrew-is-managed-by-nix"))
        patches = (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_prefixes", return_value=[self.prefix]),
            mock.patch.object(brew, "run_command", side_effect=AssertionError("ran a command")),
            mock.patch.object(brew, "_bootstrap_brew", side_effect=AssertionError("bootstrapped")),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_deploy_refuses_with_work_pending(self):
        state = {}
        with mock.patch.object(brew, "_brew_bin", return_value=None):
            self.assertFalse(brew.install_brew_packages({"brews": ["a"]}, state))
        self.assertEqual(state, {})

    def test_deploy_refuses_cleanup(self):
        state = {"brew": {"brews": ["a"], "casks": [], "taps": [], "masApps": {}}}
        before = json.loads(json.dumps(state))
        with mock.patch.object(brew, "_brew_bin", return_value="/brew"):
            ok = brew.install_brew_packages(
                {"brews": ["a"], "onActivation": {"cleanup": "zap"}}, state
            )
        self.assertFalse(ok)
        self.assertEqual(state, before)

    def test_diff_shows_the_refusal(self):
        with mock.patch.object(brew, "_brew_bin", return_value="/brew"):
            rows = dict(brew.diff_brew({"brews": ["a"], "onActivation": {"cleanup": "zap"}}, {}))
        self.assertEqual(list(rows), ["errors"])
        (row,) = rows["errors"]
        self.assertIn("managed by nix-homebrew", row)
        self.assertIn(os.path.join(self.prefix, "Library", ".homebrew-is-managed-by-nix"), row)

    def test_in_sync_is_still_a_noop(self):
        state = {"brew": {"brews": ["a"], "casks": [], "taps": [], "masApps": {}}}
        self.assertTrue(brew.install_brew_packages({"brews": ["a"]}, state))
        self.assertEqual(brew.diff_brew({"brews": ["a"]}, state), [])

    def test_no_marker_no_refusal(self):
        os.rmdir(os.path.join(self.prefix, "Library", ".homebrew-is-managed-by-nix"))
        self.assertIsNone(brew._nix_managed_error())


class BrewPrefixTest(unittest.TestCase):
    def _prefix(self, found, table="/opt/homebrew/bin/brew"):
        with (
            mock.patch.object(brew, "_brew_bin", return_value=found),
            mock.patch.object(brew, "system_path", return_value=table),
        ):
            return _real_brew_prefixes()

    def test_found_brew_checks_the_known_prefix(self):
        self.assertEqual(self._prefix("/opt/homebrew/bin/brew"), ["/opt/homebrew"])

    def test_checks_the_known_prefix_when_brew_is_absent(self):
        self.assertEqual(self._prefix(None), ["/opt/homebrew"])

    def test_brew_found_outside_a_prefix_still_checks_known_prefixes(self):
        self.assertEqual(
            self._prefix("/run/current-system/sw/bin/brew"),
            ["/opt/homebrew", "/run/current-system/sw"],
        )

    def test_absent_brew_with_marker_refuses_before_bootstrap(self):
        with tempfile.TemporaryDirectory() as root:
            other, prefix = os.path.join(root, "other"), os.path.join(root, "opt")
            os.makedirs(os.path.join(prefix, "Library", ".homebrew-is-managed-by-nix"))
            state = {}
            with (
                mock.patch.object(brew.sys, "platform", "darwin"),
                mock.patch.object(brew, "_brew_prefixes", return_value=[other, prefix]),
                mock.patch.object(brew, "_brew_bin", return_value=None),
                mock.patch.object(brew, "run_command", side_effect=AssertionError("ran")),
                mock.patch.object(brew, "_bootstrap_brew", side_effect=AssertionError("boot")),
            ):
                self.assertFalse(brew.install_brew_packages({"brews": ["a"]}, state))
            self.assertEqual(state, {})


if __name__ == "__main__":
    unittest.main()


class BrewPhaseTest(unittest.TestCase):
    """INSTALL runs taps, installs and Mac App Store apps; REMOVE runs removals and
    untaps; together they do what one unphased reconcile does."""

    def _run(self, phase, state):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd[1:])
            return 0, "", ""

        config = {"brews": ["new"], "taps": ["x/new"]}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            self.assertTrue(brew.install_brew_packages(config, state, phase=phase))
        return calls

    def state(self):
        return {"brew": {"brews": ["old"], "casks": [], "taps": ["x/old"], "masApps": {}}}

    def test_install_phase_never_removes(self):
        state = self.state()
        calls = self._run(brew.INSTALL, state)
        self.assertEqual(
            calls, [["info", "--json=v2", "--formula", "new"], ["tap", "x/new"], ["install", "new"]]
        )
        self.assertEqual(state["brew"]["brews"], ["new", "old"])
        self.assertEqual(state["brew"]["taps"], ["x/new", "x/old"])

    def test_remove_phase_never_installs(self):
        state = self.state()
        calls = self._run(brew.REMOVE, state)
        self.assertEqual(
            calls,
            [
                ["info", "--json=v2", "--formula", "new"],
                ["uninstall", "old"],
                ["autoremove"],
                ["untap", "x/old"],
            ],
        )
        self.assertEqual(state["brew"]["brews"], [])
        self.assertEqual(state["brew"]["taps"], [])

    def test_both_phases_converge_like_one_run(self):
        state = self.state()
        self._run(brew.INSTALL, state)
        self._run(brew.REMOVE, state)
        self.assertEqual(state["brew"]["brews"], ["new"])
        self.assertEqual(state["brew"]["taps"], ["x/new"])

    def test_install_phase_skips_the_cleanup_query(self):
        state = self.state()
        with mock.patch.object(brew, "query_installed") as query:
            calls = self._run_cleanup(brew.INSTALL, state)
        query.assert_not_called()
        self.assertNotIn(["uninstall", "old"], calls)

    def _run_cleanup(self, phase, state):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd[1:])
            return 0, "", ""

        config = {"brews": ["new"], "onActivation": {"cleanup": "zap"}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            brew.install_brew_packages(config, state, phase=phase)
        return calls


class BrewPhaseCleanupTest(unittest.TestCase):
    def test_remove_phase_cleanup_keeps_mas_while_an_app_removal_is_pending(self):
        live = {"brews": [], "casks": [], "taps": [], "leaves": [], "deferred": [], "pending": []}
        spec, _ = brew.parse_brew({"brews": [], "onActivation": {"cleanup": "zap"}})
        prev = {"masApps": {"App": 1}}
        seen = []

        def targets(spec, prev, plan, live):
            seen.append(plan["mas_remove"])
            return brew._no_cleanup()

        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", return_value=(0, "", "")),
            mock.patch.object(brew, "query_installed", return_value=(live, None)),
            mock.patch.object(brew, "cleanup_targets", side_effect=targets),
        ):
            brew.install_brew_packages(
                {"onActivation": {"cleanup": "zap"}}, {"brew": prev}, phase=brew.REMOVE
            )
        self.assertEqual(seen, [[("App", 1)]])


class BrewPhaseMasTest(unittest.TestCase):
    def test_remove_phase_never_records_apps_install_did_not_install(self):
        state = {}
        config = {"masApps": {"Pages": 1}}
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", return_value=(0, "", "")),
            mock.patch.object(brew, "_mas_bin_from_env", return_value=None),
        ):
            self.assertFalse(brew.install_brew_packages(config, state, phase=brew.INSTALL))
            self.assertEqual(state["brew"]["masApps"], {})
            self.assertTrue(brew.install_brew_packages(config, state, phase=brew.REMOVE))
        self.assertEqual(state["brew"]["masApps"], {})

    def test_rename_is_still_adopted(self):
        state = {"brew": {"brews": [], "casks": [], "taps": [], "masApps": {"Old": 1}}}
        with mock.patch.object(brew.sys, "platform", "darwin"):
            self.assertTrue(
                brew.install_brew_packages({"masApps": {"New": 1}}, state, phase=brew.REMOVE)
            )
        self.assertEqual(state["brew"]["masApps"], {"New": 1})


class BrewRestartUnitsTest(unittest.TestCase):
    UNIT = "launchd:org.example.forgejo"
    CONFIG = {
        "brews": ["jq", {"name": "forgejo", "restartUnits": [UNIT]}],
        "casks": [{"name": "app", "restartUnits": ["launchd:org.example.app"]}],
    }

    def _run(self, config, state, fake_run, update=False):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake_run),
        ):
            return brew.install_brew_packages(config, state, update)

    def owed(self, state, unit=UNIT):
        entry = state.get("restartUnits", {}).get(unit)
        return entry and entry["sources"]

    def test_parse_accepts_names_and_mappings(self):
        spec, errors = brew.parse_brew(self.CONFIG)
        self.assertEqual(errors, [])
        self.assertEqual(spec.brews, {"jq", "forgejo"})
        self.assertEqual(spec.casks, {"app"})
        self.assertEqual(spec.brew_units, {"forgejo": [self.UNIT]})
        self.assertEqual(spec.cask_units, {"app": ["launchd:org.example.app"]})

    def test_parse_rejects_bad_entries(self):
        for raw in (
            {"brews": [{"restartUnits": [self.UNIT]}]},
            {"brews": [{"name": "x", "restartUnits": self.UNIT}]},
            {"brews": [{"name": "x", "args": []}]},
            {"casks": [""]},
            {"casks": [1]},
        ):
            _, errors = brew.parse_brew(raw)
            self.assertTrue(errors, raw)

    def test_install_owes_restart_and_records_plain_names(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 0, "", ""

        state = {}
        self.assertTrue(self._run(self.CONFIG, state, fake_run))
        self.assertIn(["/brew", "install", "forgejo", "jq"], calls)
        self.assertIn(["/brew", "install", "--cask", "app"], calls)
        self.assertEqual(state["brew"]["brews"], ["forgejo", "jq"])
        self.assertEqual(self.owed(state), ["brew/brews/forgejo"])
        self.assertEqual(self.owed(state, "launchd:org.example.app"), ["brew/casks/app"])

    def test_failed_install_owes_only_what_landed(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "install":
                return 1, "", "boom"
            if cmd[1] == "list":
                return 0, "jq\n", ""
            return 0, "", ""

        state = {}
        self.assertFalse(self._run({"brews": self.CONFIG["brews"]}, state, fake_run))
        self.assertIsNone(self.owed(state))

    def test_unchanged_owes_nothing(self):
        state = _state(brews=["forgejo", "jq"], casks=["app"])

        def fake_run(cmd, env=None, cwd=None):
            raise AssertionError(f"ran {cmd}")

        self.assertTrue(self._run(self.CONFIG, state, fake_run))
        self.assertNotIn("restartUnits", state)

    def _upgrade(self, before, after, fail=()):
        versions = iter([before, after])
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[1:4] == ["list", "--formula", "--versions"]:
                out = next(versions)
                return (1, "", "boom") if out is None else (0, out, "")
            if cmd[1] in fail:
                return 1, "", "boom"
            return 0, "", ""

        state = _state(brews=["forgejo", "jq"])
        result = self._run({"brews": self.CONFIG["brews"]}, state, fake_run, update=True)
        return result, state, calls

    def test_upgrade_owes_restart_only_when_version_changed(self):
        result, state, calls = self._upgrade("forgejo 1.0\n", "forgejo 1.0 1.1\n")
        self.assertTrue(result)
        self.assertIn(["/brew", "list", "--formula", "--versions", "forgejo"], calls)
        self.assertIn(["/brew", "upgrade", "--formula", "forgejo", "jq"], calls)
        self.assertEqual(self.owed(state), ["brew/brews/forgejo"])

        _, state, _ = self._upgrade("forgejo 1.1\n", "forgejo 1.1\n")
        self.assertNotIn("restartUnits", state)

    def test_upgrade_with_unknown_versions_owes_restart(self):
        _, state, _ = self._upgrade(None, "forgejo 1.1\n")
        self.assertEqual(self.owed(state), ["brew/brews/forgejo"])

    def test_failed_upgrade_still_owes_what_changed(self):
        result, state, _ = self._upgrade("forgejo 1.0\n", "forgejo 1.1\n", fail=("upgrade",))
        self.assertFalse(result)
        self.assertEqual(self.owed(state), ["brew/brews/forgejo"])

    def _install_new(self, before, after):
        versions = iter([before, after])
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            if cmd[1:4] == ["list", "--formula", "--versions"]:
                return 0, next(versions), ""
            return 0, "", ""

        state = _state(brews=["forgejo"])
        self.assertTrue(self._run({"brews": self.CONFIG["brews"]}, state, fake_run))
        return state, calls

    def test_install_owes_restart_of_tracked_brew_it_upgraded(self):
        state, calls = self._install_new("forgejo 1.0\n", "forgejo 1.1\n")
        self.assertIn(["/brew", "install", "jq"], calls)
        self.assertEqual(
            [c for c in calls if c[1] == "list"],
            [["/brew", "list", "--formula", "--versions", "forgejo"]] * 2,
        )
        self.assertEqual(self.owed(state), ["brew/brews/forgejo"])

        state, _ = self._install_new("forgejo 1.1\n", "forgejo 1.1\n")
        self.assertNotIn("restartUnits", state)

    def test_upgrade_without_units_queries_no_versions(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 0, "", ""

        self._run({"brews": ["jq"]}, _state(brews=["jq"]), fake_run, update=True)
        self.assertEqual(calls, [["/brew", "update"], ["/brew", "upgrade", "--formula", "jq"]])

    def test_diff_shows_queued_restart(self):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "run_command", side_effect=AssertionError("ran")),
        ):
            rows = dict(brew.diff_brew(self.CONFIG, _state(brews=["jq"])))
        self.assertEqual(rows["brews"], ["    + install forgejo", f"      notify: {self.UNIT}"])
        self.assertEqual(
            rows["casks"], ["    + install app", "      notify: launchd:org.example.app"]
        )

    def test_removing_a_mapping_entry_uninstalls_it(self):
        calls = []

        def fake_run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 0, "", ""

        state = _state(brews=["forgejo", "jq"])
        self.assertTrue(self._run({"brews": [{"name": "jq"}]}, state, fake_run))
        self.assertIn(["/brew", "uninstall", "forgejo"], calls)
        self.assertEqual(state["brew"]["brews"], ["jq"])


class BrewKeepTapOfKeptPackageTest(unittest.TestCase):
    """A tap stays while a package tools still owns is installed from it."""

    def _run(self, config, state, fake, phase=None):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            return brew.install_brew_packages(config, state, phase=phase)

    def _untaps(self, fake):
        return [c[2] for c in fake.calls if c[1] == "untap"]

    def test_failed_move_keeps_the_old_tap_until_the_old_package_is_gone(self):
        fake = FakeBrew(formulae={"a/b/foo": {}, "user": {"deps": ["a/b/foo"]}}, taps=["a/b"])
        state = _state(brews=["a/b/foo"], taps=["a/b"])
        config = {"brews": ["c/d/foo"], "taps": ["c/d"]}
        self.assertFalse(self._run(config, state, fake))
        self.assertEqual(self._untaps(fake), [])
        self.assertEqual(state["brew"]["brews"], ["a/b/foo"])
        self.assertIn("a/b", state["brew"]["taps"])

        del fake.formulae["user"]
        fake.calls.clear()
        self.assertTrue(self._run(config, state, fake))
        self.assertEqual(self._untaps(fake), ["a/b"])
        self.assertEqual(state["brew"]["brews"], ["c/d/foo"])
        self.assertEqual(state["brew"]["taps"], ["c/d"])

    def test_remove_phase_keeps_the_tap_of_a_move_the_install_phase_skipped(self):
        fake = FakeBrew(formulae={"a/b/foo": {}}, taps=["a/b"])
        state = _state(brews=["a/b/foo"], taps=["a/b"])
        config = {"brews": ["c/d/foo"], "taps": ["c/d"]}
        self._run(config, state, fake, phase=brew.REMOVE)
        self.assertEqual(self._untaps(fake), [])
        self.assertIn("a/b", state["brew"]["taps"])

    def test_failed_removal_keeps_its_tap(self):
        fake = FakeBrew(formulae={"a/b/bar": {}, "user": {"deps": ["a/b/bar"]}}, taps=["a/b"])
        state = _state(brews=["a/b/bar"], taps=["a/b"])
        self.assertFalse(self._run({"brews": []}, state, fake))
        self.assertEqual(self._untaps(fake), [])
        self.assertIn("a/b", state["brew"]["taps"])


class BrewLinkTest(unittest.TestCase):
    """A brews entry with `link` is linked when installed but not linked, e.g. a new
    Python major that came in as a dependency while the old one owned bin/python3."""

    def _fake(self, linked=False):
        return FakeBrew(
            formulae={"python@3": {"on_request": False, "aliases": ["python"], "linked": linked}},
            available={"absent": {}},
            link_info=True,
        )

    def _config(self, link=True, *more):
        return {"brews": [{"name": "python", "link": link}, *more]}

    def _run(self, config, fake, phase=None):
        names = [brew.entry_name(b) for b in config["brews"]]
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            return brew.install_brew_packages(config, _state(brews=names), phase=phase)

    def _links(self, fake):
        return [c[2:] for c in fake.calls if c[1] == "link"]

    def test_unlinked_alias_is_linked(self):
        fake = self._fake()
        self.assertTrue(self._run(self._config(), fake))
        self.assertEqual(self._links(fake), [["python"]])
        self.assertTrue(fake.formulae["python@3"]["linked"])

    def test_overwrite_mode_passes_overwrite(self):
        fake = self._fake()
        self.assertTrue(self._run(self._config("overwrite"), fake))
        self.assertEqual(self._links(fake), [["--overwrite", "python"]])

    def test_linked_and_missing_formulae_are_left_alone(self):
        fake = self._fake(linked=True)
        config = self._config(True, {"name": "absent", "link": True})
        self.assertTrue(self._run(config, fake))
        self.assertEqual(self._links(fake), [])

    def test_unknown_formula_fails_without_linking(self):
        fake = self._fake()
        self.assertFalse(self._run(self._config(True, {"name": "nope", "link": True}), fake))
        self.assertEqual(self._links(fake), [])

    def test_failed_link_fails_the_run(self):
        fake = self._fake()
        fake.fail.add("link")
        self.assertFalse(self._run(self._config(), fake))

    def test_keg_only_is_linked_with_force(self):
        fake = self._fake()
        fake.formulae["python@3"]["keg_only"] = True
        self.assertTrue(self._run(self._config(), fake))
        self.assertEqual(self._links(fake), [["--force", "python"]])

    def test_link_that_does_not_take_fails_the_run(self):
        fake = self._fake()
        fake.formulae["python@3"].update(keg_only=True, by_macos=True)
        self.assertFalse(self._run(self._config(), fake))

    def test_install_phase_does_not_link(self):
        fake = self._fake()
        self.assertTrue(self._run(self._config(), fake, phase=brew.INSTALL))
        self.assertEqual(self._links(fake), [])

    def test_links_after_dropped_old_version_is_removed(self):
        # The old major still owns bin/python3 until REMOVE uninstalls it; the new
        # one came in as a dependency of a tool that keeps it.
        fake = self._fake()
        fake.formulae["tool"] = {"deps": ["python@3"], "on_request": True, "aliases": []}
        fake.formulae["python@3"]["owns"] = "bin/python3"
        fake.formulae["python@3.12"] = {
            "deps": [],
            "on_request": True,
            "aliases": [],
            "owns": "bin/python3",
        }
        config = self._config()
        state = _state(brews=["python", "python@3.12"])
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", fake),
        ):
            self.assertTrue(brew.install_brew_packages(config, state, phase=brew.INSTALL))
            self.assertTrue(brew.install_brew_packages(config, state, phase=brew.REMOVE))
        self.assertNotIn("python@3.12", fake.formulae)
        self.assertEqual(self._links(fake), [["python"]])
        self.assertTrue(fake.formulae["python@3"]["linked"])

    def test_entries_without_link_are_not_checked(self):
        fake = self._fake()
        self.assertTrue(self._run({"brews": ["python"]}, fake))
        self.assertEqual(fake.calls, [])

    def test_diff_shows_pending_link(self):
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", self._fake()),
        ):
            self.assertEqual(
                brew.diff_brew(self._config(), _state(brews=["python"])),
                [("brews", ["    ~ link python (installed, not linked)"])],
            )

    def test_diff_link_check_error_is_listed_under_brews(self):
        config = self._config(True, {"name": "nope", "link": True})
        with (
            mock.patch.object(brew.sys, "platform", "darwin"),
            mock.patch.object(brew, "_brew_bin", return_value="/brew"),
            mock.patch.object(brew, "run_command", self._fake()),
        ):
            sections = dict(brew.diff_brew(config, _state(brews=["python", "nope"])))
        self.assertNotIn("cleanup", sections)
        self.assertTrue(sections["brews"][0].startswith("    ? cannot check links: brew info nope"))

    def test_link_must_be_true_or_overwrite_on_brews_only(self):
        for raw in (
            self._config(False),
            self._config("yes"),
            self._config(1),
            {"casks": [{"name": "app", "link": True}]},
        ):
            _, errors = brew.parse_brew(raw)
            self.assertTrue(errors, raw)
