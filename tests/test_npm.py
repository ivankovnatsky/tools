import contextlib
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tools.diff import _diff_npm
from tools.user import npm as npm_mod
from tools.user.npm import install_npm_packages


class NpmNoOpStateTest(unittest.TestCase):
    def test_noop_sync_sheds_legacy_binary_field(self):
        # A package already installed at the declared version needs no
        # install/removal, so npm is never shelled out to. State should still
        # be rewritten to drop a legacy "binary" field carried from old runs.
        with tempfile.TemporaryDirectory() as temp_dir:
            # Point npmBin at a dir that doesn't exist so postInstall/subpackage
            # probes are skipped and no external command runs.
            paths = {
                "nodejs": str(Path(temp_dir) / "nonexistent"),
                "npmBin": str(Path(temp_dir) / "nonexistent" / "bin"),
            }
            state = {
                "npm": {
                    "packages": {
                        "@steipete/summarize": {
                            "installed": True,
                            "version": "latest",
                            "subpackages": {},
                            "postInstall": "",
                            "binary": "summarize",
                        }
                    }
                }
            }
            packages = {"@steipete/summarize": {}}

            result = install_npm_packages(packages, paths, state, {})

            self.assertTrue(result)
            entry = state["npm"]["packages"]["@steipete/summarize"]
            self.assertNotIn("binary", entry)
            self.assertTrue(entry["installed"])
            self.assertEqual(entry["version"], "latest")


class NpmPartialFailureTest(unittest.TestCase):
    def test_install_failure_still_records_removals(self):
        # `npm uninstall -g` already succeeded; an early return on the later
        # install failure would keep the removed package in state and put the
        # next runs in a permanent retry loop.
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1] == "uninstall":
                return 0, "", ""
            return 1, "", "boom"

        paths = {"nodejs": "/n", "npmBin": "/nonexistent/bin"}
        state = {
            "npm": {
                "packages": {
                    "old": {"installed": True, "version": "latest"},
                }
            }
        }

        with mock.patch.object(npm_mod, "run_command", fake_run):
            result = install_npm_packages({"new": {}}, paths, state, {})

        self.assertFalse(result)
        self.assertNotIn("old", state["npm"]["packages"])
        self.assertNotIn("new", state["npm"]["packages"])

    def test_failed_subpackage_bump_is_retried(self):
        def fake_run(cmd, env=None, cwd=None):
            return (1, "", "boom") if cmd[1:3] == ["install", "--save=false"] else (0, "", "")

        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = Path(temp_dir) / "bin"
            (Path(temp_dir) / "lib" / "node_modules" / "pkg" / "node_modules" / "sub").mkdir(
                parents=True
            )
            paths = {"nodejs": "/n", "npmBin": str(bin_dir)}
            old = {"sub": {"version": "1.0"}}
            state = {
                "npm": {
                    "prefix": str(bin_dir),
                    "packages": {
                        "pkg": {
                            "installed": True,
                            "version": "latest",
                            "subpackages": old,
                            "postInstall": "",
                        }
                    },
                }
            }
            packages = {"pkg": {"subpackages": {"sub": {"version": "2.0"}}}}

            with mock.patch.object(npm_mod, "run_command", fake_run):
                self.assertFalse(install_npm_packages(packages, paths, state, {}))

        self.assertEqual(state["npm"]["packages"]["pkg"]["subpackages"], old)

    def test_concurrent_subpackage_installs_keep_order_and_survive_a_failure(self):
        pkgs = ("a", "b", "c")
        started = threading.Barrier(3, timeout=5)

        def fake_run(cmd, env=None, cwd=None):
            if cmd[1:3] != ["install", "--save=false"]:
                return 0, "", ""
            started.wait()  # all three install at once
            name = os.path.basename(cwd)
            if name == "a":
                threading.Event().wait(0.1)
            return (1, "", "boom") if name == "b" else (0, "", "")

        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = Path(temp_dir) / "bin"
            for pkg in pkgs:
                (Path(temp_dir) / "lib" / "node_modules" / pkg).mkdir(parents=True)
            paths = {"nodejs": "/n", "npmBin": str(bin_dir)}
            entry = {"installed": True, "version": "latest", "subpackages": {}, "postInstall": ""}
            state = {"npm": {"prefix": str(bin_dir), "packages": {p: dict(entry) for p in pkgs}}}
            packages = {p: {"subpackages": {"sub": {"version": "2.0"}}} for p in pkgs}
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}),
                mock.patch.object(npm_mod, "run_command", fake_run),
                contextlib.redirect_stdout(out),
            ):
                self.assertFalse(install_npm_packages(packages, paths, state, {}))

        recorded = {p: e["subpackages"] for p, e in state["npm"]["packages"].items()}
        new = {"sub": {"version": "2.0"}}
        self.assertEqual(recorded, {"a": new, "b": {}, "c": new})
        lines = [line.replace("\033[0m", "")[5:] for line in out.getvalue().splitlines()]
        expected = []
        for pkg in pkgs:
            expected.append(f"Installing subpackages for {pkg}: sub@2.0")
            if pkg == "b":
                expected.append("Failed to install subpackages for b: boom")
            else:
                expected.append(f"Installed subpackages for {pkg}")
        self.assertEqual(lines, expected)

    def test_interrupt_keeps_finished_subpackage_installs(self):
        def fake_run(cmd, env=None, cwd=None):
            if cmd[1:3] == ["install", "--save=false"] and cwd.endswith("b"):
                raise KeyboardInterrupt
            return 0, "", ""

        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = Path(temp_dir) / "bin"
            for pkg in ("a", "b"):
                (Path(temp_dir) / "lib" / "node_modules" / pkg).mkdir(parents=True)
            paths = {"nodejs": "/n", "npmBin": str(bin_dir)}
            entry = {"installed": True, "version": "latest", "subpackages": {}, "postInstall": ""}
            state = {"npm": {"prefix": str(bin_dir), "packages": {p: dict(entry) for p in "ab"}}}
            packages = {p: {"subpackages": {"sub": {"version": "2.0"}}} for p in "ab"}
            with (
                mock.patch.dict(os.environ, {"TOOLS_JOBS": "1"}),
                mock.patch.object(npm_mod, "run_command", fake_run),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(KeyboardInterrupt),
            ):
                install_npm_packages(packages, paths, state, {})

        recorded = {p: e["subpackages"] for p, e in state["npm"]["packages"].items()}
        self.assertEqual(recorded, {"a": {"sub": {"version": "2.0"}}, "b": {}})

    def test_missing_paths_fail_cleanly(self):
        state = {"npm": {"packages": {"x": {"installed": True}}}}

        result = install_npm_packages({}, {}, state, {})

        self.assertFalse(result)


class NpmBinaryTest(unittest.TestCase):
    def test_missing_declared_binary_is_reinstalled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = Path(temp_dir) / "bin"
            bin_dir.mkdir()
            (bin_dir / "codex").touch()
            paths = {"nodejs": "/n", "npmBin": str(bin_dir)}
            packages = {
                "@openai/codex": {"binary": "codex"},
                "@google/gemini-cli": {"binary": "gemini"},
            }
            state = {"npm": {"packages": {}, "prefix": str(bin_dir)}}
            for pkg in packages:
                state["npm"]["packages"][pkg] = {"installed": True, "version": "latest"}
            with mock.patch.object(npm_mod, "run_command", return_value=(0, "", "")) as run:
                self.assertTrue(install_npm_packages(packages, paths, state, {}))
            self.assertEqual(
                [c.args[0] for c in run.call_args_list],
                [["/n/npm", "install", "-g", "@google/gemini-cli"]],
            )


class NpmUpdateTest(unittest.TestCase):
    def test_unpinned_packages_reinstall_only_with_update(self):
        paths = {"nodejs": "/n", "npmBin": "/nonexistent/bin"}
        packages = {"loose": {}, "pinned": {"version": "1.0.0"}}
        installs = []

        def fake_run(cmd, env=None, cwd=None):
            installs.append(cmd[3:])
            return 0, "", ""

        for update in (False, True):
            state = {"npm": {"packages": {}, "prefix": "/nonexistent/bin"}}
            for pkg, info in packages.items():
                state["npm"]["packages"][pkg] = {"installed": True, "version": "latest", **info}
            with mock.patch.object(npm_mod, "run_command", fake_run):
                self.assertTrue(install_npm_packages(packages, paths, state, {}, update))
        self.assertEqual(installs, [["loose"]])


class NpmDiffTest(unittest.TestCase):
    def test_missing_binary_preview(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            (Path(bin_dir) / "codex").touch()
            packages = {
                "@openai/codex": {"binary": "codex"},
                "@google/gemini-cli": {"binary": "gemini"},
            }
            state = {"npm": {"packages": {p: {"installed": True} for p in packages}}}

            changes = _diff_npm(packages, {"npmBin": bin_dir}, state, {})

        self.assertEqual(changes, ["  ~ reinstall @google/gemini-cli (binary gemini missing)"])


if __name__ == "__main__":
    unittest.main()


class NpmMissingRuntimeTest(unittest.TestCase):
    def test_missing_npm_fails_the_section_without_raising(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = {"nodejs": str(Path(temp_dir) / "none"), "npmBin": f"{temp_dir}/bin"}
            state = {}
            with mock.patch.object(npm_mod, "log") as log:
                self.assertFalse(install_npm_packages({"a": {}}, paths, state, {}))
            self.assertIn("none/npm: No such file or directory", str(log.call_args_list))
            self.assertNotIn("a", state.get("npm", {}).get("packages", {}))


class NpmRestartUnitsTest(unittest.TestCase):
    UNIT = "launchd:org.example.svc"
    PATHS = {"nodejs": "/nonexistent/node", "npmBin": "/nonexistent/npm/bin"}

    def owed(self, state):
        return state.get("restartUnits", {}).get(self.UNIT)

    def run_install(self, state, packages, returncode=0, update=False):
        with mock.patch("tools.user.npm.run_command", return_value=(returncode, "", "err")) as run:
            ok = install_npm_packages(packages, self.PATHS, state, {}, update)
        return ok, run

    def test_install_owes_and_unchanged_does_not(self):
        state = {}
        packages = {"svc": {"restartUnits": [self.UNIT]}, "other": {}}
        self.assertTrue(self.run_install(state, packages)[0])
        self.assertEqual((self.owed(state)["sources"], self.owed(state)["seq"]), (["npm/svc"], 1))
        self.assertNotIn("restartUnits", state["npm"]["packages"]["svc"])
        ok, run = self.run_install(state, packages)
        self.assertTrue(ok)
        run.assert_not_called()
        self.assertEqual(self.owed(state)["seq"], 1)

    def test_update_reinstall_owes(self):
        state = {}
        packages = {"svc": {"restartUnits": [self.UNIT]}}
        self.run_install(state, packages)
        self.run_install(state, packages, update=True)
        self.assertEqual(self.owed(state)["seq"], 2)

    def test_pinned_package_on_update_owes_nothing(self):
        state = {}
        packages = {"svc": {"version": "1.0.0", "restartUnits": [self.UNIT]}}
        self.run_install(state, packages)
        self.run_install(state, packages, update=True)
        self.assertEqual(self.owed(state)["seq"], 1)

    def test_failed_install_owes_nothing(self):
        state = {}
        packages = {"svc": {"restartUnits": [self.UNIT]}}
        self.assertFalse(self.run_install(state, packages, returncode=1)[0])
        self.assertIsNone(self.owed(state))

    def test_invalid_restart_units_is_an_error_and_skips_only_that_entry(self):
        state = {}
        packages = {"bad": {"restartUnits": "launchd:x"}, "good": {}}
        ok, run = self.run_install(state, packages)
        self.assertFalse(ok)
        self.assertNotIn("bad", run.call_args[0][0])
        self.assertIn("good", run.call_args[0][0])
        self.assertNotIn("restartUnits", state)
        self.assertEqual(set(state["npm"]["packages"]), {"good"})
