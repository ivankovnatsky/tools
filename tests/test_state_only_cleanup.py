"""A section dropped from config but still holding records must reach its reconciler on
deploy, or what it installed is orphaned for good. Every section in the registry needs a
row here, so a new section fails until its records-only case is covered."""

import contextlib
import unittest
from unittest import mock

from tools import cli, privilege
from tools.config import SECTIONS
from tools.state import ROOT_KEY

PKG = {"packages": {"a": {}}}

# section: (records it keeps, `cli` attribute that cleans them up)
USER_CLEANUP = {
    "bun": ({"bun": PKG}, "install_bun_packages"),
    "npm": ({"npm": PKG}, "install_npm_packages"),
    "uv": ({"uv": PKG}, "install_uv_packages"),
    "go": ({"go": PKG}, "install_go_packages"),
    "cargo": ({"cargo": PKG}, "install_cargo_packages"),
    "pi": ({"pi": PKG}, "install_pi_packages"),
    "mcp": ({"mcp": {"servers": {"s": {}}}}, "install_mcp_servers"),
    "curlShell": ({"curlShell": {"installed": ["https://x/i.sh"]}}, "install_curl_shell_scripts"),
    "gitRepos": ({"gitRepos": {"installed": ["/r"]}}, "install_git_repos"),
    "sops": ({"sops": {"installed": {"/s": {}}}}, "secrets_flow.deploy_sops"),
    "templates": ({"templates": {"installed": {"/t": {}}}}, "secrets_flow.deploy_templates"),
    "files": ({"files": {"/f": {}}}, "install_files"),
    "fetch": ({"fetch": {"installed": {"/f": {}}}}, "install_fetch"),
    "env": ({"env": {"files": ["/e"]}}, "install_env"),
    "skills": ({"skills": {"installed": {"s": {}}}}, "install_skills"),
    "links": ({"links": {"installed": {"/l": "/s"}}}, "install_links"),
    "brew": ({"brew": {"brews": ["a"]}}, "install_brew_packages"),
    "ollamaModels": ({"ollamaModels": {"models": ["m"]}}, "install_ollama_models"),
    "flatpak": ({"flatpak": {"packages": ["p"]}}, "install_flatpak_packages"),
    "pacman": ({ROOT_KEY: {"pacman": {"installed": ["p"]}}}, "install_pacman"),
    "settingsctl": ({"settingsctl": {"fullDiskAccess": ["/A.app"]}}, "install_settingsctl"),
    "users": ({ROOT_KEY: {"users": {"created": {"g": {}}}}}, "install_users"),
    "plist": ({"plist": {"managed": {"/p": {}}}}, "install_plist"),
    "launchd": ({"launchd": {"services": {"l": {}}}}, "install_launchd"),
    "systemd": ({"systemd": {"u": {}}}, "systemd_section.install_systemd"),
    "defaults": ({"defaults": {"managed": {"user": {"d": {}}}}}, "install_defaults"),
    "dock": ({"dock": {"sections": {"apps": []}}}, "install_dock"),
    "mgmt": ({"mgmt": {"forgejo": {}}}, "release_mgmt"),
    "ini": ({"ini": {"managed": {"/i": {"G": {"k": {}}}}}}, "install_ini"),
}

ROOT_CLEANUP = {
    "pacman": ({"pacman": {"installed": ["p"]}}, "install_pacman"),
    "files": ({"files": {"/etc/f": {}}}, "install_files"),
    "users": ({"users": {"created": {"g": {}}}}, "install_users"),
    "sops": ({"sops": {"installed": {"/etc/s": {}}}}, "secrets_flow.deploy_system"),
    "templates": ({"templates": {"installed": {"/etc/t": {}}}}, "secrets_flow.deploy_system"),
    "settingsctl": (
        {"settingsctl": {"previous": {"k": {"prior": 1, "written": 2}}}},
        "install_settingsctl",
    ),
    "launchd": ({"launchd": {"services": {"d": {}}}}, "install_launchd"),
    "systemd": ({"systemd": {"u": {}}}, "systemd_section.install_systemd"),
    "defaults": ({"defaults": {"managed": {"system": {"d": {}}}}}, "install_defaults"),
}

# Sections that record nothing, so there is nothing to clean up once dropped.
STATELESS = {"nixDarwin"}


def _target(name):
    owner = cli
    *path, attr = name.split(".")
    for part in path:
        owner = getattr(owner, part)
    return owner, attr


class StateOnlyCleanupTest(unittest.TestCase):
    def _deploy(self, state, scope, cleanup, root):
        owner, attr = _target(cleanup)
        with contextlib.ExitStack() as stack:
            for name in ("migrate_state_file", "save_state", "state_lock", "snapshot_state"):
                stack.enter_context(mock.patch.object(cli, name))
            stack.enter_context(mock.patch.object(cli, "load_json", return_value=state))
            stack.enter_context(mock.patch.object(cli, "run_restarts"))
            stack.enter_context(mock.patch.object(cli, "env_export_process"))
            fn = stack.enter_context(mock.patch.object(owner, attr, return_value=True))
            cli._deploy({}, "/tmp", scope, root=root)
        return fn

    def test_registry_is_covered(self):
        self.assertEqual(set(USER_CLEANUP) | STATELESS, set(SECTIONS))
        root = set(privilege.ROOT_SECTIONS) - STATELESS
        self.assertEqual(set(ROOT_CLEANUP), root)

    def test_dropped_section_with_records_runs_its_cleanup(self):
        cases = [(s, False, *USER_CLEANUP[s]) for s in SECTIONS if s not in STATELESS]
        cases += [(s, True, *ROOT_CLEANUP[s]) for s in privilege.ROOT_SECTIONS if s in ROOT_CLEANUP]
        for section, root, records, cleanup in cases:
            for scope in ((), (section,)):
                with self.subTest(section=section, root=root, scope=scope):
                    state = {ROOT_KEY: records} if root else records
                    fn = self._deploy(state, scope, cleanup, root)
                    self.assertTrue(fn.called, f"{cleanup} not called for {section}")


if __name__ == "__main__":
    unittest.main()
