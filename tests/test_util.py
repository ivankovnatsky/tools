import contextlib
import io
import os
import signal
import subprocess
import sys
import threading
import unittest
from unittest import mock

from tools import util
from tools.log import log
from tools.util import (
    for_each_ordered,
    install_jobs,
    map_ordered,
    no_tty,
    run_command,
    sh_quote,
    version_changed,
)


class RunParallelTest(unittest.TestCase):
    def test_results_keep_item_order(self):
        def work(item):
            if item == "slow":
                threading.Event().wait(0.05)
            return item

        self.assertEqual(map_ordered(work, ["slow", "fast"], 2), ["slow", "fast"])

    def test_results_arrive_before_the_batch_ends(self):
        def work(item):
            if item == "boom":
                raise KeyboardInterrupt
            return item

        for jobs in (1, 2):
            seen = []
            with self.assertRaises(KeyboardInterrupt):
                for_each_ordered(work, ["a", "b", "boom"], jobs, lambda _, r: seen.append(r))
            self.assertEqual(seen, ["a", "b"])

    def test_logs_print_with_their_item_in_order(self):
        def work(item):
            if item == "slow":
                threading.Event().wait(0.05)
            log(f"start {item}")
            log(f"end {item}")
            return item

        for jobs in (1, 3):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                results = map_ordered(work, ["slow", "a", "b"], jobs)
            self.assertEqual(results, ["slow", "a", "b"])
            lines = [line.replace("\033[0m", "") for line in out.getvalue().splitlines()]
            expected = [f"{w} {i}" for i in ("slow", "a", "b") for w in ("start", "end")]
            self.assertEqual(lines, expected, jobs)

    def test_failing_item_raises_at_its_turn_after_its_logs(self):
        def work(item):
            log(f"ran {item}")
            if item == "bad":
                raise ValueError(item)
            return item

        out = io.StringIO()
        seen = []
        with contextlib.redirect_stdout(out), self.assertRaises(ValueError):
            for_each_ordered(work, ["a", "bad", "c"], 3, lambda _, r: seen.append(r))
        self.assertEqual(seen, ["a", "c"])
        self.assertIn("ran bad", out.getvalue())

    def _interrupt_main_when(self, ready: threading.Event, release: threading.Event):
        def interrupt():
            ready.wait(5)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            threading.Event().wait(0.1)
            release.set()

        threading.Thread(target=interrupt).start()

    def test_ctrl_c_still_hands_over_finished_results(self):
        release, third_started, ran = threading.Event(), threading.Event(), []

        def work(item):
            ran.append(item)
            if item == "third":
                third_started.set()
            if item in ("slow", "third"):
                release.wait(5)
            return item

        self._interrupt_main_when(third_started, release)
        seen = []
        with self.assertRaises(KeyboardInterrupt):
            for_each_ordered(
                work, ["slow", "fast", "third", "queued"], 2, lambda _, r: seen.append(r)
            )
        self.assertEqual(seen, ["slow", "fast", "third"])
        self.assertNotIn("queued", ran)

    def test_ctrl_c_propagates_when_every_item_already_started(self):
        release, fast_done = threading.Event(), threading.Event()

        def work(item):
            if item == "fast":
                fast_done.set()
            else:
                release.wait(5)
            return item

        self._interrupt_main_when(fast_done, release)
        seen = []
        with self.assertRaises(KeyboardInterrupt):
            for_each_ordered(work, ["slow", "fast"], 4, lambda _, r: seen.append(r))
        self.assertEqual(seen, ["slow", "fast"])

    def test_ctrl_c_while_handling_a_result_keeps_later_results(self):
        b_done = threading.Event()

        def work(item):
            if item == "b":
                b_done.set()
            return item

        seen = []

        def on_result(item, result):
            if item == "a":
                b_done.wait(5)
                raise KeyboardInterrupt
            seen.append(result)

        with self.assertRaises(KeyboardInterrupt):
            for_each_ordered(work, ["a", "b"], 2, on_result)
        self.assertEqual(seen, ["b"])

    def test_ctrl_c_while_submitting_keeps_submitted_results(self):
        real = util.ThreadPoolExecutor

        class Pool(real):
            submitted = 0

            def submit(self, *args, **kwargs):
                Pool.submitted += 1
                if Pool.submitted == 3:
                    threading.Event().wait(0.1)  # the first two are done by now
                    raise KeyboardInterrupt
                return super().submit(*args, **kwargs)

        seen = []
        with (
            mock.patch.object(util, "ThreadPoolExecutor", Pool),
            self.assertRaises(KeyboardInterrupt),
        ):
            for_each_ordered(lambda i: i, ["a", "b", "c", "d"], 4, lambda _, r: seen.append(r))
        self.assertEqual(seen, ["a", "b"])

    def test_queued_items_do_not_start_while_stopping(self):
        release, both_started, ran = threading.Event(), threading.Barrier(3, timeout=5), []

        def work(item):
            ran.append(item)
            if item != "queued":
                both_started.wait()
                release.wait(5)
            return item

        def stopping():
            release.set()
            threading.Event().wait(0.2)  # long enough for a freed worker to pick up more

        def interrupt():
            both_started.wait()
            threading.Event().wait(0.1)  # every item submitted by now
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        threading.Thread(target=interrupt).start()
        with self.assertRaises(KeyboardInterrupt):
            for_each_ordered(work, ["a", "b", "queued"], 2, lambda *_: None, on_interrupt=stopping)
        self.assertNotIn("queued", ran)

    def test_ctrl_c_stops_concurrent_commands(self):
        script = (
            "from tools.util import map_ordered, run_command\n"
            "print('ready', flush=True)\n"
            "list(map_ordered(lambda c: run_command(c), [['sleep', '30']] * 2, 2, prompts=False))\n"
        )
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=root,
            env={**os.environ, "PYTHONPATH": root},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), b"ready")
            threading.Event().wait(0.5)
            os.killpg(child.pid, signal.SIGINT)
            self.assertNotEqual(child.wait(timeout=10), 0)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            child.stdout.close()

    def test_no_tty_commands_cannot_prompt(self):
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env = {"GIT_ASKPASS": "helper", "SSH_ASKPASS": "helper", "GIT_SSH_COMMAND": "my-ssh"}
        with mock.patch.dict(os.environ, env), mock.patch("tools.util.subprocess.run", fake_run):
            run_command(["x"])
            with no_tty():
                run_command(["x"])
        plain, quiet = seen
        self.assertIsNone(plain["stdin"])
        self.assertEqual(plain["env"]["GIT_ASKPASS"], "helper")
        self.assertIs(quiet["stdin"], subprocess.DEVNULL)
        self.assertNotIn("start_new_session", quiet)
        self.assertEqual(quiet["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(quiet["env"]["GIT_ASKPASS"], "")
        self.assertEqual(quiet["env"]["SSH_ASKPASS"], "")
        self.assertEqual(quiet["env"]["GIT_SSH_COMMAND"], "my-ssh")

    def test_install_jobs_reads_env(self):
        with mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}):
            self.assertEqual(install_jobs(), 3)
        for bad in ("0", "x", ""):
            with mock.patch.dict(os.environ, {"TOOLS_JOBS": bad}):
                self.assertEqual(install_jobs(), os.cpu_count() or 1)


class VersionChangedTest(unittest.TestCase):
    def _state(self, entry):
        return {"tool": entry}

    def test_unchanged_when_version_and_source_match(self):
        state = self._state({"version": "latest", "source": "example.com/tool"})
        pkg = {"version": "latest", "source": "example.com/tool"}
        self.assertFalse(version_changed("tool", pkg, state))

    def test_changed_when_version_differs(self):
        state = self._state({"version": "1.0.0"})
        pkg = {"version": "2.0.0"}
        self.assertTrue(version_changed("tool", pkg, state))

    def test_adding_commit_pin_reinstalls(self):
        state = self._state({"version": "latest"})
        pkg = {"version": "latest", "commit": "abc123"}
        self.assertTrue(version_changed("tool", pkg, state))

    def test_removing_commit_pin_reinstalls(self):
        # Dropping a pin (stored "abc123" -> declared "") must reinstall at the
        # plain version rather than being treated as unchanged.
        state = self._state({"version": "latest", "commit": "abc123"})
        pkg = {"version": "latest"}
        self.assertTrue(version_changed("tool", pkg, state))

    def test_no_commit_on_either_side_is_unchanged(self):
        state = self._state({"version": "latest"})
        pkg = {"version": "latest"}
        self.assertFalse(version_changed("tool", pkg, state))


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
