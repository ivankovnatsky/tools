import os
import threading
import unittest
from unittest import mock

from tools.util import install_jobs, run_parallel, sh_quote, version_changed


class RunParallelTest(unittest.TestCase):
    def test_results_keep_command_order(self):
        def run(cmd, env):
            if cmd[0] == "slow":
                threading.Event().wait(0.05)
            return 0, cmd[0], ""

        results = run_parallel(run, [["slow"], ["fast"]], {}, 2)
        self.assertEqual([r[1] for r in results], ["slow", "fast"])

    def test_results_arrive_before_the_batch_ends(self):
        def run(cmd, env):
            if cmd[0] == "boom":
                raise KeyboardInterrupt
            return 0, cmd[0], ""

        for jobs in (1, 2):
            seen = []
            with self.assertRaises(KeyboardInterrupt):
                for result in run_parallel(run, [["a"], ["b"], ["boom"]], {}, jobs):
                    seen.append(result[1])
            self.assertEqual(seen, ["a", "b"])

    def test_install_jobs_reads_env(self):
        with mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}):
            self.assertEqual(install_jobs(), 3)
        for bad in ("0", "x", ""):
            with mock.patch.dict(os.environ, {"TOOLS_JOBS": bad}):
                self.assertEqual(install_jobs(), os.cpu_count() or 1)


class VersionChangedTest(unittest.TestCase):
    def _state(self, entry):
        return {"go": {"packages": {"tool": entry}}}

    def test_unchanged_when_version_and_source_match(self):
        state = self._state({"version": "latest", "source": "example.com/tool"})
        pkg = {"version": "latest", "source": "example.com/tool"}
        self.assertFalse(version_changed("tool", pkg, state, "go"))

    def test_changed_when_version_differs(self):
        state = self._state({"version": "1.0.0"})
        pkg = {"version": "2.0.0"}
        self.assertTrue(version_changed("tool", pkg, state, "go"))

    def test_adding_commit_pin_reinstalls(self):
        state = self._state({"version": "latest"})
        pkg = {"version": "latest", "commit": "abc123"}
        self.assertTrue(version_changed("tool", pkg, state, "go"))

    def test_removing_commit_pin_reinstalls(self):
        # Dropping a pin (stored "abc123" -> declared "") must reinstall at the
        # plain version rather than being treated as unchanged.
        state = self._state({"version": "latest", "commit": "abc123"})
        pkg = {"version": "latest"}
        self.assertTrue(version_changed("tool", pkg, state, "go"))

    def test_no_commit_on_either_side_is_unchanged(self):
        state = self._state({"version": "latest"})
        pkg = {"version": "latest"}
        self.assertFalse(version_changed("tool", pkg, state, "go"))


if __name__ == "__main__":
    unittest.main()


class ShQuoteTest(unittest.TestCase):
    def test_always_quotes_and_escapes_single_quotes(self):
        self.assertEqual(sh_quote("plain"), "'plain'")
        self.assertEqual(sh_quote(""), "''")
        self.assertEqual(sh_quote("it's $HOME"), "'it'\\''s $HOME'")


class RunCommandTest(unittest.TestCase):
    def test_missing_binary_is_exit_127_not_an_exception(self):
        from tools.util import run_command

        rc, out, err = run_command(["/nonexistent/tools-test/npm", "-v"])
        self.assertEqual((rc, out), (127, ""))
        self.assertEqual(err, "/nonexistent/tools-test/npm: No such file or directory")


class RunStreamingTest(unittest.TestCase):
    def test_passes_output_through_and_returns_stderr(self):
        import io
        import os
        import tempfile
        from unittest import mock

        from tools.util import run_streaming

        script = "printf out; printf 'a\\rb\\n' >&2; printf 'no access\\n' >&2; exit 3"
        err = io.StringIO()
        with tempfile.TemporaryFile() as out:
            saved = os.dup(1)
            os.dup2(out.fileno(), 1)
            try:
                with mock.patch("sys.stderr", err):
                    rc, captured = run_streaming(["/bin/sh", "-c", script])
            finally:
                os.dup2(saved, 1)
                os.close(saved)
            out.seek(0)
            self.assertEqual(out.read(), b"out")
        self.assertEqual(rc, 3)
        # \r kept: progress redraws stay intact on the terminal.
        self.assertEqual(captured, "a\rb\nno access\n")
        self.assertEqual(err.getvalue(), captured)

    def test_missing_binary_is_exit_127_not_an_exception(self):
        from tools.util import run_streaming

        rc, err = run_streaming(["/nonexistent/tools-test/npm", "-v"])
        self.assertEqual(rc, 127)
        self.assertEqual(err, "/nonexistent/tools-test/npm: No such file or directory")


class PackageEntriesTest(unittest.TestCase):
    def test_bare_key_means_defaults(self):
        from tools.util import package_entries

        self.assertEqual(package_entries("uv", {"ruff": None}), ({"ruff": {}}, []))

    def test_malformed_entry_fails_each_section_before_running_anything(self):
        from unittest import mock

        from tools.user import bun, cargo, go, npm, pi, uv

        def fake_run(cmd, env=None, cwd=None):
            raise AssertionError(f"ran {cmd}")

        calls = {
            "bun": lambda p: bun.install_bun_packages(p, {"bun": "/b", "nodejs": "/n"}, {}, {}),
            "npm": lambda p: npm.install_npm_packages(p, {"nodejs": "/n", "npmBin": "/nb"}, {}, {}),
            "uv": lambda p: uv.install_uv_packages(
                p, {"uv": "/u", "uvBin": "/ub", "uvToolDir": "/ut"}, {}
            ),
            "go": lambda p: go.install_go_packages(p, {}, {}),
            "cargo": lambda p: cargo.install_cargo_packages(p, {}, {}),
            "pi": lambda p: pi.install_pi_packages(p, {}, {}),
        }
        modules = {"bun": bun, "npm": npm, "uv": uv, "go": go, "cargo": cargo, "pi": pi}
        for name, call in calls.items():
            with self.subTest(section=name):
                with mock.patch.object(modules[name], "run_command", fake_run):
                    self.assertFalse(call({"tool": "1.0"}))
