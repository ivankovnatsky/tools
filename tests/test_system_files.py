import contextlib
import io
import os
import stat
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import cli, diff, fsutil, privilege
from tools.user import fetch, files, secrets_flow, templates
from tools.user import systemd as systemd_section

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop


def _write(path, content, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)


def _read(path):
    with open(path) as f:
        return f.read()


def _quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


class SystemFilesBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.config_dir = os.path.join(self.tmp, "config")
        self.etc = os.path.join(self.tmp, "etc")
        os.makedirs(self.etc)
        _write(os.path.join(self.config_dir, "etc/shells"), "/bin/sh\n")
        self.target = os.path.join(self.etc, "shells")
        self.entries = [{"source": "etc/shells", "target": self.target, "mode": "0644"}]
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.root_dirs = {self.etc}
        for patch in (
            mock.patch.object(privilege, "UNDER_SUDO", False),
            mock.patch.dict(os.environ, {"HOME": self.home}),
            mock.patch.object(files, "_user_mode", side_effect=self.user_mode),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def user_mode(self, path, st, inv):
        """The tmp dirs in root_dirs stand in for root-owned 0755 directories."""
        return 5 if path in self.root_dirs else privilege.user_mode(st, inv)

    def as_root(self, why=None):
        """Root's target check with the tmp dir standing in for a root-only /etc."""
        return mock.patch.object(files.privilege, "root_dir_error", return_value=why)


class ResolveTest(SystemFilesBase):
    def test_system_entries_resolve_only_for_root(self):
        user, errors = files._resolve_entries(self.entries, self.config_dir)
        self.assertEqual((user, errors), ([], []))
        root, errors = files._resolve_entries(self.entries, self.config_dir, system=True)
        self.assertEqual(errors, [])
        self.assertEqual([e.target for e in root], [self.target])
        self.assertEqual(root[0].mode, 0o644)

    def test_targets_under_home_are_user_files(self):
        for target in ("~/u", os.path.join(self.home, "u")):
            with self.subTest(target=target):
                entry = {"source": "etc/shells", "target": target}
                self.assertEqual(
                    files._resolve_entries([entry], self.config_dir, system=True), ([], [])
                )
                user, errors = files._resolve_entries([entry], self.config_dir)
                self.assertEqual(errors, [])
                self.assertEqual([e.target for e in user], [os.path.join(self.home, "u")])

    def test_user_writable_dir_outside_home_is_user_file(self):
        cache = os.path.join(self.tmp, "Data", ".opentofu", "plugin-cache")
        entry = {"target": cache, "directory": True}
        self.assertFalse(files.is_system_entry(entry))
        self.assertEqual(files._resolve_entries([entry], self.config_dir, system=True), ([], []))
        user, errors = files._resolve_entries([entry], self.config_dir)
        self.assertEqual(errors, [])
        self.assertEqual([e.target for e in user], [cache])

    def test_existing_directory_entry_is_classified_by_itself(self):
        self.root_dirs.add(self.tmp)
        for target in ("~", self.home):
            with self.subTest(target=target):
                entry = {"target": target, "directory": True, "mode": "0700"}
                self.assertFalse(files.is_system_entry(entry))
                user, errors = files._resolve_entries([entry], self.config_dir)
                self.assertEqual(errors, [])
                self.assertEqual([e.target for e in user], [self.home])
        self.assertTrue(
            files.is_system_entry({"target": os.path.join(self.tmp, "new"), "directory": True})
        )

    def test_nearest_existing_ancestor_decides(self):
        deep = {"source": "etc/shells", "target": os.path.join(self.etc, "a", "b", "c")}
        self.assertTrue(files.is_system_entry(deep))
        self.root_dirs = set()
        self.assertFalse(files.is_system_entry(self.entries[0]))

    def test_symlink_target_into_home_is_classified_by_its_directory(self):
        dotfile = os.path.join(self.home, "foo")
        _write(dotfile, "x\n")
        os.symlink(dotfile, self.target)
        self.assertTrue(files.is_system_entry(self.entries[0]))
        with mock.patch.object(files.privilege, "root_dir_error", return_value=None):
            self.assertIsNone(files.root_target_error(self.target))

    def test_root_refuses_the_home_path_and_its_ancestors(self):
        link = os.path.join(self.etc, "home-link")
        os.symlink(self.home, link)
        with (
            mock.patch.dict(os.environ, {"HOME": link}),
            mock.patch.object(files.privilege, "root_dir_error", return_value=None),
        ):
            for target in (link, self.home, self.tmp):
                with self.subTest(target=target):
                    self.assertIn("the user's home", files.root_target_error(target) or "")
            self.assertIsNone(files.root_target_error(self.target))

    def test_invalid_system_entries_are_errors_in_both_runs(self):
        source = {"source": "etc/shells"}
        bad = {
            "restartUnits": {**source, "target": self.target, "restartUnits": ["launchd:x"]},
            "onUpdate": {**source, "target": self.target, "onUpdate": "true"},
            "directory": {"target": os.path.join(self.etc, "d"), "directory": True},
        }
        for case, entry in bad.items():
            for system in (False, True):
                with self.subTest(case=case, system=system):
                    resolved, errors = files._resolve_entries([entry], self.config_dir, system)
                    self.assertEqual(resolved, [])
                    self.assertEqual(len(errors), 1, errors)
                    self.assertIn("a system entry takes only", errors[0])

    def test_system_key_is_an_error(self):
        for value in (True, False):
            entry = {**self.entries[0], "system": value}
            resolved, errors = files._resolve_entries([entry], self.config_dir, system=True)
            self.assertEqual(resolved, [])
            self.assertEqual(len(errors), 1)
            self.assertIn("`system` is not needed", errors[0])


def _lstat_as_root(path, *args, **kwargs):
    st = _real_lstat(path, *args, **kwargs)
    fields = list(st)
    fields[stat.ST_UID] = 0
    return os.stat_result(fields)


_real_lstat = os.lstat


class RootDeployTest(SystemFilesBase):
    def deploy(self, state, entries=None):
        with self.as_root():
            return _quiet(
                files.install_files,
                self.entries if entries is None else entries,
                self.config_dir,
                state,
                system=True,
            )

    def test_creates_and_tracks(self):
        state = {}
        ok, _ = self.deploy(state)
        self.assertTrue(ok)
        self.assertEqual(_read(self.target), "/bin/sh\n")
        self.assertEqual(os.stat(self.target).st_mode & 0o7777, 0o644)
        self.assertIn(self.target, state["files"])

    def test_symlink_is_overwritten_not_followed(self):
        store = os.path.join(self.tmp, "store-shells")
        _write(store, "/old/shell\n", 0o444)
        os.symlink(store, self.target)
        state = {}
        ok, out = self.deploy(state)
        self.assertTrue(ok, out)
        self.assertFalse(os.path.islink(self.target))
        self.assertEqual(_read(self.target), "/bin/sh\n")
        self.assertFalse(os.path.lexists(self.target + ".tools"))
        self.assertEqual(_read(store), "/old/shell\n")

    def test_symlink_is_moved_aside_once_with_backup(self):
        store = os.path.join(self.tmp, "store-shells")
        _write(store, "/old/shell\n", 0o444)
        os.symlink(store, self.target)
        state = {}
        entries = [{**self.entries[0], "backup": True}]
        ok, out = self.deploy(state, entries)
        self.assertTrue(ok, out)
        self.assertFalse(os.path.islink(self.target))
        self.assertEqual(_read(self.target), "/bin/sh\n")
        self.assertEqual(os.readlink(self.target + ".tools"), store)
        self.assertEqual(_read(store), "/old/shell\n")

        _write(self.target, "hand edit\n")
        ok, out = self.deploy(state, entries)
        self.assertFalse(ok)
        self.assertIn("earlier backup", out)
        self.assertEqual(_read(self.target), "hand edit\n")

    def test_once_leaves_existing_target(self):
        _write(self.target, "/usr/bin/fish\n")
        state = {}
        ok, out = self.deploy(state, [{**self.entries[0], "once": True}])
        self.assertTrue(ok, out)
        self.assertEqual(_read(self.target), "/usr/bin/fish\n")
        self.assertNotIn(self.target, state.get("files", {}))

    def test_once_never_adopts_a_file_root_does_not_own(self):
        _write(self.target, "/bin/sh\n")
        state = {}
        ok, out = self.deploy(state, [{**self.entries[0], "once": True}])
        self.assertTrue(ok, out)
        self.assertNotIn(self.target, state.get("files", {}))
        ok, out = self.deploy(state, [])
        self.assertTrue(ok, out)
        self.assertEqual(_read(self.target), "/bin/sh\n")

    def test_once_adopts_matching_file_owned_by_root(self):
        _write(self.target, "/bin/sh\n")
        state = {}
        with mock.patch.object(files.os, "lstat", wraps=_lstat_as_root):
            ok, out = self.deploy(state, [{**self.entries[0], "once": True}])
        self.assertTrue(ok, out)
        self.assertIn(self.target, state["files"])

    def test_same_content_not_owned_by_root_is_replaced(self):
        _write(self.target, "/bin/sh\n")
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, {}, system=True)
        self.assertEqual(len(rows), 1)
        self.assertIn(f"~ replace {self.target} (not owned by uid 0;", rows[0])
        state = {}
        ok, out = self.deploy(state)
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(self.target + ".tools"))
        self.assertIn(self.target, state["files"])

    def test_same_content_owned_by_root_is_unchanged(self):
        _write(self.target, "/bin/sh\n")
        with self.as_root(), mock.patch.object(files, "_uid", return_value=0):
            rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, {}, system=True)
            ok, _ = _quiet(files.install_files, self.entries, self.config_dir, {}, system=True)
        self.assertEqual(rows, [])
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(self.target + ".tools"))

    def test_user_run_ignores_ownership(self):
        target = os.path.join(self.home, "u.conf")
        _write(target, "/bin/sh\n")
        entry = {"source": "etc/shells", "target": target, "mode": "0644"}
        rows, _ = _quiet(diff._diff_files, [entry], self.config_dir, {})
        self.assertEqual(rows, [])

    def test_dropped_entry_is_removed(self):
        state = {}
        self.deploy(state)
        ok, _ = self.deploy(state, entries=[])
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(state["files"], {})

    def test_unsafe_directory_is_refused(self):
        state = {}
        ok, out = _quiet(files.install_files, self.entries, self.config_dir, state, system=True)
        self.assertFalse(ok)
        self.assertIn("not root-only", out)
        self.assertFalse(os.path.exists(self.target))

    def test_user_entries_are_left_alone(self):
        user_target = os.path.join(self.home, "user.conf")
        entries = self.entries + [{"source": "etc/shells", "target": user_target}]
        state = {}
        ok, _ = self.deploy(state, entries)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(user_target))
        self.assertEqual(list(state["files"]), [self.target])


class RootHookTest(SystemFilesBase):
    """onChange on a system entry runs as root, after root writes the file."""

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "hooks.log")
        _write(os.path.join(self.config_dir, "etc/locale.gen"), "en_US.UTF-8 UTF-8\n")
        self.locale = os.path.join(self.etc, "locale.gen")
        self.entries = [
            {"source": "etc/locale.gen", "target": self.locale, "onChange": self.hook("gen")},
            {**self.entries[0], "onChange": self.hook("shells")},
        ]

    def hook(self, name):
        return f"echo {name} >> {self.log}"

    def ran(self):
        return _read(self.log).split() if os.path.exists(self.log) else []

    def deploy(self, state, entries=None, system=True):
        # Files the test writes count as root's, so an unchanged file stays unchanged.
        with self.as_root(), mock.patch.object(files, "_uid", return_value=0):
            return _quiet(
                files.install_files,
                self.entries if entries is None else entries,
                self.config_dir,
                state,
                system=system,
            )

    def test_runs_after_write_in_entry_order_once(self):
        self.assertEqual(files._resolve_entries(self.entries, self.config_dir, True)[1], [])
        state = {}
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, state, system=True)
        self.assertIn(f"  ~ run onChange: {self.hook('gen')}", rows)
        self.assertEqual(self.ran(), [])
        ok, out = self.deploy(state)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen", "shells"])
        ok, out = self.deploy(state)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen", "shells"])
        _write(os.path.join(self.config_dir, "etc/locale.gen"), "uk_UA.UTF-8 UTF-8\n")
        self.deploy(state)
        self.assertEqual(self.ran(), ["gen", "shells", "gen"])

    def test_user_run_never_runs_system_hooks(self):
        state = {}
        ok, out = self.deploy(state, system=False)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), [])
        rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, state)
        self.assertFalse(any("run onChange" in r for r in rows), rows)

    def test_failed_hook_is_retried_by_root(self):
        flag = os.path.join(self.tmp, "flag")
        hook = f"if [ -e {flag} ]; then {self.hook('gen')}; else touch {flag}; exit 3; fi"
        entries = [{**self.entries[0], "onChange": hook}]
        state = {}
        ok, out = self.deploy(state, entries)
        self.assertFalse(ok)
        self.assertIn("onChange failed (exit 3)", out)
        self.assertEqual(_read(self.locale), "en_US.UTF-8 UTF-8\n")
        self.assertEqual(state["onChange"], {"files": {hook: [self.locale]}})
        ok, out = self.deploy(state, entries)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen"])
        self.assertNotIn("onChange", state)

    def test_root_does_not_retry_a_command_only_user_entries_declare(self):
        user_target = os.path.join(self.home, "u.conf")
        cmd = self.hook("user")
        entries = [{"source": "etc/shells", "target": user_target, "onChange": cmd}]
        state = {"onChange": {"files": {cmd: [self.target]}}}
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, entries, self.config_dir, state, system=True)
        self.assertEqual(rows, [])
        ok, out = self.deploy(state, entries)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), [])
        self.assertNotIn("onChange", state)

    def test_root_retry_owes_no_restarts_of_user_entries(self):
        cmd = self.hook("gen")
        user_target = os.path.join(self.home, "u.conf")
        entries = self.entries[:1] + [
            {
                "source": "etc/shells",
                "target": user_target,
                "onChange": cmd,
                "restartUnits": ["launchd:org.example.user"],
            }
        ]
        _write(self.locale, "en_US.UTF-8 UTF-8\n")
        state = {
            "files": {},
            "onChange": {"files": {cmd: [self.locale]}},
        }
        with self.as_root(), mock.patch.object(files, "_uid", return_value=0):
            rows, _ = _quiet(diff._diff_files, entries, self.config_dir, state, system=True)
        self.assertIn(f"  ~ run onChange: {cmd}", rows)
        self.assertFalse(any("notify" in r for r in rows), rows)
        ok, out = self.deploy(state, entries)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen"])
        self.assertEqual(secrets_flow.pending_restarts(state), {})

    def test_user_run_does_not_retry_a_command_only_system_entries_declare(self):
        cmd = self.hook("gen")
        state = {"onChange": {"files": {cmd: ["(earlier deploy)"]}}}
        ok, out = self.deploy(state, system=False)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), [])
        self.assertNotIn("onChange", state)


class DeferredHookTest(RootHookTest):
    """Root's run defers its hooks; they are owed in state until they run."""

    def deploy_deferred(self, state):
        later = []
        with self.as_root(), mock.patch.object(files, "_uid", return_value=0):
            ok, out = _quiet(
                files.install_files, self.entries, self.config_dir, state, system=True, defer=later
            )
        return ok, out, later

    def test_hooks_wait_for_the_caller_and_stay_owed(self):
        state = {}
        ok, out, later = self.deploy_deferred(state)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), [])
        self.assertEqual(
            state["onChange"],
            {"files": {self.hook("gen"): [self.locale], self.hook("shells"): [self.target]}},
        )
        self.assertEqual(len(later), 1)
        ok, out = _quiet(later[0])
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen", "shells"])
        self.assertNotIn("onChange", state)

    def test_owed_hooks_run_on_the_next_deploy_when_the_first_never_ran_them(self):
        state = {}
        self.deploy_deferred(state)
        ok, out, later = self.deploy_deferred(state)
        self.assertTrue(ok, out)
        _quiet(later[0])
        self.assertEqual(self.ran(), ["gen", "shells"])
        self.assertNotIn("onChange", state)

    def test_a_fresh_hook_owes_no_restarts_of_a_rejected_entry_sharing_it(self):
        cmd = self.hook("gen")
        self.entries[1].update(onChange=cmd, restartUnits=["launchd:org.example.shells"])
        state = {}
        ok, out, later = self.deploy_deferred(state)
        self.assertFalse(ok)
        self.assertIn("not ['restartUnits']", out)
        ok, out = _quiet(later[0])
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["gen"])
        self.assertEqual(secrets_flow.pending_restarts(state), {})


class CheckTest(SystemFilesBase):
    """check: runs against a temp copy of the new content before the target is replaced."""

    def setUp(self):
        super().setUp()
        self.target = os.path.join(self.home, "app.conf")
        self.log = os.path.join(self.tmp, "check.log")
        self.ran = os.path.join(self.tmp, "ran")
        _write(os.path.join(self.config_dir, "app.conf"), "good\n")

    def entry(self, check, **extra):
        return {"source": "app.conf", "target": self.target, "check": check, **extra}

    def deploy(self, entries, state):
        return _quiet(files.install_files, entries, self.config_dir, state)

    def test_passing_check_sees_the_new_content_then_writes(self):
        check = f"grep -q good %s && basename %s >> {self.log} && cp %s {self.log}.copy"
        state = {}
        rows, _ = _quiet(diff._diff_files, [self.entry(check)], self.config_dir, state)
        self.assertIn(f"    check first: {check}", rows)
        self.assertFalse(os.path.exists(self.log))
        ok, out = self.deploy([self.entry(check)], state)
        self.assertTrue(ok, out)
        self.assertEqual(_read(self.target), "good\n")
        self.assertEqual(_read(self.log), "app.conf\n")
        self.assertEqual(_read(self.log + ".copy"), "good\n")

    def test_failing_check_keeps_the_old_file_and_skips_on_change(self):
        _write(self.target, "old\n")
        entry = self.entry("grep -q nope %s", onChange=f"touch {self.ran}")
        state = {"files": {self.target: files._record(self.target, "x")}}
        ok, out = self.deploy([entry], state)
        self.assertFalse(ok)
        self.assertIn("check failed (exit 1)", out)
        self.assertEqual(_read(self.target), "old\n")
        self.assertFalse(os.path.exists(self.target + ".tools"))
        self.assertFalse(os.path.exists(self.ran))
        self.assertNotIn("onChange", state)

    def test_failing_check_never_creates_the_target(self):
        ok, out = self.deploy([self.entry("false %s")], {})
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.target))

    def test_no_check_when_unchanged_or_chmod_only(self):
        state = {}
        self.assertTrue(self.deploy([self.entry("true %s")], state)[0])
        check = f"echo ran >> {self.log}; true %s"
        self.assertTrue(self.deploy([self.entry(check)], state)[0])
        self.assertTrue(self.deploy([self.entry(check, mode="0600")], state)[0])
        self.assertFalse(os.path.exists(self.log))

    def test_temp_copy_is_removed(self):
        check = f"echo %s > {self.log}"
        self.assertTrue(self.deploy([self.entry(check)], {})[0])
        path = _read(self.log).strip()
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.dirname(path)))

    def test_check_leftovers_and_unwritable_tmpdir_fail_only_the_entry(self):
        check = f"touch %s.swp && echo %s > {self.log}"
        self.assertTrue(self.deploy([self.entry(check)], {})[0])
        self.assertFalse(os.path.exists(os.path.dirname(_read(self.log).strip())))
        os.remove(self.target)
        with mock.patch.object(files.tempfile, "mkdtemp", side_effect=PermissionError("ro")):
            ok, out = self.deploy([self.entry("true %s")], {})
        self.assertFalse(ok)
        self.assertIn("check failed (ro)", out)
        self.assertFalse(os.path.exists(self.target))

    def test_invalid_check_is_a_config_error(self):
        bad = [
            self.entry("sshd -t"),
            self.entry(""),
            {"target": os.path.join(self.home, "d"), "directory": True, "check": "true %s"},
            {"dir": "tree", "check": "true %s"},
        ]
        os.makedirs(os.path.join(self.config_dir, "tree"), exist_ok=True)
        for entry in bad:
            with self.subTest(entry=entry):
                resolved, errors = files._resolve_entries([entry], self.config_dir)
                self.assertEqual(resolved, [])
                self.assertEqual(len(errors), 1, errors)

    def test_system_entry_takes_check(self):
        target = os.path.join(self.etc, "shells")
        entry = {"source": "etc/shells", "target": target, "check": "grep -q sh %s"}
        resolved, errors = files._resolve_entries([entry], self.config_dir, system=True)
        self.assertEqual(errors, [])
        self.assertEqual(resolved[0].check, "grep -q sh %s")
        with self.as_root():
            ok, out = _quiet(files.install_files, [entry], self.config_dir, {}, system=True)
        self.assertTrue(ok, out)
        self.assertEqual(_read(target), "/bin/sh\n")


class RootOrderTest(unittest.TestCase):
    """privilege.ROOT_SECTIONS is the one place the root phase order lives."""

    def test_deploy_runs_sections_in_root_sections_order(self):
        names = {
            "pacman": "install_pacman",
            "files": "install_files",
            "nix": "install_nix",
            "users": "install_users",
            "settingsctl": "install_settingsctl",
            "launchd": "install_launchd",
            "defaults": "install_defaults",
        }
        self.assertEqual(
            set(names) | {"aur", "systemd", "sops", "templates"}, set(privilege.ROOT_SECTIONS)
        )
        seen = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(secrets_flow, "has_system_work", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    secrets_flow,
                    "deploy_system",
                    # One run covers both sections.
                    side_effect=lambda *a, **k: seen.extend(["sops", "templates"]) or True,
                )
            )
            for has in (
                "pacman_has_work",
                "files_has_system_work",
                "nix_has_work",
                "users_has_work",
                "settingsctl_has_root_work",
                "launchd_has_work",
                "defaults_has_work",
            ):
                stack.enter_context(mock.patch.object(cli, has, return_value=True))
            for section, fn in names.items():
                stack.enter_context(
                    mock.patch.object(
                        cli, fn, side_effect=lambda *a, _s=section, **k: seen.append(_s) or True
                    )
                )
            stack.enter_context(mock.patch.object(systemd_section, "has_work", return_value=True))
            stack.enter_context(
                mock.patch.object(
                    systemd_section,
                    "install_systemd",
                    side_effect=lambda *a, **k: seen.append("systemd") or True,
                )
            )
            stack.enter_context(mock.patch.object(cli.aur_section, "has_work", return_value=True))
            stack.enter_context(
                mock.patch.object(
                    cli.aur_section,
                    "install_aur",
                    side_effect=lambda *a, **k: seen.append("aur") or True,
                )
            )
            ok = cli._run_root_sections({}, "/tmp", {}, set(privilege.ROOT_SECTIONS))
        self.assertTrue(ok)
        self.assertEqual(seen, list(privilege.ROOT_SECTIONS))

    def test_root_file_hooks_run_before_the_first_service(self):
        seen = []

        def files_run(*a, defer=None, **k):
            seen.append("files")
            defer.append(lambda: seen.append("hooks") or True)
            return True

        others = {
            "install_pacman": "pacman",
            "install_nix": "nix",
            "install_users": "users",
            "install_settingsctl": "settingsctl",
            "install_launchd": "launchd",
            "install_defaults": "defaults",
        }
        with contextlib.ExitStack() as stack:
            for has in (
                "pacman_has_work",
                "files_has_system_work",
                "nix_has_work",
                "users_has_work",
                "settingsctl_has_root_work",
                "launchd_has_work",
                "defaults_has_work",
            ):
                stack.enter_context(mock.patch.object(cli, has, return_value=True))
            stack.enter_context(mock.patch.object(cli, "install_files", side_effect=files_run))
            for fn, section in others.items():
                stack.enter_context(
                    mock.patch.object(
                        cli, fn, side_effect=lambda *a, _s=section, **k: seen.append(_s) or True
                    )
                )
            stack.enter_context(mock.patch.object(systemd_section, "has_work", return_value=True))
            stack.enter_context(
                mock.patch.object(
                    systemd_section,
                    "install_systemd",
                    side_effect=lambda *a, **k: seen.append("systemd") or True,
                )
            )
            ok = cli._run_root_sections({}, "/tmp", {}, set(privilege.ROOT_SECTIONS))
        self.assertTrue(ok)
        self.assertEqual(
            seen,
            [
                "pacman",
                "files",
                "users",
                "nix",
                "settingsctl",
                "hooks",
                "launchd",
                "systemd",
                "defaults",
            ],
        )

    def test_root_file_hooks_run_at_the_end_without_services(self):
        seen = []

        def files_run(*a, defer=None, **k):
            seen.append("files")
            defer.append(lambda: seen.append("hooks") or False)
            return True

        with (
            mock.patch.object(cli, "files_has_system_work", return_value=True),
            mock.patch.object(cli, "users_has_work", return_value=True),
            mock.patch.object(cli, "install_files", side_effect=files_run),
            mock.patch.object(
                cli, "install_users", side_effect=lambda *a, **k: seen.append("users") or True
            ),
        ):
            ok = cli._run_root_sections({}, "/tmp", {}, {"files", "users"})
        self.assertFalse(ok)
        self.assertEqual(seen, ["files", "users", "hooks"])

    def test_diff_lists_sections_in_root_sections_order(self):
        names = {
            "pacman": "diff_pacman",
            "files": "_diff_files",
            "nix": "diff_nix",
            "users": "diff_users",
            "settingsctl": "diff_settingsctl",
            "launchd": "diff_launchd",
            "defaults": "diff_defaults",
        }
        with contextlib.ExitStack() as stack:
            for has in (
                "pacman_has_work",
                "files_has_system_work",
                "nix_has_work",
                "users_has_work",
                "settingsctl_has_root_work",
                "launchd_has_work",
                "defaults_has_work",
            ):
                stack.enter_context(mock.patch.object(diff, has, return_value=True))
            for section, fn in names.items():
                stack.enter_context(mock.patch.object(diff, fn, return_value=[f"  ~ {section}"]))
            stack.enter_context(mock.patch.object(systemd_section, "has_work", return_value=True))
            stack.enter_context(
                mock.patch.object(systemd_section, "diff_systemd", return_value=["  ~ systemd"])
            )
            stack.enter_context(mock.patch.object(diff.aur_section, "has_work", return_value=True))
            stack.enter_context(
                mock.patch.object(diff.aur_section, "diff_aur", return_value=["  ~ aur"])
            )
            stack.enter_context(
                mock.patch.object(secrets_flow, "has_system_work", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    secrets_flow,
                    "diff_system",
                    return_value=[("sops", ["  ~ sops"]), ("templates", ["  ~ templates"])],
                )
            )
            sections = diff._root_sections({}, "/tmp", privilege.ROOT_SECTIONS, {})
        self.assertEqual([name for name, _ in sections], list(privilege.ROOT_SECTIONS))


class UserRunTest(SystemFilesBase):
    def test_deploy_leaves_system_files_and_notes_sudo(self):
        state = {}
        ok, out = _quiet(files.install_files, self.entries, self.config_dir, state)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(state["files"], {})
        self.assertIn(f"1 system file(s) differ ({self.target})", out)
        self.assertIn("run sudo tools deploy --scope files", out)

    def test_no_note_when_in_sync_or_under_sudo(self):
        _write(self.target, "/bin/sh\n")
        with mock.patch.object(files, "_uid", return_value=0):
            _, out = _quiet(files.install_files, self.entries, self.config_dir, {})
        self.assertNotIn("system file", out)
        _, out = _quiet(files.install_files, self.entries, self.config_dir, {})
        self.assertIn("1 system file(s) differ", out)
        os.remove(self.target)
        with mock.patch.object(privilege, "UNDER_SUDO", True):
            _, out = _quiet(files.install_files, self.entries, self.config_dir, {})
        self.assertNotIn("system file", out)

    def test_unreadable_system_file_is_noted_as_unchecked(self):
        _write(self.target, "/bin/sh\n", 0)
        if os.access(self.target, os.R_OK):
            self.skipTest("running as root")
        _, out = _quiet(files.install_files, self.entries, self.config_dir, {})
        self.assertNotIn("differ", out)
        self.assertIn(f"cannot check 1 system file(s) ({self.target})", out)

    def test_unsearchable_system_dir_is_noted_as_unchecked(self):
        locked = os.path.join(self.tmp, "locked")
        os.makedirs(locked, 0o000)
        self.addCleanup(os.chmod, locked, 0o755)
        if os.access(locked, os.X_OK):
            self.skipTest("running as root")
        self.root_dirs.add(locked)
        entries = [{"source": "etc/shells", "target": os.path.join(locked, "f")}]
        _, out = _quiet(files.install_files, entries, self.config_dir, {})
        self.assertNotIn("differ", out)
        self.assertIn("cannot check 1 system file(s)", out)

    def test_diff_shows_no_rows_only_the_note(self):
        rows, out = _quiet(diff._diff_files, self.entries, self.config_dir, {})
        self.assertEqual(rows, [])
        self.assertIn("system file(s) differ", out)


class RootDiffTest(SystemFilesBase):
    def test_root_diff_rows(self):
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, {}, system=True)
        self.assertEqual(rows, [f"  + create {self.target}"])
        os.symlink("/nonexistent", self.target)
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, {}, system=True)
        self.assertEqual(len(rows), 1)
        self.assertIn(f"~ replace {self.target} (a symlink; overwritten", rows[0])

    def test_root_diff_flags_unsafe_dir(self):
        rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, {}, system=True)
        self.assertEqual(len(rows), 1)
        self.assertIn("! refusing", rows[0])

    def test_show_diff_as_root_includes_files(self):
        config = {"files": self.entries, "stateFile": os.path.join(self.tmp, "state.json")}
        with self.as_root():
            clean, out = _quiet(diff.show_diff, config, self.config_dir, (), root=True)
        self.assertFalse(clean)
        self.assertIn(f"+ create {self.target}", out)


class OtherRunRecordTest(SystemFilesBase):
    """A record left in one run's state for a target the other run now deploys."""

    def record(self, target):
        _write(target, "/bin/sh\n")
        return {"files": {target: files._record(target, files._file_hash(target))}}

    def test_user_run_keeps_a_target_now_deployed_by_root(self):
        state = self.record(self.target)
        rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, state)
        self.assertEqual(rows, [])
        ok, out = _quiet(files.install_files, self.entries, self.config_dir, state)
        self.assertTrue(ok, out)
        self.assertTrue(os.path.exists(self.target))
        self.assertIn(self.target, state["files"])

    def test_root_run_keeps_a_target_now_deployed_by_the_user(self):
        target = os.path.join(self.tmp, "data", "user.conf")
        state = self.record(target)
        entries = [{"source": "etc/shells", "target": target}]
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, entries, self.config_dir, state, system=True)
            ok, out = _quiet(files.install_files, entries, self.config_dir, state, system=True)
        self.assertEqual(rows, [])
        self.assertTrue(ok, out)
        self.assertTrue(os.path.exists(target))
        self.assertIn(target, state["files"])


class UnmountedVolumeTest(SystemFilesBase):
    """A target on /Volumes/<name> while that volume is not mounted."""

    def setUp(self):
        super().setUp()
        self.volumes = os.path.join(self.tmp, "Volumes")
        os.makedirs(self.volumes)
        self.root_dirs.add(self.volumes)
        patch = mock.patch.object(fsutil, "VOLUMES_ROOT", self.volumes)
        patch.start()
        self.addCleanup(patch.stop)
        self.target = os.path.join(self.volumes, "Storage", "caddy", "build.env")
        self.ran = os.path.join(self.tmp, "ran")
        self.entries = [
            {"source": "etc/shells", "target": self.target, "onChange": f"touch {self.ran}"}
        ]
        self.record = {"files": {self.target: {"hash": "h"}}}

    def test_never_a_system_entry(self):
        self.assertFalse(files.is_system_entry(self.entries[0]))

    def test_empty_target_is_a_config_error_not_a_crash(self):
        entries = [{"source": "etc/shells", "target": ""}]
        for system in (False, True):
            with self.subTest(system=system), self.as_root():
                self.assertEqual(files._own_entries(entries, system), [] if system else entries)
                ok, out = _quiet(files.install_files, entries, self.config_dir, {}, system=system)
                self.assertEqual(ok, system, out)

    def test_user_run_skips_and_keeps_the_record(self):
        rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, self.record)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith(f"  = skip {self.target} (volume not mounted"), rows)
        ok, out = _quiet(files.install_files, self.entries, self.config_dir, self.record)
        self.assertTrue(ok, out)
        self.assertIn("volume not mounted", out)
        self.assertFalse(os.path.exists(os.path.join(self.volumes, "Storage")))
        self.assertFalse(os.path.exists(self.ran))
        self.assertEqual(self.record["files"], {self.target: {"hash": "h"}})

    def test_root_run_writes_nothing_and_keeps_the_record(self):
        with self.as_root():
            ok, out = _quiet(
                files.install_files, self.entries, self.config_dir, self.record, system=True
            )
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(os.path.join(self.volumes, "Storage")))
        self.assertFalse(os.path.exists(self.ran))
        self.assertIn(self.target, self.record["files"])

    def test_undeclared_records_are_kept_not_forgotten(self):
        for system in (False, True):
            state = {"files": {self.target: {"hash": "h"}}}
            with self.as_root():
                ok, out = _quiet(files.install_files, [], self.config_dir, state, system=system)
            self.assertTrue(ok, out)
            self.assertIn("volume not mounted", out)
            self.assertIn(self.target, state["files"])
        p = fetch.plan({}, {self.target: {"hash": "h"}})
        self.assertEqual(p.forget, [])
        self.assertEqual(p.keep[0][0], self.target)
        p = templates.plan([], [], {self.target: {}}, None)
        self.assertEqual(p.forget, [])
        self.assertEqual(p.keep[0][0], self.target)

    def test_declared_fetch_and_template_write_nothing(self):
        state = {"fetch": {self.target: {"hash": "h"}}}
        raw = {self.target: "https://example.com/f"}
        rows = fetch.diff_fetch(raw, state)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith("  = skip "), rows)
        opener = mock.Mock(side_effect=AssertionError("downloaded"))
        ok, out = _quiet(fetch.install_fetch, raw, state, None, False, opener)
        self.assertTrue(ok, out)
        self.assertIn("volume not mounted", out)
        self.assertEqual(state["fetch"], {self.target: {"hash": "h"}})

        t = templates.Template("t", self.target, "json", {"a": 1})
        installed = {self.target: {"name": "t"}}
        p = templates.plan([t], [], installed, None)
        self.assertEqual([c.action for c in p.changes], ["skip"])
        self.assertEqual(p.remove, [])
        res, out = _quiet(templates.apply, p, installed)
        self.assertTrue(res.success, out)
        self.assertIn("volume not mounted", out)
        self.assertEqual(installed, {self.target: {"name": "t"}})
        self.assertFalse(os.path.exists(os.path.join(self.volumes, "Storage")))

    def test_pending_on_change_is_held(self):
        cmd = f"touch {self.ran}"
        self.record["onChange"] = {"files": {cmd: [self.target]}}
        ok, out = _quiet(files.install_files, self.entries, self.config_dir, self.record)
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(self.ran))
        self.assertEqual(self.record["onChange"], {"files": {cmd: [self.target]}})

        rows, _ = _quiet(diff._diff_files, self.entries, self.config_dir, self.record)
        self.assertFalse(any("run onChange" in r for r in rows), rows)

        raw = {"t": {"path": self.target, "content": {}, "onChange": cmd}}
        state = {"onChange": {"templates": {cmd: [self.target]}}}
        self.assertTrue(_quiet(secrets_flow.run_template_hooks, raw, state)[0])
        self.assertFalse(os.path.exists(self.ran))
        self.assertEqual(state["onChange"], {"templates": {cmd: [self.target]}})

    def test_root_holds_a_pending_hook_while_unmounted(self):
        cmd = f"touch {self.ran}"
        self.record["onChange"] = {"files": {cmd: [self.target]}}
        with self.as_root():
            ok, out = _quiet(
                files.install_files, self.entries, self.config_dir, self.record, system=True
            )
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(self.ran))
        self.assertEqual(self.record["onChange"], {"files": {cmd: [self.target]}})

    def test_diff_keeps_undeclared_record_under_a_stub_dir(self):
        stub = os.path.dirname(self.target)
        os.makedirs(stub)
        _write(self.target, "x\n")
        rows, _ = _quiet(diff._diff_files, [], self.config_dir, self.record)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith(f"  ~ keep {self.target} (volume not mounted"), rows)

    def test_mounted_volume_is_deployed(self):
        storage = os.path.join(self.volumes, "Storage")
        os.makedirs(storage)
        with mock.patch("os.path.ismount", side_effect=lambda p: p == storage):
            ok, out = _quiet(files.install_files, self.entries, self.config_dir, {})
        self.assertTrue(ok, out)
        self.assertEqual(_read(self.target), "/bin/sh\n")


class ForgedRootRecordTest(SystemFilesBase):
    def test_hashless_record_is_forgotten_not_removed(self):
        _write(self.target, "precious\n")
        state = {"files": {self.target: {}}}
        with self.as_root():
            ok, out = _quiet(files.install_files, [], self.config_dir, state, system=True)
        self.assertTrue(ok, out)
        self.assertEqual(_read(self.target), "precious\n")
        self.assertEqual(state["files"], {})

    def test_hashless_record_is_previewed_as_released(self):
        _write(self.target, "precious\n")
        state = {"files": {self.target: {}}}
        with self.as_root():
            rows, _ = _quiet(diff._diff_files, [], self.config_dir, state, system=True)
        self.assertEqual(rows, [f"  ~ release {self.target} (no recorded hash; left in place)"])


class ClassifyOnceTest(unittest.TestCase):
    def test_chmod_by_a_directory_entry_does_not_drop_a_file_inside(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = os.path.join(tmp.name, "cfg")
        _write(os.path.join(cfg, "s"), "x\n")
        d = os.path.join(os.path.realpath(tmp.name), "D")
        f = os.path.join(d, "f")
        entries = [{"target": d, "directory": True, "mode": "0755"}, {"source": "s", "target": f}]
        state = {}
        ok, out = _quiet(files.install_files, entries, cfg, state)
        self.assertTrue(ok, out)
        self.assertIn(f, state["files"])
        os.chmod(d, 0o555)
        for run in (diff._diff_files, files.install_files):
            with self.subTest(run=run.__name__):
                result, out = _quiet(run, entries, cfg, state)
                self.assertNotIn("remove", str(result) + out)
                self.assertTrue(os.path.exists(f))
                self.assertIn(f, state["files"])


class DirectoryModeTest(unittest.TestCase):
    def test_own_read_only_directory_stays_a_user_entry(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = os.path.join(os.path.realpath(tmp.name), "ro")
        self.addCleanup(lambda: os.path.isdir(d) and os.chmod(d, 0o755))
        entries = [{"target": d, "directory": True, "mode": "0555"}]
        state = {}
        for run in (1, 2):
            with self.subTest(run=run):
                ok, out = _quiet(files.install_files, entries, tmp.name, state)
                self.assertTrue(ok, out)
                self.assertFalse(files.is_system_entry(entries[0]))
                self.assertEqual(os.stat(d).st_mode & 0o777, 0o555)
                self.assertIn(d, state["files"])


class DecisionDirTest(unittest.TestCase):
    """A root-owned 0700 dir holding a user-owned dir: root can look inside, the user
    cannot, yet both stop at the same directory."""

    USER = privilege.Invoker(True, 501, "/Users/u", "u", gid=20)
    TREE = {
        "/": (0, 0o40755),
        "/r": (0, 0o40700),
        "/r/u": (501, 0o40755),
        "/r/u/f": (501, 0o100644),
    }

    def lstat_as(self, root):
        def lstat(path):
            parent = os.path.dirname(path)
            if not root and path != "/" and parent == "/r":
                raise PermissionError(path)
            if path not in self.TREE:
                raise FileNotFoundError(path)
            uid, mode = self.TREE[path]
            return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

        return lstat

    def test_root_and_user_reach_the_same_directory(self):
        with mock.patch.object(privilege.pwd, "getpwuid", side_effect=KeyError):
            for directory, target in ((False, "/r/u/f"), (True, "/r/u")):
                got = {
                    root: files._decision_dir(target, directory, self.USER, self.lstat_as(root))
                    for root in (True, False)
                }
                self.assertEqual(got[True][0], "/r")
                self.assertEqual(got[True][0], got[False][0])
                self.assertEqual(got[True][2], got[False][2])
                self.assertFalse(got[True][2])


class UserModeWriteBitTest(unittest.TestCase):
    def check(self, uid, gid, mode):
        inv = privilege.Invoker(True, os.getuid(), "/home/u", None)
        st = os.stat_result((mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))
        return bool(privilege.user_mode(st, inv) & 2)

    def test_mode_bits_for_the_invoking_user(self):
        me, my_gid = os.getuid(), os.getgid()
        self.assertTrue(self.check(me, 0, 0o40755))
        self.assertFalse(self.check(me, 0, 0o40555))
        self.assertTrue(self.check(0, my_gid, 0o40775))
        self.assertFalse(self.check(0, my_gid, 0o40755))
        self.assertTrue(self.check(0, 0, 0o41777))
        self.assertFalse(self.check(0, 0, 0o40755))

    def test_uid_without_passwd_entry_uses_its_groups(self):
        inv = privilege.Invoker(False, os.getuid(), "/home/u", None, gid=4242)
        with mock.patch.object(privilege.pwd, "getpwuid", side_effect=KeyError):
            for gid, mode, want in ((4242, 0o40775, True), (1, 0o40775, False)):
                st = os.stat_result((mode, 0, 0, 1, 0, gid, 0, 0, 0, 0))
                self.assertEqual(bool(privilege.user_mode(st, inv) & 2), want)


class RootSectionsTest(SystemFilesBase):
    def test_root_run_deploys_system_files_into_root_state(self):
        state = {}
        with self.as_root():
            ok, _ = _quiet(
                cli._run_root_sections, {"files": self.entries}, self.config_dir, state, {"files"}
            )
        self.assertTrue(ok)
        self.assertIn(self.target, state["files"])

    def test_root_run_skips_files_without_system_work(self):
        user_only = [{"source": "etc/shells", "target": os.path.join(self.home, "u")}]
        with mock.patch.object(cli, "install_files") as install:
            cli._run_root_sections({"files": user_only}, self.config_dir, {}, {"files"})
        install.assert_not_called()
        with mock.patch.object(cli, "install_files", return_value=True) as install:
            cli._run_root_sections({}, self.config_dir, {"files": {self.target: {}}}, {"files"})
        install.assert_called_once()
        self.assertTrue(install.call_args.kwargs["system"])

    def test_files_is_a_root_section(self):
        self.assertIn("files", cli._system_scope(()))
        self.assertEqual(cli._system_scope(("files", "brew")), ("files",))


class IgnoreOwnershipVolumeTest(unittest.TestCase):
    """Root sees uid 99 (_unknown) on a noowners volume; the entry stays the user's."""

    INV = privilege.Invoker(True, 502, "/Users/u", "u", 20)

    def test_existing_directory_owned_by_unknown_is_users_on_darwin(self):
        st = os.stat_result((0o040755, 0, 0, 0, 99, 99, 0, 0, 0, 0))
        entry = {"target": "/Volumes/External/Data/.cache", "directory": True}
        with (
            mock.patch.object(files, "unmounted_volume", return_value=None),
            mock.patch.object(files.privilege, "invoker", return_value=self.INV),
            mock.patch.object(files, "_decision_dir", return_value=(entry["target"], st, True)),
            mock.patch.object(files.privilege.sys, "platform", "darwin"),
        ):
            self.assertFalse(files.is_system_entry(entry))


if __name__ == "__main__":
    unittest.main()
