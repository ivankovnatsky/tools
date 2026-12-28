"""The nix section, against a fake filesystem root. Nothing here runs an installer, nix,
launchctl or systemctl, or opens a connection."""

import contextlib
import functools
import hashlib
import io
import os
import tempfile
import unittest
from unittest import mock

from tools import privilege, validate
from tools.user import nix, secrets_flow

PAYLOAD = b"installer"
INSTALLER = {"version": "v1.2.3", "sha256": hashlib.sha256(PAYLOAD).hexdigest()}
SETTINGS = {"max-jobs": 4, "trusted-users": ["root", "@admin"]}
RENDERED = nix.HEADER.encode() + b"max-jobs = 4\ntrusted-users = root @admin\n"
CONF = b"max-jobs = auto\n!include nix.custom.conf\n"
PATHS = ("NIX_CONF", "CUSTOM_CONF", "UNINSTALLER", "DETERMINATE_NIXD")


class NixBase(unittest.TestCase):
    kind = "darwin"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        real_exists = nix._exists
        patches = {name: self.path(getattr(nix, name)) for name in PATHS}
        patches["TRACES"] = tuple(self.path(p) for p in nix.TRACES)
        patches["NIX_BINARIES"] = tuple(self.path(p) for p in nix.NIX_BINARIES)
        patches["OWNER"] = (-1, -1)
        self.curl_rc = 0
        patches["system_path"] = lambda name: f"/usr/bin/{name}"
        patches["system_kind"] = lambda: self.kind
        patches["_exists"] = lambda p: real_exists(self.path(p))
        for name, value in patches.items():
            patch = mock.patch.object(nix, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(nix.privilege, "root_file_error", return_value=None)
        self.root_error = patch.start()
        self.addCleanup(patch.stop)
        self.urls, self.installs, self.commands, self.checks = [], [], [], []
        self.install_rc, self.restart_rc, self.check_result = 0, 0, (0, "")
        self.installer_works = True
        self.saved = []
        self.state = {}

    def path(self, path):
        return path if path.startswith(self.root) else self.root + path

    def put(self, path, content=b"", mode=0o644):
        path = self.path(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        os.chmod(path, mode)

    def read(self, path):
        with open(self.path(path), "rb") as f:
            return f.read()

    def have_nix(self, conf=CONF):
        self.put(nix.NIX_BINARIES[0], b"", 0o755)
        self.put(nix.NIX_CONF, conf)
        if self.kind == "darwin":
            self.put(nix.DETERMINATE_NIXD)
            self.put("/Library/LaunchDaemons/systems.determinate.nix-daemon.plist")
        else:
            self.put("/etc/systemd/system/nix-daemon.service")

    def run_installer(self, cmd, env):
        if cmd[0] == "/usr/bin/curl":
            self.assertEqual(cmd[1], "-q")
            self.assertIn("=https", cmd)
            self.urls.append(cmd[-1])
            if self.curl_rc == 0:
                with open(cmd[cmd.index("--output") + 1], "wb") as f:
                    f.write(PAYLOAD)
            return self.curl_rc, ""
        with open(cmd[0], "rb") as f:
            self.assertEqual(f.read(), PAYLOAD)
        self.assertEqual(os.stat(os.path.dirname(cmd[0])).st_mode & 0o777, 0o700)
        self.installs.append((cmd[1:], env))
        if self.installer_works:
            self.have_nix()
        return self.install_rc, ""

    def run_check(self, cmd, env):
        with open(os.path.join(env["NIX_CONF_DIR"], "nix.conf"), "rb") as f:
            self.checks.append(f.read())
        return self.check_result

    def run_command(self, cmd):
        self.commands.append(cmd)
        return self.restart_rc, "", ""

    def deploy(self, raw, root=True, **kwargs):
        def persist():
            self.saved.append({k: dict(v) for k, v in self.state.items()})

        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            return nix.install_nix(
                raw,
                self.state,
                root=root,
                persist=persist,
                run_installer=self.run_installer,
                run_check=self.run_check,
                run=self.run_command,
                **kwargs,
            )

    def diff(self, raw, **kwargs):
        return nix.diff_nix(raw, self.state, root=True, **kwargs)

    def assert_untouched(self):
        self.assertEqual((self.urls, self.installs, self.commands), ([], [], []))


class ParseTest(unittest.TestCase):
    def errors(self, raw):
        return nix.parse(raw)[-1]

    def test_valid(self):
        self.assertEqual(self.errors({"installer": INSTALLER, "settings": SETTINGS}), [])
        self.assertEqual(self.errors({}), [])
        self.assertEqual(self.errors({"settings": {"sandbox": False, "cores": 0}}), [])

    def test_invalid(self):
        for raw in (
            [],
            {"bogus": 1},
            {"installer": None},
            {"installer": {"version": "v1"}},
            {"installer": {**INSTALLER, "url": "https://example.com"}},
            {"installer": {**INSTALLER, "version": "../../evil"}},
            {"installer": {**INSTALLER, "version": 1.2}},
            {"installer": {**INSTALLER, "sha256": "abc"}},
            {"settings": []},
            {"settings": {"max-jobs": None}},
            {"settings": {"max-jobs": 1.5}},
            {"settings": {"max-jobs": "4\nsandbox = false"}},
            {"settings": {"max-jobs": "4 # no"}},
            {"settings": {"include": "/tmp/x"}},
            {"settings": {"!include": "/tmp/x"}},
            {"settings": {"trusted-users": ["root jane"]}},
            {"settings": {"trusted-users": [""]}},
            {"settings": {"access-tokens": "github.com=x"}},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(len(self.errors(raw)), 1)

    def test_validate_checks_the_section(self):
        for platform in ("darwin", "linux"):
            errors = validate.section_errors({"nix": {"bogus": 1}}, "/tmp", platform)
            self.assertEqual(list(errors), ["nix"])

    def test_extra_settings_come_after_what_they_add_to(self):
        lines = nix._render({"extra-substituters": "a", "substituters": "b"}).splitlines()
        self.assertEqual(lines[1:], [b"substituters = b", b"extra-substituters = a"])


class SettingsTest(NixBase):
    def test_existing_nix_is_taken_over_without_an_installer(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"# Written by the installer.\n\n")
        self.assertEqual(
            self.diff({"installer": INSTALLER, "settings": SETTINGS}),
            [
                f"  ~ write {nix.CUSTOM_CONF}",
                "    + max-jobs = 4",
                "    + trusted-users = root @admin",
                "  ~ restart the Nix daemon",
            ],
        )
        self.assertTrue(self.deploy({"installer": INSTALLER, "settings": SETTINGS}))
        self.assertEqual((self.urls, self.installs), ([], []))
        self.assertEqual(self.read(nix.CUSTOM_CONF), RENDERED)
        self.assertEqual(self.read(nix.NIX_CONF), CONF)
        self.assertEqual(self.checks, [RENDERED])
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF + ".tools"))
        self.assertEqual(
            self.commands,
            [["/bin/launchctl", "kickstart", "-k", "system/systems.determinate.nix-daemon"]],
        )

    def test_second_deploy_changes_nothing(self):
        self.have_nix()
        self.assertTrue(self.deploy({"settings": SETTINGS}))
        self.commands.clear()
        self.checks.clear()
        self.assertEqual(self.diff({"settings": SETTINGS}), [])
        self.assertTrue(self.deploy({"settings": SETTINGS}))
        self.assertEqual((self.commands, self.checks), ([], []))

    def test_changed_setting_shows_only_that_one(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        rows = self.diff({"settings": {"max-jobs": 8, "cores": 2}})
        self.assertEqual(
            rows[1:4], ["    + cores = 2", "    ~ max-jobs = 8", "    - trusted-users"]
        )

    def test_settings_of_someone_else_are_kept_aside_and_never_shown(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"access-tokens = github.com=hidden\n", 0o600)
        rows = self.diff({"settings": SETTINGS})
        self.assertIn(f"  ~ move {nix.CUSTOM_CONF} to {nix.CUSTOM_CONF}.tools", rows)
        self.assertNotIn("hidden", "\n".join(rows))
        self.assertTrue(self.deploy({"settings": SETTINGS}))
        self.assertNotIn("hidden", self.out.getvalue())
        backup = nix.CUSTOM_CONF + ".tools"
        self.assertEqual(self.read(backup), b"access-tokens = github.com=hidden\n")
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)

    def test_an_earlier_backup_is_never_overwritten(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"cores = 1\n")
        self.put(nix.CUSTOM_CONF + ".tools", b"cores = 2\n")
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertEqual(self.read(nix.CUSTOM_CONF), b"cores = 1\n")
        self.assertEqual(self.commands, [])

    def test_symlinked_settings_file_is_refused(self):
        self.have_nix()
        self.put("/elsewhere", b"cores = 1\n")
        os.symlink(self.path("/elsewhere"), nix.CUSTOM_CONF)
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertEqual(self.read("/elsewhere"), b"cores = 1\n")
        self.assertEqual(self.commands, [])

    def test_settings_nix_rejects_are_not_written(self):
        self.have_nix()
        for result in (
            (1, "error: configuration setting 'max-jobs' should be 'auto' or an integer\n"),
            (0, "warning: unknown setting 'max-jobz'\nmax-jobs = 4\n"),
            (127, "nix: not found"),
        ):
            with self.subTest(result=result):
                self.check_result = result
                self.assertFalse(self.deploy({"settings": SETTINGS}))
                self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))
                self.assertEqual((self.commands, self.state), ([], {}))

    def test_unsafe_directory_is_refused(self):
        self.have_nix()
        self.root_error.return_value = "/etc/nix is not root-only"
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))

    def test_nix_conf_must_include_the_settings_file(self):
        for conf, ok in (
            (b"build-users-group = nixbld\n", False),
            (b"# !include nix.custom.conf\n", False),
            (b"!include other.conf\n", False),
            (b"include nix.custom.conf\n", False),
            (f"!include {nix.CUSTOM_CONF}\n".encode(), True),
        ):
            with self.subTest(conf=conf):
                self.have_nix(conf)
                rows = self.diff({"settings": SETTINGS})
                self.assertEqual(not rows[0].startswith("  !"), ok)

    def test_setting_overridden_after_the_include_is_refused(self):
        self.have_nix(CONF + b"cores = 1\n")
        self.assertFalse(self.deploy({"settings": {"cores": 2}}))
        self.assertIn("sets cores after", self.out.getvalue())
        self.assertFalse(self.deploy({"settings": {"extra-cores": 2}}))
        self.assertTrue(self.deploy({"settings": SETTINGS}))

    def test_extra_settings_add_to_those_after_the_include(self):
        self.have_nix(CONF + b"extra-substituters = https://a.example\n")
        self.assertTrue(self.deploy({"settings": {"extra-substituters": "https://b.example"}}))

    def test_backup_path_of_another_section_is_never_used(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"cores = 1\n")
        backup = nix.CUSTOM_CONF + ".tools"
        template = {"path": backup, "format": "raw", "content": "x"}
        config = {"templates": {"t": template}}
        owners = secrets_flow.root_conflicts(config, self.root, {}).for_files()
        self.assertFalse(self.deploy({"settings": SETTINGS}, conflicts=owners))
        self.assertEqual(self.read(nix.CUSTOM_CONF), b"cores = 1\n")

    def test_settings_determinate_owns_are_refused(self):
        self.have_nix()
        self.assertFalse(self.deploy({"settings": {"netrc-file": "/etc/netrc"}}))
        self.assertIn("netrc-file", self.out.getvalue())

    def test_restart_is_owed_until_it_works(self):
        self.have_nix()
        self.restart_rc = 1
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertTrue(self.saved[0]["nix"]["restart"])
        self.assertEqual(self.diff({"settings": SETTINGS}), ["  ~ restart the Nix daemon"])
        self.restart_rc = 0
        self.assertTrue(self.deploy({"settings": SETTINGS}))
        self.assertEqual(len(self.commands), 2)
        self.assertEqual(self.diff({"settings": SETTINGS}), [])

    def test_run_cut_off_after_the_write_restarts_next_time(self):
        self.have_nix()
        with mock.patch.object(nix, "_restart", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.deploy({"settings": SETTINGS})
        self.state = {k: dict(v) for k, v in self.saved[0].items()}
        self.assertTrue(self.deploy({"settings": SETTINGS}))
        self.assertEqual(len(self.commands), 1)

    def test_run_cut_off_around_the_write_still_knows_its_file(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        real = nix.fsutil.atomic_write

        def cut(path, *args, after, **kwargs):
            if path != nix.CUSTOM_CONF:
                return real(path, *args, **kwargs)
            if after:
                real(path, *args, **kwargs)
            raise KeyboardInterrupt

        for after in (False, True):
            with self.subTest(after=after):
                self.saved.clear()
                write = functools.partial(cut, after=after)
                with mock.patch.object(nix.fsutil, "atomic_write", write):
                    with self.assertRaises(KeyboardInterrupt):
                        self.deploy({"settings": {"cores": 2 + after}})
                self.state = {k: dict(v) for k, v in self.saved[-1].items()}
                self.assertIn(f"  - remove {nix.CUSTOM_CONF}", self.diff(None))
                self.assertTrue(self.deploy({"settings": SETTINGS}))
                self.assertFalse(os.path.lexists(nix.CUSTOM_CONF + ".tools"))

    def test_a_path_another_section_claims_is_refused(self):
        self.have_nix()
        template = {"path": nix.CUSTOM_CONF, "format": "raw", "content": "x"}
        config = {"templates": {"t": template}, "nix": {"settings": SETTINGS}}
        owners = secrets_flow.root_conflicts(config, self.root, {}).for_files()
        self.assertEqual(owners.reason(nix.CUSTOM_CONF), "claimed by nix and templates")
        self.assertFalse(self.deploy({"settings": SETTINGS}, conflicts=owners))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))

    def test_moving_the_file_to_another_section_lets_go_of_it(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        template = {"path": nix.CUSTOM_CONF, "format": "raw", "content": "x"}
        config = {"templates": {"t": template}, "nix": {}}
        owners = secrets_flow.root_conflicts(config, self.root, self.state).for_files()
        self.assertTrue(owners.reason(nix.CUSTOM_CONF))
        self.assertTrue(self.deploy({}, conflicts=owners))
        self.assertEqual(self.read(nix.CUSTOM_CONF), RENDERED)
        owners = secrets_flow.root_conflicts(config, self.root, self.state).for_files()
        self.assertIsNone(owners.reason(nix.CUSTOM_CONF))

    def test_a_backup_another_section_manages_is_not_restored(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"cores = 1\n")
        self.deploy({"settings": SETTINGS})
        backup = nix.CUSTOM_CONF + ".tools"
        template = {"path": backup, "format": "raw", "content": "x"}
        owners = secrets_flow.root_conflicts(
            {"templates": {"t": template}}, self.root, self.state
        ).for_files()
        self.assertTrue(self.deploy(None, conflicts=owners))
        self.assertTrue(os.path.lexists(backup))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))

    def test_as_the_user_only_a_note(self):
        self.have_nix()
        self.assertTrue(self.deploy({"settings": SETTINGS}, root=False))
        self.assertIn(nix.ROOT_HINT, self.out.getvalue())
        self.assertIn("max-jobs = 4", self.out.getvalue())
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))
        self.assertEqual(self.state, {})
        with mock.patch.object(privilege, "UNDER_SUDO", True):
            self.assertTrue(self.deploy({"settings": SETTINGS}, root=False))
        self.assertEqual(self.out.getvalue(), "")
        self.assert_untouched()


class DroppedTest(NixBase):
    def test_settings_go_and_nix_stays(self):
        self.have_nix()
        self.put(nix.UNINSTALLER, b"", 0o755)
        self.deploy({"settings": SETTINGS})
        self.commands.clear()
        rows = self.diff(None)
        self.assertEqual(rows[:2], [f"  - remove {nix.CUSTOM_CONF}", "  ~ restart the Nix daemon"])
        self.assertIn(f"sudo {nix.UNINSTALLER} uninstall", rows[2])
        self.assertTrue(self.deploy(None))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))
        self.assertTrue(os.path.exists(nix.NIX_BINARIES[0]))
        self.assertEqual(len(self.commands), 1)
        self.assertEqual((self.installs, self.state), ([], {}))
        self.assertEqual(self.diff(None), [])

    def test_empty_settings_remove_the_file_and_keep_the_section(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        self.assertTrue(self.deploy({"settings": {}}))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))
        self.assertEqual(self.diff({"settings": {}}), [])

    def test_earlier_settings_come_back(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"cores = 1\n")
        for raw in (None, {}):
            with self.subTest(raw=raw):
                self.deploy({"settings": SETTINGS})
                self.assertTrue(self.deploy(raw))
                self.assertEqual(self.read(nix.CUSTOM_CONF), b"cores = 1\n")
                self.assertFalse(os.path.lexists(nix.CUSTOM_CONF + ".tools"))
                self.assertEqual(self.diff(raw), [])

    def test_cut_off_restore_is_tried_again_until_it_works(self):
        self.have_nix()
        self.put(nix.CUSTOM_CONF, b"cores = 1\n")
        self.deploy({"settings": SETTINGS})
        for _ in range(2):
            with mock.patch.object(nix.fsutil, "restore_aside", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.deploy(None)
            self.state = {k: dict(v) for k, v in self.saved[-1].items()}
        self.assertTrue(self.deploy(None))
        self.assertEqual(self.read(nix.CUSTOM_CONF), b"cores = 1\n")
        self.assertEqual(self.state, {})

    def test_edited_file_is_left(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        self.commands.clear()
        self.put(nix.CUSTOM_CONF, b"cores = 3\n")
        self.assertTrue(self.deploy(None))
        self.assertEqual(self.read(nix.CUSTOM_CONF), b"cores = 3\n")
        self.assertEqual((self.commands, self.state), ([], {}))

    def test_nix_removed_by_hand_does_not_block_the_drop(self):
        self.have_nix()
        self.deploy({"settings": SETTINGS})
        self.commands.clear()
        os.unlink(nix.NIX_BINARIES[0])
        self.assertTrue(self.deploy(None))
        self.assertEqual((self.commands, self.state), ([], {}))


class InstallTest(NixBase):
    raw = {"installer": INSTALLER, "settings": SETTINGS}

    def test_diff_needs_no_network(self):
        rows = self.diff(self.raw)
        self.assertEqual(rows[0], "  + install Nix with DeterminateSystems/nix-installer v1.2.3")
        self.assert_untouched()

    def test_installs_then_configures(self):
        with (
            mock.patch.object(nix.platform, "machine", return_value="arm64"),
            mock.patch.dict(os.environ, {"NIX_INSTALLER_EXTRA_CONF": "x", "HOME": "/home/jane"}),
        ):
            self.assertTrue(self.deploy(self.raw))
        self.assertEqual(
            self.urls,
            [
                "https://github.com/DeterminateSystems/nix-installer/releases/download/v1.2.3/"
                "nix-installer-aarch64-darwin"
            ],
        )
        ((args, env),) = self.installs
        self.assertEqual(args, ["install", "--no-confirm"])
        self.assertNotIn("NIX_INSTALLER_EXTRA_CONF", env)
        self.assertNotEqual(env["HOME"], "/home/jane")
        self.assertEqual(self.read(nix.CUSTOM_CONF), RENDERED)
        self.assertEqual(self.diff(self.raw), [])

    def test_wrong_checksum_never_runs(self):
        raw = {"installer": {**INSTALLER, "sha256": "0" * 64}}
        self.assertFalse(self.deploy(raw))
        self.assertEqual((self.installs, self.state), ([], {}))

    def test_failed_download_never_runs(self):
        self.curl_rc = 6
        self.assertFalse(self.deploy(self.raw))
        self.assertEqual(self.installs, [])

    def test_exit_0_without_nix_is_a_failure(self):
        self.installer_works = False
        self.assertFalse(self.deploy(self.raw))
        self.assertFalse(os.path.lexists(nix.CUSTOM_CONF))
        self.assertEqual(self.commands, [])

    def test_half_installed_or_unmounted_nix_never_runs_the_installer(self):
        for trace in nix.TRACES:
            with self.subTest(trace=trace):
                self.put(trace)
                self.assertFalse(self.deploy(self.raw))
                self.assertIn(trace, self.out.getvalue())
                self.assert_untouched()
                os.unlink(self.path(trace))

    def test_nix_without_a_daemon_is_a_half_install(self):
        self.put(nix.NIX_BINARIES[0], b"", 0o755)
        self.assertFalse(self.deploy({"installer": INSTALLER}))
        self.assertIn("no nix-daemon service", self.out.getvalue())
        self.assert_untouched()

    def test_missing_without_an_installer_is_an_error(self):
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertIn("nix.installer", self.out.getvalue())
        self.assert_untouched()

    def test_reserved_setting_stops_before_the_install(self):
        self.assertFalse(self.deploy({**self.raw, "settings": {"netrc-file": "/x"}}))
        self.assert_untouched()


class LinuxTest(NixBase):
    kind = "linux"

    def test_upstream_installer_and_systemd(self):
        with mock.patch.object(nix.platform, "machine", return_value="x86_64"):
            self.assertTrue(self.deploy({"installer": INSTALLER, "settings": SETTINGS}))
        self.assertEqual(
            self.urls,
            [
                "https://github.com/NixOS/nix-installer/releases/download/v1.2.3/"
                "nix-installer-x86_64-linux"
            ],
        )
        self.assertEqual(self.installs[0][0], ["install", "--no-confirm", "--enable-flakes"])
        self.assertEqual(
            self.commands, [["/usr/bin/systemctl", "try-restart", "nix-daemon.service"]]
        )

    def test_pacman_installs_it_first(self):
        config = {"pacman": {"packages": ["nix"]}}
        self.assertFalse(nix.from_pacman(config))
        self.put(nix.PACMAN)
        self.assertTrue(nix.from_pacman(config))
        self.assertFalse(nix.from_pacman({"pacman": {"packages": ["vim"]}}))
        rows = self.diff({"settings": SETTINGS}, pacman=True)
        self.assertEqual(rows[0], f"  ~ write {nix.CUSTOM_CONF}")
        # It should be there by the time the section runs.
        self.assertFalse(self.deploy({"settings": SETTINGS}))

    def test_nixos_is_refused(self):
        self.kind = "nixos"
        self.assertFalse(self.deploy({"settings": SETTINGS}))
        self.assertIn("NixOS", self.out.getvalue())


class CheckTest(unittest.TestCase):
    def test_nix_runs_as_the_invoking_user(self):
        inv = privilege.Invoker(True, 501, "/home/jane", "jane", 20)
        done = mock.Mock(returncode=0, stdout="")
        with (
            mock.patch.object(nix.privilege, "invoker", return_value=inv),
            mock.patch.object(nix.subprocess, "run", return_value=done) as run,
        ):
            self.assertEqual(nix._run_as_invoker(["nix"], {}), (0, ""))
        ids = {k: run.call_args.kwargs[k] for k in ("user", "group", "extra_groups")}
        self.assertEqual(ids, {"user": 501, "group": 20, "extra_groups": []})


if __name__ == "__main__":
    unittest.main()
