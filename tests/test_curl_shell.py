import contextlib
import io
import os
import signal
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tools.user import curl_shell


def fake_popen(run):
    """Popen stand-in for detached installers, answering through ``run``."""

    class FakePopen:
        pid = 999999  # above any real pid: stopping it finds no such process

        def __init__(self, argv, **kw):
            self.argv, self.kw, self.returncode = argv, kw, None

        def communicate(self, data):
            kw = {k: v for k, v in self.kw.items() if k not in ("stdin", "stdout", "stderr")}
            result = run(self.argv, input=data, capture_output=True, **kw)
            self.returncode = result.returncode
            return result.stdout, result.stderr

        def wait(self, timeout=None):
            return self.returncode

    return FakePopen


class CurlShellTest(unittest.TestCase):
    def _run(self, scripts, state, curl_rc=0, shell_rc=0, uninstall_rc=0, body=b"echo hi\n"):
        self.uninstalls = []
        self.calls = []

        def fake_subprocess_run(cmd, **kw):
            self.calls.append((cmd, kw.get("input")))
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=curl_rc, stdout=body, stderr=b"")
            return SimpleNamespace(returncode=shell_rc, stdout=b"", stderr=b"")

        def fake_run(cmd, env=None, cwd=None):
            self.uninstalls.append(cmd)
            return uninstall_rc, "", "boom" if uninstall_rc else ""

        with (
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_subprocess_run),
            mock.patch.object(curl_shell.subprocess, "Popen", fake_popen(fake_subprocess_run)),
            mock.patch.object(curl_shell, "run_command", side_effect=fake_run),
        ):
            return curl_shell.install_curl_shell_scripts(scripts, state)

    def test_successful_install_is_tracked(self):
        state = {}

        self.assertTrue(self._run({"https://example/x.sh": "bash"}, state))

        self.assertIn("https://example/x.sh", state["curlShell"]["installed"])

    def test_download_failure_is_not_success(self):
        # A failed deploy must not exit 0, or CI and activation both lie.
        state = {}

        self.assertFalse(self._run({"https://example/x.sh": "bash"}, state, curl_rc=1))

        self.assertEqual(state.get("curlShell", {}).get("installed", []), [])

    def test_script_runs_only_after_a_full_https_download(self):
        state = {}

        self.assertTrue(self._run({"https://example/x.sh": "bash"}, state, body=b"echo ok\n"))

        (curl_cmd, _), (shell_cmd, shell_input) = self.calls
        self.assertEqual(
            curl_cmd,
            [
                "/usr/bin/curl",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "-fsSL",
                "https://example/x.sh",
            ],
        )
        self.assertEqual(shell_input, b"echo ok\n")

    def test_failed_or_empty_download_never_runs_the_shell(self):
        for curl_rc, body in ((18, b"partial"), (0, b""), (0, b"  \n")):
            with self.subTest(curl_rc=curl_rc, body=body):
                state = {}

                self.assertFalse(
                    self._run({"https://example/x.sh": "bash"}, state, curl_rc=curl_rc, body=body)
                )

                self.assertEqual(len(self.calls), 1)
                self.assertNotIn("curlShell", state)

    def test_non_https_url_refuses_section(self):
        for url in ("http://example/x.sh", "file:///tmp/x.sh", "example/x.sh"):
            with self.subTest(url=url):
                state = {"curlShell": {"installed": ["https://example/old.sh"]}}

                self.assertFalse(self._run({url: "bash"}, state))

                self.assertEqual(self.calls, [])
                self.assertEqual(state["curlShell"]["installed"], ["https://example/old.sh"])
                _, errors = curl_shell.parse({url: "bash"})
                self.assertEqual(errors, [f"curlShell.{url}: url must be https://"])

    def test_script_failure_is_not_success(self):
        state = {}

        self.assertFalse(self._run({"https://example/x.sh": "bash"}, state, shell_rc=1))

    def test_already_installed_is_a_noop(self):
        state = {"curlShell": {"installed": ["https://example/x.sh"]}}

        self.assertTrue(self._run({"https://example/x.sh": "bash"}, state))

    def test_dropped_url_is_released_from_state(self):
        # There is no uninstall for curl|sh, so the only thing to reconcile
        # is the record — otherwise re-adding it later would never re-run.
        state = {"curlShell": {"installed": ["https://example/gone.sh"]}}

        self._run({}, state)

        self.assertEqual(state["curlShell"]["installed"], [])
        self.assertEqual(self.uninstalls, [])

    def test_install_records_uninstall_command(self):
        state = {}
        scripts = {"https://example/x.sh": {"shell": "bash", "uninstall": "rm -rf ~/.x"}}

        self.assertTrue(self._run(scripts, state))

        self.assertEqual(state["curlShell"]["installed"], ["https://example/x.sh"])
        self.assertEqual(state["curlShell"]["uninstall"], {"https://example/x.sh": "rm -rf ~/.x"})

    def test_failed_install_records_no_uninstall(self):
        state = {}
        scripts = {"https://example/x.sh": {"shell": "bash", "uninstall": "rm -rf ~/.x"}}

        self.assertFalse(self._run(scripts, state, shell_rc=1))

        self.assertNotIn("uninstall", state.get("curlShell", {}))

    def test_uninstall_added_to_installed_entry_is_recorded(self):
        # The config entry is gone by removal time, so an uninstall added later
        # must reach state without a reinstall.
        state = {"curlShell": {"installed": ["https://example/x.sh"]}}
        scripts = {"https://example/x.sh": {"shell": "bash", "uninstall": "rm ~/.x"}}

        self.assertTrue(self._run(scripts, state))

        self.assertEqual(state["curlShell"]["uninstall"], {"https://example/x.sh": "rm ~/.x"})

    def test_uninstall_dropped_from_installed_entry_is_cleared(self):
        state = {
            "curlShell": {
                "installed": ["https://example/x.sh"],
                "uninstall": {"https://example/x.sh": "rm ~/.x"},
            }
        }

        self.assertTrue(self._run({"https://example/x.sh": "bash"}, state))

        self.assertNotIn("uninstall", state["curlShell"])

    def test_dropped_url_runs_recorded_uninstall(self):
        state = {
            "curlShell": {
                "installed": ["https://example/gone.sh"],
                "uninstall": {"https://example/gone.sh": "rm -rf ~/.gone"},
            }
        }

        self.assertTrue(self._run({}, state))

        self.assertEqual(self.uninstalls, [["/bin/sh", "-c", "rm -rf ~/.gone"]])
        self.assertEqual(state["curlShell"]["installed"], [])
        self.assertNotIn("uninstall", state["curlShell"])

    def test_failed_uninstall_stays_tracked_for_retry(self):
        record = {
            "installed": ["https://example/gone.sh"],
            "uninstall": {"https://example/gone.sh": "rm -rf ~/.gone"},
        }
        state = {"curlShell": dict(record)}

        self.assertFalse(self._run({}, state, uninstall_rc=1))

        self.assertEqual(state["curlShell"], record)

    def test_malformed_entry_refuses_section(self):
        # A typo must not read as "entry removed" and run its uninstall.
        state = {
            "curlShell": {
                "installed": ["https://example/x.sh"],
                "uninstall": {"https://example/x.sh": "rm ~/.x"},
            }
        }
        scripts = {"https://example/x.sh": {"shel": "bash"}}

        self.assertFalse(self._run(scripts, state))

        self.assertEqual(self.uninstalls, [])
        self.assertEqual(state["curlShell"]["installed"], ["https://example/x.sh"])

    def test_unknown_shell_refuses_section(self):
        state = {"curlShell": {"installed": ["https://example/old.sh"]}}
        popen = mock.Mock(side_effect=FileNotFoundError(2, "No such file", "nosuchshell"))
        with (
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.shutil, "which", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", popen),
        ):
            result = curl_shell.install_curl_shell_scripts(
                {"https://example/x.sh": "nosuchshell"}, state
            )

        self.assertFalse(result)
        popen.assert_not_called()
        self.assertEqual(state["curlShell"]["installed"], ["https://example/old.sh"])

    def test_non_mapping_section_refuses_and_keeps_state(self):
        for raw in ([], False, "x"):
            with self.subTest(raw=raw):
                record = {
                    "installed": ["https://example/x.sh"],
                    "uninstall": {"https://example/x.sh": "rm ~/.x"},
                }
                state = {"curlShell": dict(record)}

                self.assertFalse(self._run(raw, state))

                self.assertEqual(self.uninstalls, [])
                self.assertEqual(state["curlShell"], record)

    def test_concurrent_installs_keep_order_and_survive_a_failure(self):
        urls = [f"https://example/{n}.sh" for n in ("a", "b", "c")]
        started = threading.Barrier(3, timeout=5)

        def fake_subprocess_run(cmd, **kw):
            if "curl" in cmd[0]:
                started.wait()  # all three fetch at once
                if cmd[-1] == urls[0]:
                    threading.Event().wait(0.1)
                return SimpleNamespace(returncode=0, stdout=cmd[-1].encode(), stderr=b"")
            rc = 1 if kw["input"] == urls[1].encode() else 0
            return SimpleNamespace(returncode=rc, stdout=b"", stderr=b"boom" if rc else b"")

        scripts = {u: {"shell": "bash", "uninstall": f"rm {u}"} for u in urls}
        state = {}
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_subprocess_run),
            mock.patch.object(curl_shell.subprocess, "Popen", fake_popen(fake_subprocess_run)),
            contextlib.redirect_stdout(out),
        ):
            ok = curl_shell.install_curl_shell_scripts(scripts, state)

        self.assertFalse(ok)
        self.assertEqual(state["curlShell"]["installed"], [urls[0], urls[2]])
        self.assertEqual(
            state["curlShell"]["uninstall"], {u: f"rm {u}" for u in (urls[0], urls[2])}
        )
        lines = [line.replace("\033[0m", "")[5:] for line in out.getvalue().splitlines()]
        self.assertEqual(
            lines,
            [
                f"Running: curl -fsSL {urls[0]} | bash",
                f"Successfully installed from {urls[0]}",
                f"Running: curl -fsSL {urls[1]} | bash",
                f"Failed to run script from {urls[1]}: boom",
                f"Running: curl -fsSL {urls[2]} | bash",
                f"Successfully installed from {urls[2]}",
            ],
        )

    def _kwargs_by_job_count(self, jobs):
        seen = []

        def fake_subprocess_run(cmd, **kw):
            seen.append((cmd[0], kw))
            out = b"echo hi" if "curl" in cmd[0] else b""
            return SimpleNamespace(returncode=0, stdout=out, stderr=b"")

        urls = ["https://example/a.sh", "https://example/b.sh"]
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": str(jobs)}),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_subprocess_run),
            mock.patch.object(curl_shell.subprocess, "Popen", fake_popen(fake_subprocess_run)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(curl_shell.install_curl_shell_scripts(dict.fromkeys(urls, "bash"), {}))
        return seen

    def test_concurrent_installers_get_no_terminal(self):
        for cmd, kw in self._kwargs_by_job_count(2):
            if "curl" in cmd:
                self.assertIs(kw["stdin"], subprocess.DEVNULL)
            else:
                self.assertTrue(kw["start_new_session"])
        for cmd, kw in self._kwargs_by_job_count(1):
            self.assertIsNone(kw.get("stdin"))
            self.assertFalse(kw.get("start_new_session"))

    def test_interrupt_keeps_finished_installs(self):
        urls = ["https://example/a.sh", "https://example/b.sh"]

        def fake_subprocess_run(cmd, **kw):
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=0, stdout=cmd[-1].encode(), stderr=b"")
            if kw["input"] == urls[1].encode():
                raise KeyboardInterrupt
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        state = {}
        scripts = {u: {"shell": "bash", "uninstall": "rm x"} for u in urls}
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "1"}),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_subprocess_run),
            mock.patch.object(curl_shell.subprocess, "Popen", fake_popen(fake_subprocess_run)),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            curl_shell.install_curl_shell_scripts(scripts, state)
        self.assertEqual(
            state["curlShell"], {"installed": [urls[0]], "uninstall": {urls[0]: "rm x"}}
        )

    def _deploy(self, urls, fake_subprocess_run, jobs, state):
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": str(jobs)}),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/usr/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_subprocess_run),
            mock.patch.object(curl_shell.subprocess, "Popen", fake_popen(fake_subprocess_run)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return curl_shell.install_curl_shell_scripts(dict.fromkeys(urls, "bash"), state)

    def test_ctrl_c_propagates_after_finished_installs_are_kept(self):
        urls = ["https://example/a.sh", "https://example/b.sh"]
        release, b_done = threading.Event(), threading.Event()

        def fake_subprocess_run(cmd, **kw):
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=0, stdout=cmd[-1].encode(), stderr=b"")
            if kw["input"] == urls[0].encode():
                release.wait(5)
            else:
                b_done.set()
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        def interrupt():
            b_done.wait(5)
            threading.Event().wait(0.1)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            threading.Event().wait(0.1)
            release.set()

        threading.Thread(target=interrupt).start()
        state = {}
        with self.assertRaises(KeyboardInterrupt):
            self._deploy(urls, fake_subprocess_run, 4, state)
        self.assertEqual(state["curlShell"]["installed"], urls)

    def test_installer_that_cannot_start_is_a_failure(self):
        urls = ["https://example/a.sh", "https://example/b.sh"]

        def fake_subprocess_run(cmd, **kw):
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=0, stdout=cmd[-1].encode(), stderr=b"")
            if kw["input"] == urls[0].encode():
                raise FileNotFoundError(2, "No such file", "bash")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        for jobs in (1, 2):
            state = {}
            self.assertFalse(self._deploy(urls, fake_subprocess_run, jobs, state))
            self.assertEqual(state["curlShell"]["installed"], [urls[1]])

    def test_ctrl_c_stops_hung_concurrent_installers(self):
        urls = ["https://example/a.sh", "https://example/b.sh"]
        bodies = {urls[0]: b"sleep 30\n", urls[1]: b"trap '' TERM; sleep 30\n"}
        real_run = subprocess.run

        def fake_curl(cmd, **kw):
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=0, stdout=bodies[cmd[-1]], stderr=b"")
            return real_run(cmd, **kw)

        def interrupt():
            threading.Event().wait(1)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        threading.Thread(target=interrupt).start()
        start = time.monotonic()
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "2"}),
            mock.patch.object(curl_shell, "STOP_GRACE", 1.0),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_curl),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            curl_shell.install_curl_shell_scripts(dict.fromkeys(urls, "bash"), {})
        self.assertLess(time.monotonic() - start, 10)

    def test_ctrl_c_kills_a_child_that_ignores_sigterm(self):
        url = "https://example/a.sh"
        body = b"(trap '' TERM; exec sleep 30) &\nwait\n"
        real_run = subprocess.run

        def fake_curl(cmd, **kw):
            if "curl" in cmd[0]:
                return SimpleNamespace(returncode=0, stdout=body, stderr=b"")
            return real_run(cmd, **kw)

        def interrupt():
            threading.Event().wait(1)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        threading.Thread(target=interrupt).start()
        start = time.monotonic()
        other = "https://example/b.sh"
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "2"}),
            mock.patch.object(curl_shell, "STOP_GRACE", 1.0),
            mock.patch.object(curl_shell, "system_bin", return_value="/usr/bin/curl"),
            mock.patch.object(curl_shell, "system_dir", return_value="/bin"),
            mock.patch.object(curl_shell, "system_dir_optional", return_value=None),
            mock.patch.object(curl_shell.subprocess, "run", side_effect=fake_curl),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            curl_shell.install_curl_shell_scripts({url: "bash", other: "bash"}, {})
        self.assertLess(time.monotonic() - start, 10)


class CurlShellDiffTest(unittest.TestCase):
    def test_rows(self):
        state = {
            "curlShell": {
                "installed": ["https://example/a.sh", "https://example/b.sh"],
                "uninstall": {"https://example/a.sh": "rm ~/.a"},
            }
        }

        rows = curl_shell.diff_curl_shell({"https://example/new.sh": "bash"}, state)

        self.assertEqual(
            rows,
            [
                "  + install https://example/new.sh",
                "  - uninstall https://example/a.sh (runs: rm ~/.a)",
                "  ~ forget https://example/b.sh (no uninstall; releases tracking)",
            ],
        )

    def test_malformed_entry_shows_only_errors(self):
        state = {"curlShell": {"installed": ["https://example/a.sh"]}}

        rows = curl_shell.diff_curl_shell({"https://example/a.sh": {"uninstall": "x"}}, state)

        self.assertEqual(
            rows, ["  ! curlShell.https://example/a.sh: shell must be a non-empty string"]
        )


if __name__ == "__main__":
    unittest.main()
