#!/usr/bin/env python3

import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import lock  # noqa: E402


class LockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / "nix-rebuild.lock"
        self.orig = lock.LOCK_FILE
        lock.LOCK_FILE = self.path
        self.addCleanup(setattr, lock, "LOCK_FILE", self.orig)

    def test_release_removes_the_lock_file(self):
        self.assertTrue(lock.acquire_lock())
        self.assertEqual(self.path.read_text().strip(), str(os.getpid()))
        lock.release_lock()
        self.assertFalse(self.path.exists())

    def test_crash_leftover_is_overwritten_not_appended_to(self):
        self.path.write_text("99999999999\n")
        self.assertTrue(lock.acquire_lock())
        self.addCleanup(lock.release_lock)
        self.assertEqual(self.path.read_text(), f"{os.getpid()}\n")

    def test_symlink_at_lock_path_is_refused(self):
        target = pathlib.Path(self.tmp.name) / "target"
        target.write_text("keep\n")
        self.path.symlink_to(target)
        with self.assertRaises(lock.LockError):
            lock.acquire_lock()
        self.assertEqual(target.read_text(), "keep\n")

    @unittest.skipIf(os.geteuid() == 0, "root opens any file")
    def test_unopenable_lock_file_is_an_error_not_held(self):
        self.path.write_text("")
        self.path.chmod(0o444)
        with self.assertRaises(lock.LockError):
            lock.acquire_lock()


if __name__ == "__main__":
    unittest.main()
