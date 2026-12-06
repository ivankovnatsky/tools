import os
import plistlib
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import privilege
from tools.config import TOP_LEVEL_KEYS
from tools.user import nix_darwin

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop


def write_job(directory, label, args):
    path = os.path.join(directory, f"{label}.plist")
    with open(path, "wb") as f:
        plistlib.dump({"Label": label, "ProgramArguments": args}, f)
    return path


class ParseTest(unittest.TestCase):
    def test_section_known(self):
        self.assertIn("nixDarwin", TOP_LEVEL_KEYS)
        self.assertIn("nixDarwin", privilege.ROOT_SECTIONS)

    def test_parse(self):
        self.assertEqual(nix_darwin.parse(None), (False, []))
        self.assertEqual(nix_darwin.parse({}), (False, []))
        self.assertEqual(nix_darwin.parse({"takeOver": True}), (True, []))
        for raw in ([], {"takeOver": "yes"}, {"other": 1}):
            take, errors = nix_darwin.parse(raw)
            self.assertFalse(take)
            self.assertTrue(errors)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.etc = os.path.join(root, "etc")
        self.jobs = os.path.join(root, "LaunchDaemons")
        os.makedirs(os.path.join(self.etc, "ssh", "ssh_config.d"))
        os.makedirs(self.jobs)
        os.symlink("/nix/store/abc-etc/etc", os.path.join(self.etc, "static"))
        os.symlink("/etc/static/zshrc", os.path.join(self.etc, "zshrc"))
        with open(os.path.join(self.etc, "zshrc" + nix_darwin.BEFORE), "w") as f:
            f.write("stock\n")
        os.symlink(
            "/etc/static/ssh/ssh_config.d/100-nix-darwin.conf",
            os.path.join(self.etc, "ssh", "ssh_config.d", "100-nix-darwin.conf"),
        )
        os.symlink("/opt/homebrew/etc/other", os.path.join(self.etc, "other"))
        self.nix = write_job(
            self.jobs,
            "org.nixos.activate-system",
            ["/bin/sh", "-c", "/bin/wait4path /nix/store && exec /nix/store/x-start"],
        )
        write_job(self.jobs, "systems.determinate.nix-daemon", ["/usr/local/bin/determinate-nixd"])
        write_job(self.jobs, "com.example.ours", ["/nix/store/y/bin/ours"])
        write_job(self.jobs, "com.example.du", ["/usr/bin/du", "-s", "/nix/store/x"])
        write_job(
            self.jobs,
            "org.nixos.nix-daemon",
            ["/bin/sh", "-c", "/bin/wait4path /nix/store && exec /nix/store/n/bin/nix-daemon"],
        )

    def plan(self, root=True, state=None):
        return nix_darwin.plan(
            root, state, etc=self.etc, daemons=self.jobs, agents=self.jobs, leftover_paths=()
        )

    def test_root_plan(self):
        state = {"launchd": {"services": {"com.example.ours": {}}}}
        self.assertEqual(
            self.plan(state=state),
            [
                ("job", self.nix, "org.nixos.activate-system"),
                (
                    "remove",
                    os.path.join(self.etc, "ssh", "ssh_config.d", "100-nix-darwin.conf"),
                    None,
                ),
                (
                    "restore",
                    os.path.join(self.etc, "zshrc"),
                    os.path.join(self.etc, "zshrc" + nix_darwin.BEFORE),
                ),
                ("remove", os.path.join(self.etc, "static"), None),
            ],
        )

    def test_malformed_plist_skipped(self):
        with open(os.path.join(self.jobs, "broken.plist"), "wb") as f:
            f.write(b'<?xml version="1.0"?><plist><dict><key>Label')
        state = {"launchd": {"services": {"com.example.ours": {}}}}
        labels = [label for _, _, label in self.plan(root=False, state=state)]
        self.assertEqual(labels, ["org.nixos.activate-system"])

    def test_user_plan_only_jobs(self):
        kinds = {kind for kind, _, _ in self.plan(root=False)}
        self.assertEqual(kinds, {"job"})

    def test_apply_restores_and_trashes(self):
        with mock.patch.object(nix_darwin, "run_command", return_value=(3, "", "not loaded")):
            for action in self.plan(state={"launchd": {"services": {"com.example.ours": {}}}}):
                self.assertIsNone(nix_darwin._do(action, root=True))
        zshrc = os.path.join(self.etc, "zshrc")
        self.assertFalse(os.path.islink(zshrc))
        with open(zshrc) as f:
            self.assertEqual(f.read(), "stock\n")
        self.assertFalse(os.path.lexists(os.path.join(self.etc, "static")))
        self.assertFalse(os.path.exists(self.nix))
        self.assertTrue(os.path.islink(os.path.join(self.etc, "other")))
        self.assertEqual(self.plan(state={"launchd": {"services": {"com.example.ours": {}}}}), [])

    def test_symlink_backup_restored(self):
        link = os.path.join(self.etc, "ssh", "ssh_config.d", "100-nix-darwin.conf")
        os.symlink("/opt/homebrew/etc/orig.conf", link + nix_darwin.BEFORE)
        action = ("restore", link, link + nix_darwin.BEFORE)
        self.assertIn(action, self.plan())
        self.assertIsNone(nix_darwin._do(action, root=True))
        self.assertEqual(os.readlink(link), "/opt/homebrew/etc/orig.conf")
        self.assertFalse(os.path.lexists(link + nix_darwin.BEFORE))

    def test_failed_restore_keeps_link(self):
        link = os.path.join(self.etc, "zshrc")
        action = ("restore", link, link + nix_darwin.BEFORE)
        with mock.patch.object(nix_darwin.os, "rename", side_effect=OSError(13, "denied")):
            self.assertIsNotNone(nix_darwin._do(action, root=True))
        self.assertEqual(os.readlink(link), "/etc/static/zshrc")

    def test_static_kept_after_failure(self):
        state = {"launchd": {"services": {"com.example.ours": {}}}}
        real_rename = os.rename

        def rename(src, dst):
            if dst.endswith("zshrc"):
                raise OSError(13, "denied")
            return real_rename(src, dst)

        with (
            mock.patch.object(nix_darwin, "plan", return_value=self.plan(True, state)),
            mock.patch.object(nix_darwin, "run_command", return_value=(3, "", "")),
            mock.patch.object(nix_darwin.sys, "platform", "darwin"),
            mock.patch.object(nix_darwin.os, "rename", side_effect=rename),
        ):
            self.assertFalse(nix_darwin.install_nix_darwin({"takeOver": True}, state, root=True))
        self.assertTrue(os.path.islink(os.path.join(self.etc, "static")))

    def test_bootout_failure_keeps_plist(self):
        action = ("job", self.nix, "org.nixos.activate-system")
        with mock.patch.object(nix_darwin, "run_command", return_value=(5, "", "boom")):
            self.assertIn("bootout", nix_darwin._do(action, root=True))
        self.assertTrue(os.path.exists(self.nix))

    def test_off_by_default(self):
        self.assertEqual(nix_darwin.diff_nix_darwin({}, root=True), [])
        self.assertTrue(nix_darwin.install_nix_darwin({"takeOver": False}, root=True))


def store_copy(path):
    """A file with the store's normalized mtime, as rsync --archive copies it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("x")
    os.utime(path, (nix_darwin.STORE_MTIME, nix_darwin.STORE_MTIME))


class LeftoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.apps = os.path.join(self.root, "Home Manager Apps")
        self.fonts = os.path.join(self.root, "HomeManager")
        self.link = os.path.join(self.root, "Nix Apps")
        self.version = os.path.join(self.root, ".home-manager-fonts-version")
        os.makedirs(os.path.join(self.apps, "NextDNS.app", "Contents"))
        self.store = os.path.join(self.root, "store")
        os.makedirs(
            os.path.join(self.store, "h-home-manager-applications", "Applications", "NextDNS.app")
        )
        os.symlink("/nix/store/a-x/Applications/X.app", os.path.join(self.apps, "X.app"))
        with open(os.path.join(self.apps, ".DS_Store"), "w") as f:
            f.write("finder")
        store_copy(os.path.join(self.fonts, "truetype", "Hack", "Hack.ttf"))
        os.symlink("/nix/store/b-system-applications/Applications", self.link)
        os.symlink("/nix/store/c-home-manager-files/Library/Fonts/v", self.version)
        self.paths = (
            (self.apps, "home-manager", "apps"),
            (self.fonts, "home-manager", "fonts"),
            (self.link, "nix-darwin", "link"),
            (self.version, "home-manager", "link"),
        )

    def plan(self, root=False):
        return nix_darwin.plan(
            root,
            etc=os.path.join(self.root, "etc"),
            daemons=os.path.join(self.root, "none"),
            agents=os.path.join(self.root, "none"),
            leftover_paths=self.paths,
            store=self.store,
        )

    def test_known_paths_listed(self):
        self.assertEqual(
            [(kind, path) for kind, path, _ in self.plan()],
            [
                ("leftover", self.apps),
                ("leftover", self.fonts),
                ("leftover", self.link),
                ("leftover", self.version),
            ],
        )
        rows = [nix_darwin.row(a) for a in self.plan()]
        self.assertEqual(
            rows[0], f"  - {self.apps}: home-manager apps copied from /nix/store, move to Trash"
        )
        self.assertEqual(rows[2], f"  - {self.link}: nix-darwin link into /nix/store, delete")
        root_rows = [nix_darwin.row(a) for a in self.plan(root=True)]
        self.assertTrue(root_rows[0].endswith("copied from /nix/store, delete"))

    def test_default_paths(self):
        self.assertEqual(
            [p for p, _, _ in nix_darwin.ROOT_LEFTOVERS],
            ["/Applications/Nix Apps", "/Library/Fonts/Nix Fonts"],
        )
        self.assertIn(
            "~/Applications/Home Manager Apps", [p for p, _, _ in nix_darwin.USER_LEFTOVERS]
        )

    def test_foreign_content_left_alone(self):
        with open(os.path.join(self.apps, "notes.txt"), "w") as f:
            f.write("mine")
        with open(os.path.join(self.fonts, "Mine.ttf"), "w") as f:
            f.write("recent mtime")
        os.remove(self.link)
        os.symlink("/opt/homebrew/Applications", self.link)
        os.remove(self.version)
        with open(self.version, "w") as f:
            f.write("a real file")
        self.assertEqual(self.plan(), [])

    def test_app_without_nix_evidence_keeps_folder(self):
        os.makedirs(os.path.join(self.apps, "MyOwn.app", "Contents"))
        self.assertNotIn(self.apps, [p for _, p, _ in self.plan(root=True)])

    def test_nix_darwin_apps_need_store_mtime(self):
        nix_apps = os.path.join(self.root, "Nix Apps dir")
        os.makedirs(os.path.join(nix_apps, "NextDNS.app", "Contents"))
        paths = ((nix_apps, "nix-darwin", "apps"),)
        found = nix_darwin.leftovers(True, paths, store=self.store)
        self.assertEqual(found, [])
        os.utime(os.path.join(nix_apps, "NextDNS.app"), (1, 1))
        self.assertEqual(
            [p for _, p, _ in nix_darwin.leftovers(True, paths, self.store)], [nix_apps]
        )

    def test_app_with_store_mtime_counts(self):
        own = os.path.join(self.apps, "Copied.app")
        store_copy(os.path.join(own, "Contents", "Info.plist"))
        self.assertIn(self.apps, [p for _, p, _ in self.plan(root=True)])
        os.utime(os.path.join(own, "Contents", "Info.plist"))
        self.assertNotIn(self.apps, [p for _, p, _ in self.plan(root=True)])
        os.utime(own, (nix_darwin.STORE_MTIME, nix_darwin.STORE_MTIME))
        self.assertIn(self.apps, [p for _, p, _ in self.plan(root=True)])

    def test_foreign_symlinks_left_alone(self):
        os.symlink("/Applications/Safari.app", os.path.join(self.apps, "Safari.app"))
        os.symlink("/tmp/elsewhere", os.path.join(self.fonts, "elsewhere"))
        self.assertEqual([p for _, p, _ in self.plan()], [self.link, self.version])

    def test_user_apply_trashes_dirs_and_deletes_links(self):
        for action in self.plan():
            self.assertIsNone(nix_darwin._do(action, root=False))
        for path, _, _ in self.paths:
            self.assertFalse(os.path.lexists(path))
        trashed = os.listdir(trash_fake.trash_dir())
        self.assertTrue(any(n.endswith("%Home Manager Apps") for n in trashed))
        self.assertTrue(any(n.endswith("%HomeManager") for n in trashed))
        self.assertEqual(self.plan(), [])

    def test_root_apply_deletes_read_only_copies(self):
        os.chmod(os.path.join(self.apps, "NextDNS.app", "Contents"), 0o555)
        os.chmod(os.path.join(self.apps, "NextDNS.app"), 0o555)
        os.chmod(self.apps, 0o555)
        actions = self.plan(root=True)
        with mock.patch.object(nix_darwin.fsutil, "trash", side_effect=AssertionError):
            for action in actions:
                self.assertIsNone(nix_darwin._do(action, root=True))
        for path, _, _ in self.paths:
            self.assertFalse(os.path.lexists(path))
        self.assertEqual(self.plan(root=True), [])


class OnlyTest(unittest.TestCase):
    """--only sets launchd records aside; takeover must still see them as owned."""

    def test_root_deploy_gets_full_state(self):
        from tools import cli

        full = {"launchd": {"services": {"com.example.ours": {}}}}
        with mock.patch.object(cli, "install_nix_darwin", return_value=True) as inst:
            cli._run_root_sections(
                {"nixDarwin": {"takeOver": True}}, "/tmp", {}, {"nixDarwin"}, full_state=full
            )
        self.assertIs(inst.call_args.args[1], full)

    def test_root_diff_gets_full_state(self):
        from tools import diff

        full = {"launchd": {"services": {"com.example.ours": {}}}}
        with mock.patch.object(diff, "diff_nix_darwin", return_value=[]) as d:
            diff._root_sections(
                {"nixDarwin": {"takeOver": True}}, "/tmp", ("nixDarwin",), {}, full_state=full
            )
        self.assertIs(d.call_args.args[1], full)


if __name__ == "__main__":
    unittest.main()
