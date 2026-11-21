import unittest
from unittest import mock

from tools import system_paths


class SystemKindTest(unittest.TestCase):
    def _kind(self, platform, nixos_marker):
        def exists(path):
            return nixos_marker and path == "/etc/NIXOS"

        with (
            mock.patch.object(system_paths.sys, "platform", platform),
            mock.patch.object(system_paths.os.path, "exists", side_effect=exists),
        ):
            return system_paths.system_kind(), system_paths.system_path("git")

    def test_darwin_ignores_nixos_marker(self):
        self.assertEqual(self._kind("darwin", True), ("darwin", "/usr/bin/git"))

    def test_nixos_marker_picks_system_profile(self):
        self.assertEqual(self._kind("linux", True), ("nixos", "/run/current-system/sw/bin/git"))

    def test_other_linux_uses_usr_bin(self):
        self.assertEqual(self._kind("linux", False), ("linux", "/usr/bin/git"))


class LinuxTableTest(unittest.TestCase):
    def test_arch_system_tools_are_listed(self):
        with (
            mock.patch.object(system_paths.sys, "platform", "linux"),
            mock.patch.object(system_paths.os.path, "exists", return_value=False),
        ):
            for name in ("systemctl", "loginctl", "udevadm", "pacman"):
                self.assertEqual(system_paths.system_path(name), f"/usr/bin/{name}")
            for name in ("useradd", "usermod", "userdel", "groupadd"):
                self.assertEqual(system_paths.system_path(name), f"/usr/sbin/{name}")
            self.assertIsNone(system_paths.system_path("brew"))

    def test_unknown_name_names_the_platform(self):
        with (
            mock.patch.object(system_paths.sys, "platform", "linux"),
            mock.patch.object(system_paths.os.path, "exists", return_value=False),
        ):
            with self.assertRaises(KeyError) as cm:
                system_paths.system_bin("brew")
        self.assertIn("on linux", str(cm.exception))

    def test_missing_binary_is_not_found(self):
        with (
            mock.patch.object(system_paths.sys, "platform", "linux"),
            mock.patch.object(system_paths.os.path, "exists", return_value=False),
        ):
            with self.assertRaises(FileNotFoundError):
                system_paths.system_bin("pacman")
            self.assertIsNone(system_paths.system_bin_optional("pacman"))


if __name__ == "__main__":
    unittest.main()
