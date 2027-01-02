import contextlib
import copy
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tools import cli
from tools.diff import _diff_uv, _print_sections, show_diff
from tools.user import files
from tools.user import uv as uv_section
from tools.user.pins import PINNED_ROW
from tools.user.uv import _uv_commit_spec, install_uv_packages, plan_installs

REPO = "git+https://github.com/ivankovnatsky/tools"
PATHS = {"uv": "/uv", "uvBin": "/bin", "uvToolDir": "/tooldir"}


class UvCommitSpecTest(unittest.TestCase):
    def test_plain_source(self):
        self.assertEqual(_uv_commit_spec(REPO, "abc"), f"{REPO}@abc")

    def test_ref_goes_before_fragment(self):
        self.assertEqual(
            _uv_commit_spec(f"{REPO}#subdirectory=packages/gh-pr", "abc"),
            f"{REPO}@abc#subdirectory=packages/gh-pr",
        )

    def test_at_in_path_is_kept(self):
        self.assertEqual(
            _uv_commit_spec("git+https://h/o@x/r#subdirectory=p", "abc"),
            "git+https://h/o@x/r@abc#subdirectory=p",
        )

    def test_local_path_with_at(self):
        self.assertEqual(_uv_commit_spec("/Users/a@b/pkg", "abc"), "/Users/a@b/pkg@abc")

    def test_ssh_userinfo_is_kept(self):
        self.assertEqual(
            _uv_commit_spec("git+ssh://git@github.com/o/r#subdirectory=x", "abc"),
            "git+ssh://git@github.com/o/r@abc#subdirectory=x",
        )


class UvInstallTest(unittest.TestCase):
    def test_installs_fragment_source_with_ref_before_fragment(self):
        source = f"{REPO}#subdirectory=packages/gh-pr"
        packages = {"gh-pr": {"source": source, "commit": "abc"}}
        state = {}
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
            self.assertTrue(install_uv_packages(packages, PATHS, state))
        cmd = run.call_args[0][0]
        self.assertEqual(
            cmd,
            [
                "/uv/uv",
                "tool",
                "install",
                f"{REPO}@abc#subdirectory=packages/gh-pr",
                "--managed-python",
            ],
        )
        self.assertEqual(state["uv"]["packages"]["gh-pr"]["source"], source)
        self.assertEqual(state["uv"]["packages"]["gh-pr"]["commit"], "abc")

    def test_unchanged_pinned_package_is_not_reinstalled(self):
        source = f"{REPO}#subdirectory=packages/gh-pr"
        packages = {"gh-pr": {"source": source, "commit": "abc"}}
        state = {
            "uv": {
                "context": "/bin|/tooldir",
                "packages": {
                    "gh-pr": {
                        "installed": True,
                        "version": "latest",
                        "source": source,
                        "commit": "abc",
                    }
                },
            }
        }
        with mock.patch("tools.user.uv.run_command") as run:
            self.assertTrue(install_uv_packages(packages, PATHS, state))
        run.assert_not_called()


class UvBinaryTest(unittest.TestCase):
    def test_missing_declared_binary_is_force_reinstalled(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            paths = {**PATHS, "uvBin": bin_dir}
            (Path(bin_dir) / "ruff").touch()
            packages = {"ruff": {"binary": "ruff"}, "osxphotos": {"binary": "osxphotos"}}
            state = {"uv": {"context": f"{bin_dir}|/tooldir", "packages": {}}}
            for pkg in packages:
                state["uv"]["packages"][pkg] = {
                    "installed": True,
                    "version": "latest",
                    "source": "",
                }
            with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
                self.assertTrue(install_uv_packages(packages, paths, state))
            self.assertEqual(
                [c.args[0] for c in run.call_args_list],
                [["/uv/uv", "tool", "install", "osxphotos", "--force", "--managed-python"]],
            )


class UvVenvPythonTest(unittest.TestCase):
    NIX_HOME = "/nix/store/abc-python3-3.13.9/bin"

    def _run(self, homes, packages):
        """(preview rows, install commands) with venvs whose pyvenv.cfg home is ``homes``."""
        with tempfile.TemporaryDirectory() as tool_dir:
            for name, home in homes.items():
                (Path(tool_dir) / name).mkdir()
                (Path(tool_dir) / name / "pyvenv.cfg").write_text(f"home = {home}\nuv = 0.11\n")
            paths = {**PATHS, "uvToolDir": tool_dir}
            state = {"uv": {"context": f"/bin|{tool_dir}", "packages": {}}}
            for pkg in packages:
                state["uv"]["packages"][pkg] = {
                    "installed": True,
                    "version": "latest",
                    "source": "",
                }
            real_isdir = os.path.isdir
            nix_exists = mock.patch(
                "tools.user.uv.os.path.isdir",
                side_effect=lambda p: p == self.NIX_HOME or real_isdir(p),
            )
            with nix_exists:
                changes = _diff_uv(packages, paths, state)
                with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
                    self.assertTrue(install_uv_packages(packages, paths, state))
        return changes, [c.args[0] for c in run.call_args_list]

    def test_live_nix_python_is_reinstalled_on_managed_python(self):
        with tempfile.TemporaryDirectory() as live:
            changes, cmds = self._run({"ok": live, "nix": self.NIX_HOME}, {"ok": {}, "nix": {}})
        self.assertEqual(changes, ["  ~ reinstall nix (venv python missing or in /nix/store)"])
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "nix", "--force", "--managed-python"]]
        )

    def test_missing_python_is_reinstalled_and_no_venv_is_left_alone(self):
        changes, cmds = self._run({"gone": "/nonexistent/python/bin"}, {"gone": {}, "no-venv": {}})
        self.assertEqual(changes, ["  ~ reinstall gone (venv python missing or in /nix/store)"])
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "gone", "--force", "--managed-python"]]
        )

    def test_venv_dir_uses_normalized_package_name(self):
        changes, cmds = self._run({"foo-bar-baz": self.NIX_HOME}, {"Foo_Bar.baz": {}})
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "Foo_Bar.baz", "--force", "--managed-python"]]
        )

    def test_inherited_python_preference_does_not_reach_uv(self):
        inherited = {"UV_PYTHON_PREFERENCE": "only-managed", "UV_NO_MANAGED_PYTHON": "1"}
        with (
            mock.patch.dict(os.environ, inherited),
            mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run,
        ):
            self.assertTrue(install_uv_packages({"ruff": {}}, PATHS, {}))
        env = run.call_args.args[1]
        self.assertNotIn("UV_PYTHON_PREFERENCE", env)
        self.assertNotIn("UV_NO_MANAGED_PYTHON", env)

    def test_fresh_install_uses_managed_python(self):
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
            self.assertTrue(install_uv_packages({"ruff": {}}, PATHS, {}))
        self.assertEqual(
            run.call_args.args[0], ["/uv/uv", "tool", "install", "ruff", "--managed-python"]
        )


class UvUpdateTest(unittest.TestCase):
    def test_unpinned_packages_upgrade_only_with_update(self):
        packages = {"loose": {}, "pinned": {"version": "1.0.0"}}
        for update, expected in ((False, []), (True, [["/uv/uv", "tool", "upgrade", "loose"]])):
            state = {"uv": {"context": "/bin|/tooldir", "packages": {}}}
            for pkg, info in packages.items():
                state["uv"]["packages"][pkg] = {
                    "installed": True,
                    "version": "latest",
                    "source": "",
                    **info,
                }
            with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
                self.assertTrue(install_uv_packages(packages, PATHS, state, update))
            self.assertEqual([c.args[0] for c in run.call_args_list], expected)


class LocalCheckoutTest(unittest.TestCase):
    UNIT = "launchd:org.example.svc"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(os.path.realpath(self._tmp.name))
        self.repo = tmp / "repo"
        self.tool_dir = tmp / "tools"
        self.paths = {**PATHS, "uvToolDir": str(self.tool_dir)}
        self.write("packages/a/a.py", "a = 1\n")
        self.write(
            "packages/a/pyproject.toml",
            '[tool.hatch.build.targets.wheel.force-include]\n"../shared/x.py" = "x.py"\n',
        )
        self.write("packages/b/b.py", "b = 1\n")
        self.write("packages/shared/x.py", "x = 1\n")
        self.write("packages/shared/y.py", "y = 1\n")
        self.installed = self.commit()

    def git(self, *args):
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        out = subprocess.run(
            [*cmd, *args], cwd=self.repo, check=True, capture_output=True, text=True
        )
        return out.stdout.strip()

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        if not (self.repo / ".git").exists():
            self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def head(self):
        return self.git("rev-parse", "HEAD")

    def source(self, subdirectory="packages/a"):
        base = f"git+file://{self.repo}"
        return f"{base}#subdirectory={subdirectory}" if subdirectory else base

    def record(self, pkg, commit, url=None, subdirectory="packages/a"):
        dist = self.tool_dir / pkg / "lib" / "python3.14" / "site-packages" / f"{pkg}-0.1.dist-info"
        dist.mkdir(parents=True)
        data = {
            "url": url or f"file://{self.repo}",
            "vcs_info": {"vcs": "git", "commit_id": commit},
        }
        if subdirectory:
            data["subdirectory"] = subdirectory
        (dist / "direct_url.json").write_text(json.dumps(data))

    def state(self, packages):
        tracked = {
            pkg: {"installed": True, "version": "latest", "source": info["source"]}
            for pkg, info in packages.items()
        }
        return {"uv": {"context": f"/bin|{self.tool_dir}", "packages": tracked}}


class UvUpgradeUnchangedGitTest(LocalCheckoutTest):
    """--update upgrades a git source only when the commit uv installed is stale."""

    def actions(self, packages):
        return plan_installs(packages, self.paths, self.state(packages), True)["actions"]

    def test_unchanged_commit_is_not_upgraded_and_owes_nothing(self):
        self.record("a", self.installed)
        packages = {"a": {"source": self.source(), "restartUnits": [self.UNIT]}}
        state = self.state(packages)
        self.assertEqual(_diff_uv(packages, self.paths, copy.deepcopy(state), True), [])
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
            self.assertTrue(install_uv_packages(packages, self.paths, state, True))
        run.assert_not_called()
        self.assertNotIn("restartUnits", state)

    def test_commit_outside_the_package_is_not_an_upgrade(self):
        self.record("a", self.installed)
        self.write("packages/b/b.py", "b = 2\n")
        self.write("packages/shared/y.py", "y = 2\n")
        self.commit()
        self.assertEqual(self.actions({"a": {"source": self.source()}}), [])

    def test_dirty_working_tree_is_not_an_upgrade(self):
        self.record("a", self.installed)
        self.write("packages/a/a.py", "a = 2\n")
        self.assertEqual(self.actions({"a": {"source": self.source()}}), [])

    def test_changed_subdirectory_upgrades_and_owes_restart(self):
        self.record("a", self.installed)
        self.write("packages/a/a.py", "a = 2\n")
        self.commit()
        packages = {"a": {"source": self.source(), "restartUnits": [self.UNIT]}}
        state = self.state(packages)
        self.assertEqual(
            _diff_uv(packages, self.paths, copy.deepcopy(state), True),
            [
                f"  ~ upgrade a ({self.installed[:7]} -> {self.head()[:7]})",
                f"    notify: {self.UNIT}",
            ],
        )
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(install_uv_packages(packages, self.paths, state, True))
        self.assertEqual(run.call_args.args[0], ["/uv/uv", "tool", "upgrade", "a"])
        self.assertEqual(state["restartUnits"][self.UNIT]["sources"], ["uv/a"])

    def test_changed_force_included_file_upgrades(self):
        self.record("a", self.installed)
        self.write("packages/shared/x.py", "x = 2\n")
        self.commit()
        self.assertEqual(self.actions({"a": {"source": self.source()}}), [("a", "upgrade")])

    def test_whole_repo_source_upgrades_on_any_new_commit(self):
        self.record("root", self.installed, subdirectory="")
        source = self.source(subdirectory="")
        self.assertEqual(self.actions({"root": {"source": source}}), [])
        self.write("packages/b/b.py", "b = 2\n")
        self.commit()
        self.assertEqual(self.actions({"root": {"source": source}}), [("root", "upgrade")])

    def test_unknown_installed_commit_upgrades(self):
        cases = {
            "missing": None,
            "other-url": "file:///elsewhere",
            "not-in-repo": "0" * 40,
        }
        for name, url in cases.items():
            with self.subTest(name):
                if name == "not-in-repo":
                    self.record(name, url)
                    self.write("packages/a/a.py", f"a = '{name}'\n")
                    self.commit()
                elif url:
                    self.record(name, self.installed, url=url)
                packages = {name: {"source": self.source()}}
                self.assertEqual(self.actions(packages), [(name, "upgrade")])

    def test_remote_source_compares_ls_remote(self):
        url = "https://example.invalid/o/r"
        self.record("r", "a" * 40, url=url, subdirectory="p")
        packages = {"r": {"source": f"git+{url}@main#subdirectory=p"}}
        for out, expected in (
            ((0, f"{'a' * 40}\trefs/heads/main\n"), []),
            ((0, f"{'b' * 40}\trefs/heads/main\n"), [("r", "upgrade")]),
            ((128, ""), [("r", "upgrade")]),
        ):
            with mock.patch.object(uv_section, "_git", return_value=out) as git:
                self.assertEqual(self.actions(packages), expected)
            git.assert_called_once_with(["ls-remote", url, "main", "main^{}"])

    def test_annotated_tag_uses_peeled_commit(self):
        def ls_remote(args):
            # Like git: the peeled line only shows when `<ref>^{}` is asked for.
            lines = [f"{'b' * 40}\trefs/tags/v1"]
            if "v1^{}" in args[2:]:
                lines.append(f"{'a' * 40}\trefs/tags/v1^{{}}")
            return 0, "\n".join(lines) + "\n"

        with mock.patch.object(uv_section, "_git", side_effect=ls_remote):
            self.assertEqual(uv_section._remote_commit("https://h/o/r", "v1"), "a" * 40)

    def _sibling_change_actions(self):
        self.record("a", self.installed)
        self.write("packages/b/b.py", "b = 2\n")
        self.commit()
        return self.actions({"a": {"source": self.source()}})

    def test_workspace_sibling_change_upgrades(self):
        sources = "[tool.uv.sources]\nb = { workspace = true }\n"
        cases = {
            "member-source": ("packages/a/pyproject.toml", sources),
            "root-workspace": ("pyproject.toml", '[tool.uv.workspace]\nmembers = ["packages/*"]\n'),
            "root-sources": ("pyproject.toml", '[tool.uv.sources]\nb = { path = "packages/b" }\n'),
            "ancestor-workspace": ("packages/pyproject.toml", "[tool.uv.workspace]\n"),
        }
        for name, (rel, text) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.write(rel, text)
                self.installed = self.commit()
                self.assertEqual(self._sibling_change_actions(), [("a", "upgrade")])

    def test_unrelated_root_pyproject_still_skips(self):
        self.write("pyproject.toml", '[project]\nname = "root"\n')
        self.installed = self.commit()
        self.assertEqual(self._sibling_change_actions(), [])

    def test_bare_parent_path_covers_siblings(self):
        for rel in ("..",):
            with self.subTest(rel):
                self.setUp()
                self.write(
                    "packages/a/pyproject.toml",
                    f'[tool.hatch.build.targets.wheel.force-include]\n"{rel}" = "p"\n',
                )
                self.installed = self.commit()
                self.assertEqual(self._sibling_change_actions(), [("a", "upgrade")])


class UvFollowTest(LocalCheckoutTest):
    """Installed packages behind their local checkout: a note, or with
    `updates: follow` an upgrade on a plain deploy."""

    HINT = "  = deploy --update upgrades what is behind"

    def move_checkout(self):
        self.record("a", self.installed)
        self.write("packages/a/a.py", "a = 2\n")
        self.commit()
        return f"({self.installed[:7]} -> {self.head()[:7]})"

    def rows(self, packages, follow=False):
        return _diff_uv(packages, self.paths, self.state(packages), follow=follow)

    def deploy(self, packages, follow, rc=0):
        state = self.state(packages)
        with mock.patch("tools.user.uv.run_command", return_value=(rc, "", "")) as run:
            with contextlib.redirect_stdout(io.StringIO()):
                ok = install_uv_packages(packages, self.paths, state, follow=follow)
        return ok, [c.args[0][1:] for c in run.call_args_list], state

    def test_behind_is_a_note_and_nothing_runs(self):
        commits = self.move_checkout()
        packages = {"a": {"source": self.source()}}
        rows = self.rows(packages)
        self.assertEqual(rows, [f"  = behind a {commits}", self.HINT])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(_print_sections([("uv", rows)]))
        ok, commands, state = self.deploy(packages, False)
        self.assertTrue(ok)
        self.assertEqual(commands, [])
        self.assertEqual(state, self.state(packages))

    def test_plain_deploy_without_follow_runs_no_git(self):
        self.move_checkout()
        with mock.patch.object(uv_section, "_git_run") as git:
            self.deploy({"a": {"source": self.source()}}, False)
        git.assert_not_called()

    def test_follow_upgrades_what_is_behind_and_owes_restart(self):
        commits = self.move_checkout()
        packages = {"a": {"source": self.source(), "restartUnits": [self.UNIT]}}
        rows = self.rows(packages, follow=True)
        self.assertEqual(rows, [f"  ~ upgrade a {commits}", f"    notify: {self.UNIT}"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(_print_sections([("uv", rows)]))
        ok, commands, state = self.deploy(packages, True)
        self.assertTrue(ok)
        self.assertEqual(commands, [["tool", "upgrade", "a"]])
        self.assertEqual(state["restartUnits"][self.UNIT]["sources"], ["uv/a"])
        self.assertFalse(self.deploy(packages, True, rc=1)[0])

    def test_commit_outside_the_package_is_not_behind(self):
        self.record("a", self.installed)
        self.write("packages/b/b.py", "b = 2\n")
        self.commit()
        packages = {"a": {"source": self.source()}}
        self.assertEqual(self.rows(packages), [])
        self.assertEqual(self.rows(packages, follow=True), [])

    def test_unreadable_is_unknown_and_never_pending(self):
        self.record("a", self.installed)
        self.record("moved", self.installed, url="file:///elsewhere")
        self.record("gone", self.installed, url="file:///nonexistent")
        self.record("dropped", self.installed, subdirectory="packages/zz")
        self.record("rewritten", "0" * 40)
        self.record("rewritten-root", "0" * 40, subdirectory="")
        self.write("packages/a/a.py", "a = 2\n")
        self.commit()
        cases = {
            "none": self.source(),
            "moved": self.source(),
            "rewritten": self.source(),
            "rewritten-root": self.source(subdirectory=""),
            "gone": "git+file:///nonexistent#subdirectory=packages/a",
            "dropped": self.source("packages/zz"),
            "a": f"git+file://{self.repo}@nope#subdirectory=packages/a",
        }
        for pkg, source in cases.items():
            with self.subTest(pkg):
                packages = {pkg: {"source": source}}
                for follow in (False, True):
                    rows = self.rows(packages, follow)
                    self.assertEqual(len(rows), 1, rows)
                    self.assertTrue(rows[0].startswith(f"  = unknown {pkg} ("), rows)
                self.assertEqual(self.deploy(packages, True)[:2], (True, []))

    def test_pinned_is_never_followed(self):
        self.move_checkout()
        self.git("update-ref", "refs/tags/v1", "HEAD")
        base = f"git+file://{self.repo}"
        for info in (
            {"source": self.source(), "commit": self.installed},
            {"source": self.source(), "version": "1.0"},
            {"source": f"{base}@v1#subdirectory=packages/a"},
            {"source": f"{base}@{self.head()}#subdirectory=packages/a"},
            {"source": f"{base}@{self.head()[:10]}#subdirectory=packages/a"},
        ):
            with self.subTest(info):
                state = {"uv": {"context": f"/bin|{self.tool_dir}", "packages": {"a": info}}}
                for follow in (False, True):
                    rows = _diff_uv({"a": info}, self.paths, state, follow=follow)
                    self.assertEqual([r for r in rows if not r.startswith(PINNED_ROW)], [])

    def test_branch_ref_is_followed(self):
        commits = self.move_checkout()
        for branch in ("trunk", "release/stable"):
            self.git("branch", "-M", branch)
            packages = {"a": {"source": f"git+file://{self.repo}@{branch}#subdirectory=packages/a"}}
            with self.subTest(branch):
                self.assertEqual(self.rows(packages, follow=True), [f"  ~ upgrade a {commits}"])

    def test_split_git_source_ref(self):
        for url, ref in (
            ("https://h/o/r", ""),
            ("https://h/o/r", "feat/x"),
            ("ssh://git@h/o/r", ""),
            ("ssh://git@h/o/r", "v1"),
        ):
            source = f"git+{url}" + (f"@{ref}" if ref else "")
            with self.subTest(source):
                self.assertEqual(uv_section._split_git_source(source), (url, ref, ""))

    def test_remote_and_registry_sources_are_left_to_update(self):
        url = "https://example.invalid/o/r"
        self.record("r", "a" * 40, url=url, subdirectory="")
        packages = {"r": {"source": f"git+{url}"}, "ruff": {"source": None}, "jq": {"source": ""}}
        with mock.patch.object(uv_section, "_git_run") as git:
            self.assertEqual(self.rows(packages, follow=True), [])
        git.assert_not_called()

    def test_show_diff_reads_the_setting(self):
        self.move_checkout()
        packages = {"a": {"source": self.source()}}
        state_file = Path(self._tmp.name) / "state.json"
        state_file.write_text(json.dumps(self.state(packages)))
        for updates, clean in ((None, True), ("manual", True), ("follow", False)):
            with self.subTest(updates):
                uv = {"packages": packages, **({"updates": updates} if updates else {})}
                config = {"stateFile": str(state_file), "paths": self.paths, "uv": uv}
                for only in (None, {"uv": frozenset({"a"})}):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(
                            show_diff(config, self._tmp.name, ("uv",), only=only), clean
                        )

    def test_deploy_reads_the_setting(self):
        for updates, follow in ((None, False), ("manual", False), ("follow", True)):
            uv = {"packages": {"x": {}}, **({"updates": updates} if updates else {})}
            with mock.patch.object(cli, "install_uv_packages", return_value=True) as install:
                cli._run_sections({"uv": uv}, "/nonexistent", {}, {}, {"uv"})
            self.assertEqual(install.call_args.args[5], follow)


class UvGitEnvTest(unittest.TestCase):
    def run_git(self, environ, ssh_config=""):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            out = ssh_config if cmd[1:3] == ["config", "--get"] else ""
            return subprocess.CompletedProcess(cmd, 0 if out or cmd[1] != "config" else 1, out, "")

        with mock.patch.dict(os.environ, environ, clear=True):
            with mock.patch.object(uv_section.subprocess, "run", side_effect=fake_run):
                uv_section._git(["ls-remote", "u", "HEAD"])
        cmd, kwargs = calls[-1]
        self.assertEqual(cmd, ["git", "ls-remote", "u", "HEAD"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        return kwargs["env"]

    def test_ssh_runs_in_batch_mode(self):
        env = self.run_git({})
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_existing_ssh_command_is_kept(self):
        env = self.run_git({"GIT_SSH_COMMAND": "ssh -i key"})
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -i key -o BatchMode=yes")

    def test_core_ssh_command_is_kept(self):
        env = self.run_git({}, ssh_config="ssh -i cfgkey\n")
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -i cfgkey -o BatchMode=yes")

    def test_git_ssh_is_left_alone(self):
        env = self.run_git({"GIT_SSH": "/bin/myssh"})
        self.assertNotIn("GIT_SSH_COMMAND", env)


class UvDiffTest(unittest.TestCase):
    def test_missing_binary_preview(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            (Path(bin_dir) / "ruff").touch()
            packages = {"ruff": {"binary": "ruff"}, "osxphotos": {"binary": "osxphotos"}}
            state = {"uv": {"packages": {p: {"installed": True} for p in packages}}}

            changes = _diff_uv(packages, {"uvBin": bin_dir}, state)

        self.assertEqual(changes, ["  ~ reinstall osxphotos (binary osxphotos missing)"])


class UvRestartUnitsTest(unittest.TestCase):
    UNITS = {"restartUnits": ["launchd:org.example.svc"]}

    def owed(self, state):
        return state.get("restartUnits", {}).get("launchd:org.example.svc")

    def test_install_owes_restart(self):
        state = {}
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")):
            self.assertTrue(install_uv_packages({"svc": dict(self.UNITS)}, PATHS, state))
        self.assertEqual(self.owed(state)["sources"], ["uv/svc"])
        self.assertNotIn("restartUnits", state["uv"]["packages"]["svc"])

    def test_failed_install_owes_nothing(self):
        state = {}
        with mock.patch("tools.user.uv.run_command", return_value=(1, "", "err")):
            self.assertFalse(install_uv_packages({"svc": dict(self.UNITS)}, PATHS, state))
        self.assertIsNone(self.owed(state))

    def test_unchanged_owes_nothing_and_upgrade_owes_restart(self):
        state = {"uv": {"packages": {"svc": {"installed": True, "version": "latest"}},
                        "context": "/bin|/tooldir"}}  # fmt: skip
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")):
            self.assertTrue(install_uv_packages({"svc": dict(self.UNITS)}, PATHS, state))
            self.assertIsNone(self.owed(state))
            self.assertTrue(install_uv_packages({"svc": dict(self.UNITS)}, PATHS, state, True))
        self.assertEqual(self.owed(state)["sources"], ["uv/svc"])

    def test_invalid_restart_units_is_an_error(self):
        state = {}
        with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
            self.assertFalse(
                install_uv_packages({"svc": {"restartUnits": "launchd:x"}}, PATHS, state)
            )
        run.assert_not_called()
        self.assertNotIn("restartUnits", state)


class UvFilesTakeoverTest(unittest.TestCase):
    """uv takes over an undeclared, unmodified `files` copy in uvBin."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bin = self._tmp.name
        self.paths = {**PATHS, "uvBin": self.bin}
        self.target = str(Path(self.bin) / "claude-statusline")
        Path(self.target).write_text("#!/bin/sh\n")
        self.state = {"files": {self.target: files.record_for(self.target, "", False)}}
        self.packages = {"claude-statusline": {"binary": "claude-statusline"}}

    def tearDown(self):
        self._tmp.cleanup()

    def deploy(self, declared=(), trash=None, rc=0, conflicts=None):
        def fake_trash(path):
            Path(path).unlink()
            return True

        with (
            mock.patch("tools.user.files.remove_managed", side_effect=trash or fake_trash) as t,
            mock.patch("tools.user.uv.run_command", return_value=(rc, "", "")) as run,
        ):
            ok = install_uv_packages(
                self.packages,
                self.paths,
                self.state,
                False,
                files.Declared(list(declared), [], conflicts),
            )
        return ok, t, [c.args[0] for c in run.call_args_list]

    def test_undeclared_unmodified_copy_is_trashed_and_installed(self):
        ok, trash, cmds = self.deploy()
        self.assertTrue(ok)
        trash.assert_called_once_with(self.target)
        self.assertEqual(self.state["files"], {})
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "claude-statusline", "--managed-python"]]
        )

    def test_still_declared_is_left_alone(self):
        ok, trash, cmds = self.deploy(declared=[self.target], rc=2)
        self.assertFalse(ok)
        trash.assert_not_called()
        self.assertIn(self.target, self.state["files"])
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "claude-statusline", "--managed-python"]]
        )

    def test_edited_copy_is_left_alone(self):
        Path(self.target).write_text("#!/bin/sh\necho mine\n")
        _, trash, cmds = self.deploy(rc=2)
        trash.assert_not_called()
        self.assertEqual(len(cmds), 1)

    def test_foreign_file_is_left_alone(self):
        self.state = {}
        _, trash, cmds = self.deploy(rc=2)
        trash.assert_not_called()
        self.assertEqual(
            cmds, [["/uv/uv", "tool", "install", "claude-statusline", "--managed-python"]]
        )

    def test_path_links_manage_is_left_alone(self):
        conflicts = mock.Mock(**{"managed_reason.return_value": "inside a links target"})
        _, trash, cmds = self.deploy(rc=2, conflicts=conflicts)
        trash.assert_not_called()
        self.assertIn(self.target, self.state["files"])
        conflicts.managed_reason.assert_any_call(self.target)

    def test_same_file_as_declared_path_is_left_alone(self):
        alias = str(Path(self.bin) / "alias")
        os.link(self.target, alias)
        _, trash, _ = self.deploy(declared=[alias], rc=2)
        trash.assert_not_called()

    def test_failed_trash_skips_install_and_keeps_record(self):
        ok, _, cmds = self.deploy(trash=OSError("nope"))
        self.assertFalse(ok)
        self.assertEqual(cmds, [])
        self.assertIn(self.target, self.state["files"])
        self.assertNotIn("claude-statusline", self.state["uv"].get("packages", {}))

    def test_without_files_declared_nothing_is_taken_over(self):
        with (
            mock.patch("tools.user.files.remove_managed") as trash,
            mock.patch("tools.user.uv.run_command", return_value=(2, "", "")),
        ):
            install_uv_packages(self.packages, self.paths, self.state)
        trash.assert_not_called()

    def test_preview_row(self):
        changes = _diff_uv(
            self.packages, self.paths, self.state, files_declared=files.Declared([], [])
        )
        self.assertEqual(changes[0], f"  ~ take over {self.target} from files (old copy deleted)")
        self.assertEqual(_diff_uv(self.packages, self.paths, self.state)[:1], changes[1:2])

    def test_preview_lists_takeover_once(self):
        state_file = Path(self._tmp.name) / "state.json"
        state_file.write_text(json.dumps(self.state))
        config = {
            "stateFile": str(state_file),
            "paths": self.paths,
            "uv": {"packages": self.packages},
            "files": [],
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            show_diff(config, self._tmp.name, ("uv", "files"))
        self.assertIn(f"take over {self.target}", out.getvalue())
        self.assertNotIn(f"- remove {self.target}", out.getvalue())

    def test_unit_error_skips_takeover_in_preview_and_deploy(self):
        self.packages["claude-statusline"]["restartUnits"] = "launchd:x"
        changes = _diff_uv(
            self.packages, self.paths, self.state, files_declared=files.Declared([], [])
        )
        self.assertNotIn(f"  ~ take over {self.target} from files (old copy deleted)", changes)
        ok, trash, cmds = self.deploy()
        self.assertFalse(ok)
        trash.assert_not_called()
        self.assertEqual(cmds, [])
        self.assertIn(self.target, self.state["files"])


class UvCliFilesDeclaredTest(unittest.TestCase):
    def run_sections(self, view):
        config = {"uv": {"packages": {"x": {}}}, "files": []}
        with mock.patch.object(cli, "install_uv_packages", return_value=True) as install:
            cli._run_sections(config, "/nonexistent", {}, {}, {"uv"}, view=view)
        return install.call_args.args[4]

    def test_full_run_passes_declared_targets(self):
        self.assertEqual(self.run_sections(None).targets, [])

    def test_only_run_skips_takeover(self):
        self.assertIsNone(self.run_sections(mock.Mock(**{"merged.return_value": {}})))


class UvToolDirMovedTest(unittest.TestCase):
    def test_entry_point_from_old_tool_dir_is_forced(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, old, new = (str(Path(root) / d) for d in ("bin", "old", "new"))
            Path(bin_dir).mkdir()
            (Path(old) / "ruff" / "bin").mkdir(parents=True)
            (Path(old) / "ruff" / "bin" / "ruff").touch()
            (Path(bin_dir) / "ruff").symlink_to(Path(old) / "ruff" / "bin" / "ruff")
            (Path(bin_dir) / "foreign").touch()
            packages = {"ruff": {"binary": "ruff"}, "foreign": {"binary": "foreign"}}
            state = {
                "uv": {
                    "context": f"{bin_dir}|{old}",
                    "packages": {p: {"installed": True, "version": "latest"} for p in packages},
                }
            }
            paths = {"uv": "/uv", "uvBin": bin_dir, "uvToolDir": new}
            with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
                self.assertTrue(install_uv_packages(packages, paths, state))
        self.assertCountEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["/uv/uv", "tool", "install", "ruff", "--force", "--managed-python"],
                ["/uv/uv", "tool", "install", "foreign", "--managed-python"],
            ],
        )
        self.assertEqual(state["uv"]["context"], f"{bin_dir}|{new}")

    def test_failed_install_keeps_force_for_next_run(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, old, new = (str(Path(root) / d) for d in ("bin", "old", "new"))
            Path(bin_dir).mkdir()
            (Path(old) / "ruff" / "bin").mkdir(parents=True)
            (Path(old) / "ruff" / "bin" / "ruff").touch()
            (Path(bin_dir) / "ruff").symlink_to(Path(old) / "ruff" / "bin" / "ruff")
            packages = {"ruff": {"binary": "ruff"}}
            state = {"uv": {"context": f"{bin_dir}|{old}", "packages": {"ruff": {}}}}
            paths = {"uv": "/uv", "uvBin": bin_dir, "uvToolDir": new}
            force = ["/uv/uv", "tool", "install", "ruff", "--force", "--managed-python"]
            with mock.patch("tools.user.uv.run_command", return_value=(1, "", "x")) as run:
                self.assertFalse(install_uv_packages(packages, paths, state))
            self.assertEqual(run.call_args.args[0], force)
            self.assertEqual(state["uv"]["oldToolDirs"], [old])
            (Path(new) / "ruff" / "bin").mkdir(parents=True)
            (Path(new) / "ruff" / "bin" / "ruff").touch()

            def install(cmd, env):
                (Path(bin_dir) / "ruff").unlink()
                (Path(bin_dir) / "ruff").symlink_to(Path(new) / "ruff" / "bin" / "ruff")
                return 0, "", ""

            with mock.patch("tools.user.uv.run_command", side_effect=install) as run:
                self.assertTrue(install_uv_packages(packages, paths, state))
            self.assertEqual(run.call_args.args[0], force)
            self.assertNotIn("oldToolDirs", state["uv"])

    def test_bin_only_move_does_not_force_current_tool_dir(self):
        with tempfile.TemporaryDirectory() as root:
            old_bin, bin_dir, tools = (str(Path(root) / d) for d in ("old-bin", "bin", "tools"))
            Path(bin_dir).mkdir()
            (Path(tools) / "ruff" / "bin").mkdir(parents=True)
            (Path(tools) / "ruff" / "bin" / "ruff").touch()
            (Path(bin_dir) / "ruff").symlink_to(Path(tools) / "ruff" / "bin" / "ruff")
            packages = {"ruff": {"binary": "ruff"}}
            state = {
                "uv": {
                    "context": f"{old_bin}|{tools}",
                    "oldToolDirs": [tools],
                    "packages": {"ruff": {"installed": True, "version": "latest"}},
                }
            }
            paths = {"uv": "/uv", "uvBin": bin_dir, "uvToolDir": tools}
            with mock.patch("tools.user.uv.run_command", return_value=(0, "", "")) as run:
                self.assertTrue(install_uv_packages(packages, paths, state))
        self.assertEqual(
            run.call_args.args[0], ["/uv/uv", "tool", "install", "ruff", "--managed-python"]
        )
        self.assertNotIn("oldToolDirs", state["uv"])


class FakeRunner:
    """Holds each command until ``jobs`` of them run at once (or 0.2s),
    so a sequential deploy shows a peak of 1. ``delays`` finish earlier commands later."""

    def __init__(self, jobs, fail=(), delays=None):
        self.jobs, self.fail, self.delays = jobs, set(fail), delays or {}
        self.lock = threading.Lock()
        self.full = threading.Event()
        self.running = self.peak = 0
        self.finished = []

    def __call__(self, cmd, env=None, cwd=None):
        pkg = cmd[3]
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
            if self.running >= self.jobs:
                self.full.set()
        self.full.wait(0.2)
        time.sleep(self.delays.get(pkg, 0))
        with self.lock:
            self.running -= 1
            self.finished.append(pkg)
        return (1, "", f"{pkg} broke") if pkg in self.fail else (0, "", "")


class UvParallelTest(unittest.TestCase):
    UNITS = {"restartUnits": ["launchd:org.example.svc"]}
    NAMES = ["a", "b", "c", "d", "e"]

    def deploy(self, runner, jobs, state=None):
        packages = {name: dict(self.UNITS) for name in self.NAMES}
        state = {} if state is None else state
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": str(jobs)}),
            mock.patch("tools.user.uv.run_command", runner),
            contextlib.redirect_stdout(out),
        ):
            ok = install_uv_packages(packages, PATHS, state)
        return ok, state, out.getvalue()

    def test_installs_run_concurrently_up_to_the_bound(self):
        runner = FakeRunner(jobs=5)
        ok, state, _ = self.deploy(runner, jobs=2)
        self.assertTrue(ok)
        self.assertEqual(runner.peak, 2)
        self.assertEqual(list(state["uv"]["packages"]), self.NAMES)

    def test_one_job_runs_sequentially(self):
        runner = FakeRunner(jobs=2)
        self.assertTrue(self.deploy(runner, jobs=1)[0])
        self.assertEqual(runner.peak, 1)

    def test_results_apply_in_declared_order(self):
        # "a" finishes last, yet logs, state and restart sources follow config order.
        runner = FakeRunner(jobs=5, delays={"a": 0.1})
        ok, state, out = self.deploy(runner, jobs=5)
        self.assertTrue(ok)
        self.assertEqual(runner.finished[-1], "a")
        installed = [line.split(": ")[1] for line in out.splitlines() if "Installed:" in line]
        self.assertEqual([re.sub(r"\x1b\[[0-9;]*m", "", n) for n in installed], self.NAMES)
        self.assertEqual(list(state["uv"]["packages"]), self.NAMES)
        owed = state["restartUnits"]["launchd:org.example.svc"]
        self.assertEqual(owed["sources"], [f"uv/{n}" for n in self.NAMES])

    def test_failed_install_does_not_stop_others(self):
        runner = FakeRunner(jobs=3, fail={"b", "d"})
        ok, state, out = self.deploy(runner, jobs=3)
        self.assertFalse(ok)
        self.assertCountEqual(runner.finished, self.NAMES)
        self.assertEqual(list(state["uv"]["packages"]), ["a", "c", "e"])
        owed = state["restartUnits"]["launchd:org.example.svc"]
        self.assertEqual(owed["sources"], ["uv/a", "uv/c", "uv/e"])
        self.assertIn("b broke", out)
        self.assertIn("d broke", out)

    def test_shared_executable_installs_in_config_order(self):
        # "b" and "d" both expose `shared`: the batch runs one at a time.
        packages = {name: dict(self.UNITS) for name in self.NAMES}
        packages["b"]["binary"] = packages["d"]["binary"] = "shared"
        runner = FakeRunner(jobs=5)
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "5"}),
            mock.patch("tools.user.uv.run_command", runner),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(install_uv_packages(packages, PATHS, {}))
        self.assertEqual(runner.peak, 1)
        self.assertEqual(runner.finished, self.NAMES)

    def test_interrupt_keeps_finished_installs(self):
        def runner(cmd, env=None, cwd=None):
            if cmd[3] == "c":
                raise KeyboardInterrupt
            return 0, "", ""

        for jobs in (1, 2):
            state = {}
            with self.assertRaises(KeyboardInterrupt):
                self.deploy(runner, jobs=jobs, state=state)
            done = list(state["uv"]["packages"])
            # Run concurrently, d and e may have finished too, and are kept if so.
            self.assertEqual(done[:2], ["a", "b"])
            self.assertLessEqual(set(done[2:]), {"d", "e"} if jobs > 1 else set())
            owed = state["restartUnits"]["launchd:org.example.svc"]
            self.assertEqual(owed["sources"], [f"uv/{n}" for n in done])

    def test_uv_lock_timeout_is_raised_unless_set(self):
        runner = mock.Mock(return_value=(0, "", ""))
        with mock.patch("tools.user.uv.run_command", runner):
            install_uv_packages({"ruff": {}}, PATHS, {})
        self.assertEqual(runner.call_args.args[1]["UV_LOCK_TIMEOUT"], "3600")
        with (
            mock.patch.dict(os.environ, {"UV_LOCK_TIMEOUT": "60"}),
            mock.patch("tools.user.uv.run_command", runner),
        ):
            install_uv_packages({"ruff": {}}, PATHS, {})
        self.assertEqual(runner.call_args.args[1]["UV_LOCK_TIMEOUT"], "60")


if __name__ == "__main__":
    unittest.main()
