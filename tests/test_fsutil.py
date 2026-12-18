import errno
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import fsutil


class ParseModeTest(unittest.TestCase):
    def test_quoted_octal_string_accepted(self):
        self.assertEqual(fsutil.parse_mode("0644", "files"), 0o644)
        self.assertEqual(fsutil.parse_mode("600", "files"), 0o600)
        self.assertEqual(fsutil.parse_mode("7777", "files"), 0o7777)
        self.assertIsNone(fsutil.parse_mode(None, "files"))

    def test_bare_int_and_bool_rejected_as_ambiguous(self):
        for value in (644, 420, True):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "^files: "):
                fsutil.parse_mode(value, "files")

    def test_bad_string_names_section(self):
        for value in ("abc", "0999", "", "10000", "-1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^sec: "):
                fsutil.parse_mode(value, "sec")


class _FileTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "secret")
        with open(self.path, "w") as f:
            f.write("x")
        self.st = os.stat(self.path)

    def tearDown(self):
        self.tmp.cleanup()


class RefreshDevTest(_FileTestBase):
    def test_record_without_dev_gains_it(self):
        record = {"ino": self.st.st_ino, "mtime_ns": self.st.st_mtime_ns}
        fsutil.refresh_dev(self.path, record)
        self.assertEqual(record["dev"], self.st.st_dev)

    def test_changed_dev_is_re_recorded(self):
        record = {"ino": self.st.st_ino, "dev": self.st.st_dev + 1}
        fsutil.refresh_dev(self.path, record)
        self.assertEqual(record["dev"], self.st.st_dev)

    def test_other_inode_is_left_alone(self):
        record = {"ino": self.st.st_ino + 1}
        fsutil.refresh_dev(self.path, record)
        self.assertNotIn("dev", record)

    def test_legacy_record_is_strict_after_refresh(self):
        record = {"ino": self.st.st_ino, "mtime_ns": self.st.st_mtime_ns}
        fsutil.refresh_dev(self.path, record)
        record["dev"] += 1
        record["mtime_ns"] += 1
        self.assertFalse(fsutil.same_identity(self.path, record))


class UntrackedReasonTest(_FileTestBase):
    def test_no_identity_record_is_untracked(self):
        self.assertEqual(fsutil.untracked_reason(self.path, None), "not tracked by tools")
        self.assertEqual(fsutil.untracked_reason(self.path, {}), "not tracked by tools")

    def test_hash_only_record_is_modified(self):
        # Written before inodes were tracked; the hash no longer matches.
        self.assertEqual(
            fsutil.untracked_reason(self.path, {"hash": "x"}), "modified since tools wrote it"
        )

    def test_other_inode_is_replaced(self):
        record = {"ino": self.st.st_ino + 1, "dev": self.st.st_dev}
        self.assertEqual(
            fsutil.untracked_reason(self.path, record), "replaced since tools wrote it"
        )

    def test_same_inode_on_renumbered_device_is_modified(self):
        # Edited in place after a remount: no hash to prove the content.
        record = {
            "ino": self.st.st_ino,
            "dev": self.st.st_dev + 1,
            "mtime_ns": self.st.st_mtime_ns + 1,
        }
        self.assertFalse(fsutil.same_identity(self.path, record))
        self.assertEqual(
            fsutil.untracked_reason(self.path, record), "modified since tools wrote it"
        )


if __name__ == "__main__":
    unittest.main()


class MoveAsideTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.path = os.path.join(self.d, "f")

    def tearDown(self):
        self._tmp.cleanup()

    def test_moves_file_keeping_mode(self):
        with open(self.path, "w") as f:
            f.write("old")
        os.chmod(self.path, 0o600)
        dest = fsutil.move_aside(self.path)
        self.assertEqual(dest, self.path + ".tools")
        self.assertFalse(os.path.lexists(self.path))
        self.assertEqual(stat.S_IMODE(os.lstat(dest).st_mode), 0o600)

    def test_moves_symlink_itself(self):
        os.symlink("/nonexistent/pointee", self.path)
        dest = fsutil.move_aside(self.path)
        self.assertEqual(os.readlink(dest), "/nonexistent/pointee")
        self.assertFalse(os.path.lexists(self.path))

    def test_existing_backup_is_never_replaced(self):
        with open(self.path, "w") as f:
            f.write("old")
        with open(self.path + ".tools", "w") as f:
            f.write("earlier")
        with self.assertRaises(FileExistsError):
            fsutil.move_aside(self.path)
        with open(self.path + ".tools") as f:
            self.assertEqual(f.read(), "earlier")
        with open(self.path) as f:
            self.assertEqual(f.read(), "old")

    def test_no_hard_links_is_an_error_not_a_rename(self):
        with open(self.path, "w") as f:
            f.write("old")
        with mock.patch("os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(OSError):
                fsutil.move_aside(self.path)
        self.assertTrue(os.path.exists(self.path))
        self.assertFalse(os.path.lexists(self.path + ".tools"))


class TrashArgvTest(unittest.TestCase):
    real_trash_argv = staticmethod(fsutil.trash_argv)

    def test_macos_uses_system_trash_with_absolute_path(self):
        with (
            mock.patch.object(fsutil.sys, "platform", "darwin"),
            mock.patch.object(fsutil.os.path, "exists", return_value=True),
        ):
            argv = fsutil.trash_argv("rel/-file")
        self.assertEqual(argv, ["/usr/bin/trash", os.path.abspath("rel/-file")])

    def test_macos_without_trash_raises(self):
        with (
            mock.patch.object(fsutil.sys, "platform", "darwin"),
            mock.patch.object(fsutil.os.path, "exists", return_value=False),
        ):
            with self.assertRaises(fsutil.TrashError):
                fsutil.trash_argv("/x")

    def test_linux_prefers_gio_then_trash_put(self):
        tools = {"gio": "/bin/gio", "trash-put": "/bin/trash-put"}
        with (
            mock.patch.object(fsutil.sys, "platform", "linux"),
            mock.patch.object(fsutil.shutil, "which", side_effect=tools.get),
        ):
            self.assertEqual(fsutil.trash_argv("/x"), ["/bin/gio", "trash", "/x"])
            del tools["gio"]
            self.assertEqual(fsutil.trash_argv("/x"), ["/bin/trash-put", "/x"])
            del tools["trash-put"]
            with self.assertRaises(fsutil.TrashError) as cm:
                fsutil.trash_argv("/x")
        self.assertIn("no trash tool", str(cm.exception))


class TrashTest(unittest.TestCase):
    def setUp(self):
        trash_fake.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()
        trash_fake.stop()

    def _in_trash(self):
        return os.listdir(trash_fake.trash_dir())

    def test_missing_path_is_a_no_op(self):
        self.assertFalse(fsutil.trash(os.path.join(self.d, "nope")))
        self.assertEqual(self._in_trash(), [])

    def test_file_directory_and_dangling_symlink_are_moved(self):
        f = os.path.join(self.d, "f")
        tree = os.path.join(self.d, "tree")
        link = os.path.join(self.d, "link")
        with open(f, "w") as fh:
            fh.write("x")
        os.makedirs(os.path.join(tree, "sub"))
        os.symlink(os.path.join(self.d, "gone"), link)
        for path in (f, tree, link):
            self.assertTrue(fsutil.trash(path))
            self.assertFalse(os.path.lexists(path))
        self.assertEqual(len(self._in_trash()), 3)

    def test_failing_tool_raises_and_keeps_path(self):
        f = os.path.join(self.d, "f")
        open(f, "w").close()
        with mock.patch.object(
            fsutil, "trash_argv", return_value=[sys.executable, "-c", "raise SystemExit(5)"]
        ):
            with self.assertRaises(fsutil.TrashError):
                fsutil.trash(f)
        self.assertTrue(os.path.exists(f))

    def test_tool_that_leaves_the_path_raises(self):
        f = os.path.join(self.d, "f")
        open(f, "w").close()
        with mock.patch.object(fsutil, "trash_argv", return_value=[sys.executable, "-c", ""]):
            with self.assertRaises(fsutil.TrashError):
                fsutil.trash(f)

    def test_trash_error_is_an_oserror(self):
        self.assertTrue(issubclass(fsutil.TrashError, OSError))


class TrashAsRootTest(unittest.TestCase):
    def test_root_never_trashes_into_its_own_trash(self):
        with mock.patch.object(fsutil.os, "geteuid", return_value=0):
            with self.assertRaises(fsutil.TrashError) as cm:
                TrashArgvTest.real_trash_argv("/x")
        self.assertIn("root's Trash", str(cm.exception))


class RemoveManagedTest(TrashTest):
    def _write(self, name, data=b"ours"):
        path = os.path.join(self.d, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_unedited_file_is_deleted_not_trashed(self):
        f = self._write("f")
        self.assertEqual(fsutil.remove_managed(f, fsutil._content_hash(f)), "deleted")
        self.assertFalse(os.path.lexists(f))
        self.assertEqual(self._in_trash(), [])

    def test_edited_file_is_left_in_place(self):
        f = self._write("f")
        recorded = fsutil._content_hash(f)
        with open(f, "ab") as fh:
            fh.write(b" edited")
        self.assertEqual(fsutil.remove_managed(f, recorded), "edited")
        self.assertTrue(os.path.exists(f))

    def test_without_a_hash_the_file_is_deleted(self):
        f = self._write("f")
        self.assertEqual(fsutil.remove_managed(f), "deleted")
        self.assertFalse(os.path.lexists(f))

    def test_symlink_is_unlinked_not_followed(self):
        target = self._write("target")
        link = os.path.join(self.d, "link")
        os.symlink(target, link)
        self.assertEqual(fsutil.remove_managed(link, "not-the-target-hash"), "deleted")
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(target))

    def test_missing_path_is_gone(self):
        self.assertEqual(fsutil.remove_managed(os.path.join(self.d, "nope")), "gone")

    def test_directory_goes_to_trash(self):
        tree = os.path.join(self.d, "tree")
        os.makedirs(os.path.join(tree, "sub"))
        self.assertEqual(fsutil.remove_managed(tree), "trashed")
        self.assertFalse(os.path.lexists(tree))
        self.assertEqual(len(self._in_trash()), 1)


class AnyNestedTest(unittest.TestCase):
    def test_detects_a_path_inside_another(self):
        self.assertTrue(fsutil.any_nested(["/x/a", "/x/a-b", "/x/a/c"]))
        self.assertFalse(fsutil.any_nested(["/x/a", "/x/a-b", "/x/b"]))
        self.assertFalse(fsutil.any_nested([]))

    def test_detects_nesting_as_written_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as root:
            app, other = os.path.join(root, "app"), os.path.join(root, "other")
            os.makedirs(app)
            os.makedirs(other)
            os.symlink(other, os.path.join(app, "cache"))
            self.assertTrue(fsutil.any_nested([app, os.path.join(app, "cache", "plugin")]))

    def test_nesting_as_written_ignores_case_where_the_volume_does(self):
        with tempfile.TemporaryDirectory() as root:
            if not fsutil._case_insensitive(root):
                self.skipTest("case-sensitive volume")
            app, other = os.path.join(root, "app"), os.path.join(root, "other")
            os.makedirs(app)
            os.makedirs(other)
            os.symlink(other, os.path.join(app, "cache"))
            outer = os.path.join(root, "App")
            self.assertTrue(fsutil.any_nested([outer, os.path.join(app, "cache", "plugin")]))


class UnmountedVolumeTest(unittest.TestCase):
    def test_only_paths_under_an_unmounted_volume(self):
        self.assertIsNone(fsutil.volume_of("/Users/x", "/Volumes"))
        self.assertIsNone(fsutil.volume_of("/Volumes", "/Volumes"))
        self.assertEqual(fsutil.volume_of("/Volumes/S/a/b", "/Volumes"), "/Volumes/S")
        self.assertEqual(
            fsutil.unmounted_volume("/Volumes/S/a", "/Volumes", lambda _p: False), "/Volumes/S"
        )
        self.assertIsNone(fsutil.unmounted_volume("/Volumes/S/a", "/Volumes", lambda _p: True))
        self.assertIsNone(fsutil.unmounted_volume("/Users/x", "/Volumes", lambda _p: False))
