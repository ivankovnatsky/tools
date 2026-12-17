"""Tests for awake lid mode, pmset parsing and battery parsing; every subprocess is faked.

Run from the repo root: python -m unittest discover -s packages/settingsctl/tests
"""

import fcntl
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from click.testing import CliRunner  # noqa: E402

import awake  # noqa: E402
import battery  # noqa: E402
import common  # noqa: E402
import settings  # noqa: E402
import sleep  # noqa: E402

LAPTOP_BATT = (
    "Now drawing from 'AC Power'\n"
    " -InternalBattery-0 (id=24707171)\t80%; AC attached; not charging present: true\n"
)
ON_BATTERY = (
    "Now drawing from 'Battery Power'\n"
    " -InternalBattery-0 (id=24707171)\t{}%; discharging; 3:10 remaining present: true\n"
)
DESKTOP_BATT = "Now drawing from 'AC Power'\n"
PMSET_G = (
    "System-wide power settings:\n"
    "Currently in use:\n"
    " standby              1\n"
    " sleep                1 (sleep prevented by caffeinate, caffeinate, powerd)\n"
    " displaysleep         10\n"
)
PMSET_G_DISABLED = "System-wide power settings:\n SleepDisabled\t\t1\nCurrently in use:\n sleep 1\n"


def bat(percent, source="Battery Power"):
    return {"percent": percent, "state": "discharging", "source": source, "present": True}


class ParseTest(unittest.TestCase):
    def test_battery_laptop(self):
        info = battery.battery_parse_macos(LAPTOP_BATT)
        self.assertEqual((info["percent"], info["source"]), (80, "AC Power"))

    def test_battery_discharging(self):
        info = battery.battery_parse_macos(ON_BATTERY.format(42))
        self.assertEqual((info["percent"], info["state"]), (42, "discharging"))

    def test_battery_desktop(self):
        self.assertIsNone(battery.battery_parse_macos(DESKTOP_BATT))

    def test_battery_strict_read(self):
        cases = (
            (DESKTOP_BATT, None),
            (LAPTOP_BATT, 80),
            ("Now drawing from 'AC Power'\n -InternalBattery-0\n", OSError),
            ("", OSError),
            ("Now drawing from 'Battery Power'\n", OSError),
            (subprocess.CalledProcessError(1, "pmset"), OSError),
            (subprocess.TimeoutExpired("pmset", 10), OSError),
        )
        for out, want in cases:
            with self.subTest(out=out):
                run = mock.MagicMock()
                if isinstance(out, Exception):
                    run.side_effect = out
                else:
                    run.return_value.stdout = out
                with mock.patch.object(battery.subprocess, "run", run):
                    if want is OSError:
                        with self.assertRaises(OSError):
                            battery.battery_get_macos(strict=True)
                        self.assertIsNone(battery.battery_get_macos())
                    else:
                        info = battery.battery_get_macos(strict=True)
                        self.assertEqual(info and info["percent"], want)

    def test_live_default(self):
        live = sleep.sleep_parse_live(PMSET_G)
        self.assertEqual(live, {"lid": True, "prevented_by": ["caffeinate", "powerd"]})

    def test_live_disabled(self):
        live = sleep.sleep_parse_live(PMSET_G_DISABLED)
        self.assertEqual(live, {"lid": False, "prevented_by": []})

    def test_live_ignores_display_blockers(self):
        text = " displaysleep 10 (display sleep prevented by WindowServer)\n sleep 1\n"
        self.assertEqual(sleep.sleep_parse_live(text)["prevented_by"], [])

    def test_live_explicit_zero(self):
        text = "System-wide power settings:\n SleepDisabled 0\n"
        self.assertTrue(sleep.sleep_parse_live(text)["lid"])

    def test_live_unknown_without_system_section(self):
        self.assertIsNone(sleep.sleep_parse_live("Currently in use:\n sleep 1\n")["lid"])


class StopReasonTest(unittest.TestCase):
    def test_awake_stop_reason(self):
        unreadable = awake.AWAKE_UNREADABLE
        cases = (
            (bat(None, "AC Power"), None),
            (bat(5, "AC Power"), None),
            (bat(41), None),
            (bat(40), "battery at 40%, at or below --stop-battery 40%"),
            (bat(80, None), unreadable),
            (bat(None), unreadable),
            (None, unreadable),
        )
        for info, want in cases:
            with self.subTest(info=info):
                self.assertEqual(awake.awake_stop_reason(info, 40), want)

    def test_duration_must_be_positive(self):
        for value in ("0", "-5m"):
            with self.subTest(value=value):
                with self.assertRaises(Exception):
                    awake.Duration().convert(value, None, None)
        self.assertEqual(awake.Duration().convert("2h", None, None), 60 * 60 * 2)


class WatchdogTest(unittest.TestCase):
    """Runs the real watchdog script against a fake pmset keeping SleepDisabled in a file."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.lock = os.path.join(self.dir, "lock")
        self.log = os.path.join(self.dir, "log")
        self.pmset = os.path.join(self.dir, "pmset")
        Path(self.dir, "state").write_text("1\n")
        with open(self.pmset, "w") as f:
            f.write(
                f"""#!/bin/sh
d={self.dir}
if [ "$1" = "-g" ]; then
  printf 'System-wide power settings:\\n SleepDisabled\\t\\t%s\\n' "$(cat $d/state)"
  exit 0
fi
echo "$@" >> $d/log
if [ -f $d/fails ] && [ "$(cat $d/fails)" -gt 0 ]; then
  echo $(( $(cat $d/fails) - 1 )) > $d/fails
  exit 0
fi
echo "$3" > $d/state
"""
            )
        os.chmod(self.pmset, 0o755)
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        self.dead_pid = dead.pid

    def hold(self, pid):
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, str(pid).encode())
        self.addCleanup(os.close, fd)

    def watchdog(self, pid, deadline, lock=None, poll="0"):
        args = [str(pid), str(deadline), lock or self.lock, self.pmset, poll]
        cmd = [sys.executable, "-I", "-c", awake.LID_WATCHDOG, *args]
        subprocess.run(cmd, timeout=60, check=True)
        return Path(self.log).read_text() if os.path.exists(self.log) else ""

    def test_missing_lock_dir_still_reverts(self):
        lock = os.path.join(self.dir, "missing", "lock")
        out = self.watchdog(self.dead_pid, time.time() + 60 * 60, lock)
        self.assertEqual(out, "-a disablesleep 0\n")

    def test_retries_until_reverted(self):
        Path(self.dir, "fails").write_text("2\n")
        out = self.watchdog(self.dead_pid, time.time() + 60 * 60)
        self.assertEqual(out, "-a disablesleep 0\n" * 3)
        self.assertEqual(Path(self.dir, "state").read_text(), "0\n")

    def test_stale_pid_with_lock_held_kept(self):
        # A new run holds the lock but has not written its pid yet.
        self.hold(self.dead_pid)
        self.assertEqual(self.watchdog(self.dead_pid, time.time() + 0.5, poll="0.1"), "")

    def test_brief_lock_holder_retried(self):
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_SH)
        threading.Timer(0.3, os.close, [fd]).start()
        out = self.watchdog(self.dead_pid, time.time() + 60 * 60, poll="0.2")
        self.assertEqual(out, "-a disablesleep 0\n")

    def test_reverts_after_parent_exit(self):
        Path(self.lock).write_text("12345")
        out = self.watchdog(self.dead_pid, time.time() + 60 * 60)
        self.assertEqual(out, "-a disablesleep 0\n")
        self.assertEqual(Path(self.lock).read_text(), "")

    def test_newer_run_kept(self):
        self.hold(os.getpid())
        self.assertEqual(self.watchdog(self.dead_pid, time.time() + 0.5, poll="0.1"), "")

    def test_already_reverted_not_set_and_lock_cleared(self):
        Path(self.dir, "state").write_text("0\n")
        Path(self.lock).write_text("12345")
        self.assertEqual(self.watchdog(self.dead_pid, time.time() + 60 * 60), "")
        self.assertEqual(Path(self.lock).read_text(), "")

    def test_deadline_kills_hung_parent_then_reverts_under_lock(self):
        hung = (
            "import fcntl, os, subprocess, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "os.write(fd, str(os.getpid()).encode())\n"
            "subprocess.Popen([sys.executable, '-I', '-c', sys.argv[2], str(os.getpid()),"
            " str(time.time() - 1), sys.argv[1], sys.argv[3], '0'], start_new_session=True)\n"
            "time.sleep(60)\n"
        )
        parent = subprocess.Popen(
            [sys.executable, "-I", "-c", hung, self.lock, awake.LID_WATCHDOG, self.pmset]
        )
        self.assertEqual(parent.wait(timeout=30), -signal.SIGKILL)
        # The lock is cleared after the flag check that follows the revert.
        for _ in range(100):
            if Path(self.dir, "state").read_text() == "0\n" and not Path(self.lock).read_text():
                break
            time.sleep(0.1)
        self.assertEqual(Path(self.log).read_text(), "-a disablesleep 0\n")
        self.assertEqual(Path(self.lock).read_text(), "")

    def test_waits_a_poll_before_trusting_a_first_zero(self):
        Path(self.dir, "state").write_text("0\n")
        # A dying run's `disablesleep 1` lands just after the watchdog starts.
        threading.Timer(0.1, Path(self.dir, "state").write_text, ["1\n"]).start()
        out = self.watchdog(self.dead_pid, time.time() + 60 * 60, poll="0.4")
        self.assertEqual(out, "-a disablesleep 0\n")
        self.assertEqual(Path(self.dir, "state").read_text(), "0\n")

class FakeClock:
    """time stand-in: sleep advances both clocks; a hook runs on each sleep."""

    def __init__(self):
        self.now = 1000.0
        self.mono = 50.0
        self.on_sleep = None

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.now += seconds
        self.mono += seconds
        if self.on_sleep:
            self.on_sleep(self.now - 1000.0)


class AwakeCliTest(unittest.TestCase):
    def setUp(self):
        self.disabled = False
        self.revert_failures = 0
        self.g_fails = False
        self.calls = []
        self.during_revert = []
        self.battery = bat(80, "AC Power")
        self.root = True
        self.clock = FakeClock()
        self.popen = mock.MagicMock()
        self.plain = mock.MagicMock(return_value=0)
        # Default: sudo refused (exit 1, marker untouched); real sudo never runs.
        self.sudo = mock.MagicMock(return_value=(1, False))
        dead = subprocess.Popen(["/usr/bin/true"])  # before Popen is faked below
        dead.wait()
        self.dead_pid = dead.pid
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp))
        patches = [
            mock.patch.object(awake, "run_cmd", self.fake_run),
            mock.patch.object(awake, "is_macos", lambda: True),
            mock.patch.object(awake, "is_root", lambda: self.root),
            mock.patch.object(awake, "battery_get_macos", self.fake_battery),
            mock.patch.object(awake, "time", self.clock),
            mock.patch.object(awake.subprocess, "Popen", self.popen),
            mock.patch.object(awake, "awake_macos", self.plain),
            mock.patch.object(awake, "sudo_rerun", self.sudo),
            mock.patch.object(awake, "LID_LOCK", os.path.join(tmp, "lock")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.handlers = {s: signal.getsignal(s) for s in awake.LID_SIGNALS}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self.handlers.items()])

    def fake_battery(self, strict=False):
        """battery_get_macos stand-in; self.battery "fail" is a failed pmset read."""
        if self.battery == "fail":
            if strict:
                raise OSError("pmset -g batt failed")
            return None
        return self.battery

    def fake_run(self, cmd):
        self.calls.append(cmd[1:])
        if cmd[1:] == ["-g"]:
            if self.g_fails:
                return 1, "", "failed"
            return 0, PMSET_G_DISABLED if self.disabled else PMSET_G, ""
        if cmd[1:3] == ["-a", "disablesleep"]:
            if cmd[3] == "0":
                self.during_revert.append(signal.getsignal(signal.SIGINT))
                if self.revert_failures:
                    self.revert_failures -= 1
                    return 1, "", "denied"
            self.disabled = cmd[3] == "1"
        return 0, "", ""

    def cli(self, *args):
        result = CliRunner().invoke(settings.cli, ["awake", *args])
        return result.exit_code, result.output

    def sets(self):
        return [c[2] for c in self.calls if c[:1] == ["-a"]]

    def child(self, rc, interrupted=False):
        """sudo_rerun stand-in: sudo (and maybe the root child) exited rc."""
        self.sudo.side_effect = None
        self.sudo.return_value = (rc, interrupted)

    def test_default_lid_mode(self):
        rc, out = self.cli()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertNotIn(["displaysleepnow"], self.calls)
        self.assertNotIn("display off", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 60)
        self.assertIn("sleep re-enabled", out)
        self.plain.assert_not_called()
        watchdog, caffeinate = (c.args[0] for c in self.popen.call_args_list)
        self.assertEqual(watchdog[2:4], ["-c", awake.LID_WATCHDOG])
        self.assertEqual(float(watchdog[5]), 1000.0 + 60 * 60 + awake.LID_WATCHDOG_MARGIN)
        self.assertEqual(caffeinate[:4], ["/usr/bin/caffeinate", "-i", "-m", "-s"])
        for call in self.popen.call_args_list:
            self.assertTrue(call.kwargs["start_new_session"])
        self.popen.return_value.kill.assert_called()
        self.assertEqual(self.during_revert, [signal.SIG_IGN])
        for sig, handler in self.handlers.items():
            self.assertEqual(signal.getsignal(sig), handler)

    def test_display_off_opt_in(self):
        rc, out = self.cli("--display-off", "--timeout", "5m")
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls.count(["displaysleepnow"]), 1)
        self.assertIn("Lid: display off", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 5)

    def test_display_off_failure_warns(self):
        real = self.fake_run

        def fails(cmd):
            if cmd[1:] == ["displaysleepnow"]:
                self.calls.append(cmd[1:])
                return 1, "", "denied"
            return real(cmd)

        with mock.patch.object(awake, "run_cmd", fails):
            rc, out = self.cli("--display-off", "--timeout", "5m")
        self.assertEqual(rc, 0)
        self.assertNotIn("Lid: display off", out)
        self.assertIn("could not turn the display off: denied", out)

    def test_display_off_help_warns_about_lock(self):
        out = CliRunner().invoke(settings.cli, ["awake", "--help"]).output
        self.assertIn("--display-off", out)
        self.assertIn("lock the screen right away", " ".join(out.split()))

    def test_not_root_asks_sudo_then_falls_back_if_refused(self):
        self.root = False
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.sudo.assert_called_once()
        self.assertIn("needs root; asking sudo", out)
        self.assertIn("lid mode off (sudo was refused or not allowed)", out)
        self.assertEqual(self.sets(), [])
        self.assertEqual(self.plain.call_args.kwargs["timeout"], awake.DEFAULT_TIMEOUT)

    def test_child_args_from_parsed_options(self):
        self.root = False
        self.cli("--display-off", "--stop-battery", "30", "--timeout", "30m", "--")
        self.assertEqual(
            self.sudo.call_args.args[0],
            ["awake", "--lid", "--lid-deadline", repr(1000.0 + 60 * 30)]
            + ["--stop-battery", "30", "--display-off"]
            + ["--lid-child", "--lid-parent", str(os.getpid())],
        )

    def test_parent_exit_codes(self):
        self.root = False
        cases = (
            ((80, False), 0),
            ((80, True), 0),
            ((85, False), 0),
            ((87, False), 0),
            ((81, True), 1),
            ((83, False), 83),
            ((84, False), 130),
            ((82, True), 130),
            ((1, True), 130),
            ((0, False), 1),
            ((89, False), 89),
            ((90, False), 90),
            ((137, False), 137),
            ((-signal.SIGTERM, False), 143),
        )
        for result, want in cases:
            with self.subTest(result=result):
                self.child(*result)
                self.assertEqual(self.cli()[0], want)
        self.plain.assert_not_called()

    def test_refusal_band_falls_back(self):
        self.root = False
        for rc in (1, 2, 79):
            with self.subTest(rc=rc):
                self.child(rc)
                rc_out, out = self.cli()
                self.assertEqual(rc_out, 0)
                self.assertIn("sudo was refused", out)
        self.assertEqual(self.plain.call_count, 3)

    def test_child_declined_falls_back_quietly(self):
        self.root = False
        self.child(awake.LID_CHILD_DECLINED)
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertNotIn("lid mode off", out)
        self.plain.assert_called_once()

    def test_not_root_unresolvable_script_falls_back(self):
        self.root = False
        self.sudo.side_effect = RuntimeError("PYTHONEXECUTABLE is set")
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("lid mode off (PYTHONEXECUTABLE is set)", out)
        self.plain.assert_called_once()

    def test_root_does_not_ask_sudo(self):
        self.assertEqual(self.cli("--timeout", "1m")[0], 0)
        self.sudo.assert_not_called()
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertEqual(Path(awake.LID_LOCK).read_text(), "")

    def test_child_runs_lid_mode_with_done_code(self):
        rc, _ = self.cli("--timeout", "1m", "--lid-child")
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertEqual(self.sets(), ["1", "0"])
        self.sudo.assert_not_called()

    def test_child_failed_revert_code(self):
        self.revert_failures = 99
        self.assertEqual(self.cli("--timeout", "1m", "--lid-child")[0], awake.LID_CHILD_DONE + 1)

    def test_child_busy_lock_declines(self):
        held = awake.lid_lock()
        self.addCleanup(os.close, held)
        rc, out = self.cli("--lid-child")
        self.assertEqual(rc, awake.LID_CHILD_DECLINED)
        self.assertIn("another lid-mode run is active", out)
        self.plain.assert_not_called()

    def test_child_crash_and_interrupt_codes(self):
        for effect, want in ((RuntimeError("boom"), 83), (KeyboardInterrupt, 84)):
            with self.subTest(effect=effect):
                with mock.patch.object(awake, "battery_get_macos", side_effect=effect):
                    self.assertEqual(self.cli("--lid-child")[0], want)
        self.plain.assert_not_called()

    def test_child_parent_gone_before_start(self):
        rc, out = self.cli("--lid-child", "--lid-parent", str(self.dead_pid))
        self.assertEqual(rc, awake.LID_CHILD_STOPPED)
        self.assertIn("stopped by its parent process exiting", out)
        self.assertNotIn("1", self.sets())

    def test_child_parent_gone_before_display_off(self):
        alive = iter([True, False])
        with mock.patch.object(awake, "_alive", lambda pid: next(alive)):
            rc, _ = self.cli("--lid-child", "--lid-parent", "4242", "--display-off")
        self.assertEqual(rc, awake.LID_CHILD_STOPPED)
        self.assertNotIn(["displaysleepnow"], self.calls)
        self.assertEqual(self.sets(), ["1", "0"])

    def test_child_stops_when_parent_goes(self):
        alive = [True]
        self.clock.on_sleep = lambda now: alive.__setitem__(0, now < 60 * 2)
        with mock.patch.object(awake, "_alive", lambda pid: alive[0]):
            rc, out = self.cli("--lid-child", "--lid-parent", "4242")
        self.assertEqual(rc, awake.LID_CHILD_STOPPED)
        self.assertIn("stopped by its parent process exiting", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 2)
        self.assertEqual(self.sets(), ["1", "0"])

    def test_child_parent_must_be_positive(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                self.assertEqual(self.cli("--lid-child", "--lid-parent", value)[0], 2)
        self.assertEqual(self.sets(), [])

    def test_child_never_falls_back_as_root(self):
        cases = ((True, bat(None)), (False, bat(80)), (True, None))
        for root, info in cases:
            with self.subTest(root=root, info=info):
                self.root, self.battery = root, info
                rc, _ = self.cli("--lid-child")
                self.assertEqual(rc, awake.LID_CHILD_DECLINED)
        self.sudo.assert_not_called()
        self.plain.assert_not_called()
        self.assertEqual(self.sets(), [])

    def test_no_sudo_without_lid_mode(self):
        self.root = False
        for args, info in (((), None), (("--no-lid",), bat(80))):
            with self.subTest(args=args):
                self.battery = info
                self.assertEqual(self.cli(*args)[0], 0)
        self.sudo.assert_not_called()

    def test_low_battery_refused(self):
        self.battery = bat(10)
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 1)
        self.assertIn("at or below --stop-battery 40%; awake not started", out)
        self.assertNotIn("first 1h", out)
        self.plain.assert_not_called()
        self.sudo.assert_not_called()

    def test_long_timeout_lid_first_hour_then_caffeinate(self):
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("lid mode off", out)
        self.assertIn("Lid: lid mode for the first 1h, then caffeinate only until", out)
        self.assertIn("Lid mode over; caffeinate only until", out)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertEqual(self.clock.now, 1000.0 + 60 * 60)
        kwargs = self.plain.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 60 * 60 * 2)
        self.assertEqual(kwargs["stop_battery"], awake.STOP_BATTERY)
        # The --no-lid default assertions: -d -i -m -s.
        for flag in ("display", "idle", "disk", "system"):
            self.assertTrue(kwargs[flag], flag)

    def test_long_timeout_via_sudo_child(self):
        self.root = False

        def child_runs_an_hour(args):
            self.clock.sleep(60 * 60)
            return awake.LID_CHILD_DONE, False

        self.sudo.side_effect = child_runs_an_hour
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            self.sudo.call_args.args[0][2:4], ["--lid-deadline", repr(1000.0 + 60 * 60 * 3)]
        )
        self.assertEqual(self.plain.call_args.kwargs["timeout"], 60 * 60 * 2)
        self.assertIn("Lid mode over", out)

    def test_long_timeout_child_stopped_or_failed_no_caffeinate(self):
        self.root = False
        for result, want in (((80, True), 0), ((85, False), 0), ((81, False), 1)):
            with self.subTest(result=result):
                self.child(*result)
                self.assertEqual(self.cli("--timeout", "3h")[0], want)
        self.plain.assert_not_called()

    def test_long_timeout_stopped_in_lid_hour_no_caffeinate(self):
        def interrupt(now):
            raise KeyboardInterrupt

        self.clock.on_sleep = interrupt
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0)
        self.assertIn("stopped by SIGINT", out)
        self.plain.assert_not_called()

    def test_long_timeout_lid_refused_falls_back_full_time(self):
        self.root = False
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0)
        self.assertIn("lid mode off (sudo was refused", out)
        self.assertNotIn("first 1h", out)
        self.assertEqual(self.plain.call_args.kwargs["timeout"], 60 * 60 * 3)

    def test_long_timeout_unreadable_battery_after_lid_hour_goes_on(self):
        def lose(now):
            if now >= 60 * 60:
                self.battery = None

        self.clock.on_sleep = lose
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("; stopped", out)
        self.assertEqual(self.plain.call_args.kwargs["timeout"], 60 * 60 * 2)
        self.assertEqual(self.plain.call_args.kwargs["stop_battery"], awake.STOP_BATTERY)

    def test_long_timeout_battery_at_floor_after_lid_hour_stops(self):
        def drain(now):
            # At the hour the lid loop ends without a check: the re-check after it sees this.
            if now >= 60 * 60:
                self.battery = bat(35)

        self.battery = bat(60)
        self.clock.on_sleep = drain
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0, out)
        self.assertIn("Awake: battery at 35%, at or below --stop-battery 40%; stopped", out)
        self.assertEqual(self.sets(), ["1", "0"])
        self.plain.assert_not_called()

    def test_short_timeout_lid_only(self):
        rc, out = self.cli("--timeout", "30m")
        self.assertEqual(rc, 0)
        self.assertNotIn("first 1h", out)
        self.plain.assert_not_called()

    def test_stop_battery_at_start(self):
        cases = (
            ((), bat(40), 1, "battery at 40%, at or below --stop-battery 40%"),
            ((), bat(41), 0, None),
            ((), bat(30, "AC Power"), 0, None),
            ((), bat(None, "AC Power"), 0, None),
            (("--stop-battery", "20"), bat(30), 0, None),
            ((), bat(None), 1, "could not read the power source or battery charge; awake"),
            ((), bat(50, None), 1, "could not read the power source"),
        )
        for args, info, want, why in cases:
            with self.subTest(args=args, info=info):
                self.battery = info
                self.plain.reset_mock()
                rc, out = self.cli("--no-lid", *args)
                self.assertEqual(rc, want, out)
                if why:
                    self.assertIn(why, out)
                    self.plain.assert_not_called()
                else:
                    floor = 20 if args else awake.STOP_BATTERY
                    self.assertEqual(self.plain.call_args.kwargs["stop_battery"], floor)

    def test_stop_battery_desktop_no_checks(self):
        self.battery = None
        rc, out = self.cli("--no-lid")
        self.assertEqual(rc, 0)
        self.assertIsNone(self.plain.call_args.kwargs["stop_battery"])
        rc, out = self.cli("--stop-battery", "50")
        self.assertEqual(rc, 0)
        self.assertIn("--stop-battery ignored without a battery", out)
        self.assertIsNone(self.plain.call_args.kwargs["stop_battery"])

    def test_stop_battery_range(self):
        for value in ("0", "101"):
            with self.subTest(value=value):
                self.assertEqual(self.cli("--no-lid", "--stop-battery", value)[0], 2)
        self.plain.assert_not_called()

    def test_help_texts(self):
        out = " ".join(CliRunner().invoke(settings.cli, ["awake", "--help"]).output.split())
        self.assertIn("--stop-battery PERCENT", out)
        self.assertIn("lid mode for the first 1h, then caffeinate only", out)
        self.assertIn("a longer --timeout goes on with caffeinate only", out)

    def test_zero_timeout_rejected(self):
        self.assertEqual(self.cli("--timeout", "0")[0], 2)
        self.plain.assert_not_called()

    def test_second_run_falls_back(self):
        held = awake.lid_lock()
        self.addCleanup(os.close, held)
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("another lid-mode run is active", out)
        self.assertNotIn("closing the lid", out)
        self.assertEqual(self.sets(), [])
        self.plain.assert_called_once()
        self.popen.assert_not_called()
        for sig, handler in self.handlers.items():
            self.assertEqual(signal.getsignal(sig), handler)

    def test_unknown_power_source_refused(self):
        self.battery = bat(80, None)
        rc, out = self.cli()
        self.assertEqual(rc, 1)
        self.assertIn("could not read the power source", out)
        self.assertEqual(self.sets(), [])

    def test_desktop_and_no_lid_plain(self):
        for args, info in (((), None), (("--no-lid",), bat(80))):
            with self.subTest(args=args):
                self.battery, self.calls = info, []
                rc, out = self.cli(*args)
                self.assertEqual(rc, 0)
                self.assertNotIn("Warning", out)
                self.assertEqual(self.sets(), [])
        self.assertEqual(self.plain.call_count, 2)

    def test_lid_options_without_lid_mode_warn(self):
        cases = (
            (("--display-off",), None, "no internal battery"),
            (("--lid",), None, "no internal battery"),
            (("--no-lid", "--display-off"), bat(80), "ignored with --no-lid"),
        )
        for args, info, why in cases:
            with self.subTest(args=args):
                self.battery = info
                rc, out = self.cli(*args)
                self.assertEqual(rc, 0)
                self.assertIn(why, out)
                self.assertEqual(self.sets(), [])
        self.assertEqual(self.plain.call_count, 3)

    def test_caffeinate_flags_need_no_lid(self):
        self.assertEqual(self.cli("--display")[0], 1)
        self.assertEqual(self.sets(), [])

    def test_ctrl_c_reverts(self):
        def interrupt(now):
            raise KeyboardInterrupt

        self.clock.on_sleep = interrupt
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("stopped by SIGINT", out)

    def test_stop_signals_revert(self):
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP):
            with self.subTest(sig=sig):
                self.calls, self.clock.now = [], 1000.0
                self.clock.on_sleep = lambda now, sig=sig: os.kill(os.getpid(), sig)
                rc, out = self.cli()
                self.assertEqual(rc, 0)
                self.assertEqual(self.sets(), ["1", "0"])
                self.assertIn(f"stopped by {sig.name}", out)
                self.assertEqual(signal.getsignal(sig), self.handlers[sig])

    def test_stop_battery_during_lid_mode_stops_awake(self):
        def drain(now):
            if now >= 60 * 2:
                self.battery = bat(40)

        self.battery = bat(60)
        self.clock.on_sleep = drain
        rc, out = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertNotIn("lid mode off", out)
        self.assertIn("Awake: battery at 40%, at or below --stop-battery 40%; stopped", out)
        self.assertNotIn("Lid mode over", out)
        self.plain.assert_not_called()

    def test_failed_battery_read_at_start_refused(self):
        self.battery = "fail"
        rc, out = self.cli()
        self.assertEqual(rc, 1)
        self.assertIn("could not read the power source or battery charge; awake not", out)
        self.sudo.assert_not_called()
        self.plain.assert_not_called()

    def test_battery_rechecked_after_sudo_declined(self):
        self.root = False

        def declined_while_draining(args):
            self.battery = bat(30)
            return awake.LID_CHILD_DECLINED, False

        self.sudo.side_effect = declined_while_draining
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("Awake: battery at 30%, at or below --stop-battery 40%; stopped", out)
        self.plain.assert_not_called()

    def test_battery_stop_with_failed_revert_errors(self):
        self.revert_failures = 99

        def drain(now):
            if now >= 60:
                self.battery = bat(15)

        self.battery = bat(30)
        self.clock.on_sleep = drain
        rc, out = self.cli("--stop-battery", "20")
        self.assertEqual(rc, 1)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("SleepDisabled is not 0", out)
        self.plain.assert_not_called()

    def test_child_start_check_at_floor(self):
        self.battery = bat(30)
        rc, out = self.cli("--lid-child", "--stop-battery", "40")
        self.assertEqual(rc, awake.LID_CHILD_BATTERY)
        self.assertIn("battery at 30%, at or below --stop-battery 40%; stopped", out)
        self.assertEqual(self.sets(), [])

    def test_child_deadline_passed_touches_nothing(self):
        rc, _ = self.cli("--lid-child", "--lid-deadline", repr(1000.0 - 1))
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertEqual(self.calls, [])
        self.popen.assert_not_called()

    def test_child_unreadable_battery_declines_with_reason(self):
        self.battery = bat(None)
        rc, out = self.cli("--lid-child")
        self.assertEqual(rc, awake.LID_CHILD_DECLINED)
        self.assertIn("Warning: lid mode off (could not read the power source", out)
        self.assertNotIn("stopped", out)

    def test_fallback_after_slow_sudo_uses_the_rest(self):
        self.root = False
        for spent, want in ((60 * 60, 60 * 60 * 2), (60 * 60 * 4, None)):
            with self.subTest(spent=spent):
                self.clock.now, self.clock.mono = 1000.0, 50.0
                self.plain.reset_mock()

                def refused_after(args, spent=spent):
                    self.clock.sleep(spent)
                    return 1, False

                self.sudo.side_effect = refused_after
                self.assertEqual(self.cli("--timeout", "3h")[0], 0)
                if want is None:
                    self.plain.assert_not_called()
                else:
                    self.assertEqual(self.plain.call_args.kwargs["timeout"], want)

    def test_child_runs_with_one_second_left(self):
        rc, _ = self.cli("--lid-child", "--lid-deadline", repr(1000.0 + 1))
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertEqual(self.clock.now, 1000.0 + 1)

    def test_child_ends_by_parent_deadline(self):
        deadline = repr(1000.0 + 60 * 10)
        rc, out = self.cli("--lid-child", "--lid-deadline", deadline)
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 10)
        self.assertNotIn("first 1h", out)

    def test_battery_stop_in_lid_mode_not_reread(self):
        reads = []
        real = self.fake_battery

        def counting(strict=False):
            reads.append(self.clock.now)
            return real(strict)

        def drain(now):
            if now >= 60 * 2:
                self.battery = bat(40)

        self.battery = bat(60)
        self.clock.on_sleep = drain
        with mock.patch.object(awake, "battery_get_macos", counting):
            rc, _ = self.cli("--timeout", "3h")
        self.assertEqual(rc, 0)
        # Start read, then one per minute; none after lid mode stopped awake.
        self.assertEqual(len(reads), 1 + 2)

    def test_display_off_kept_after_lid_hour(self):
        rc, _ = self.cli("--timeout", "3h", "--display-off")
        self.assertEqual(rc, 0)
        kwargs = self.plain.call_args.kwargs
        self.assertFalse(kwargs["display"])
        self.assertTrue(kwargs["idle"] and kwargs["disk"] and kwargs["system"])

    def test_ignored_sighup_stays_ignored_in_lid_mode(self):
        # sudo_rerun leaves SIGTSTP ignored in the child; Ctrl-Z must still stop lid mode.
        for sig in (signal.SIGHUP, signal.SIGTSTP):
            signal.signal(sig, signal.SIG_IGN)
        seen = []
        self.clock.on_sleep = lambda now: seen.append(
            (signal.getsignal(signal.SIGHUP), signal.getsignal(signal.SIGTSTP))
        )
        rc, _ = self.cli("--timeout", "5m")
        self.assertEqual(rc, 0)
        self.assertEqual(set(seen), {(signal.SIG_IGN, awake._raise_stop)})
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_unreadable_battery_stops_lid(self):
        def lose(now):
            if now >= 60:
                self.battery = None

        self.clock.on_sleep = lose
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("could not read the power source or battery charge; stopped", out)
        # Stops at the third failed read in a row.
        self.assertEqual(self.clock.now, 1000.0 + 60 * awake.AWAKE_UNREADABLE_READS)
        self.plain.assert_not_called()

    def test_one_failed_read_keeps_lid_mode(self):
        def blip(now):
            self.battery = None if now == 60 else bat(80, "AC Power")

        self.clock.on_sleep = blip
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("time is up", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 60)

    def test_reset_flag_reapplied(self):
        def reset(now):
            if now == 60:
                self.disabled = False

        self.clock.on_sleep = reset
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "1", "0"])
        self.assertIn("setting it again", out)

    def test_wall_clock_deadline_after_sleep(self):
        def mac_slept(now):
            if now == 60:
                self.clock.now += 60 * 60 * 3
                self.disabled = False

        self.clock.on_sleep = mac_slept
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("time is up", out)

    def test_clock_set_back_still_ends_at_cap(self):
        def set_back(now):
            if self.clock.mono == 50.0 + 60:
                self.clock.now -= 60 * 60 * 3

        self.clock.on_sleep = set_back
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.clock.mono, 50.0 + 60 * 60)
        self.assertEqual(self.sets(), ["1", "0"])

    def test_unreadable_pmset_at_start_reverts_and_keeps_watchdog(self):
        self.g_fails = True
        rc, out = self.cli()
        self.assertEqual(rc, 1)
        self.assertIn("could not read pmset -g", out)
        self.assertIn("SleepDisabled is not 0", out)
        self.assertEqual(self.sets(), ["0"])
        self.popen.return_value.kill.assert_not_called()

    def test_signal_as_cleanup_starts_still_reverts(self):
        real, calls = awake._ignore_stops, []

        def signal_in_finally():
            real()
            calls.append(1)
            if len(calls) == 2:
                raise awake.LidStop("SIGHUP")

        with mock.patch.object(awake, "_ignore_stops", signal_in_finally):
            rc, out = self.cli("--timeout", "1m")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("stopped by SIGHUP", out)

    def test_leftover_flag_noted(self):
        self.disabled = True
        rc, out = self.cli("--timeout", "1m")
        self.assertEqual(rc, 0)
        self.assertIn("already 1", out)
        self.assertFalse(self.disabled)

    def test_failed_revert_errors(self):
        self.revert_failures = 99
        rc, out = self.cli("--timeout", "1m")
        self.assertEqual(rc, 1)
        self.assertIn("SleepDisabled is not 0", out)

    def test_setup_failure_still_reports_revert(self):
        def g_fails_after_set(cmd):
            result = self.fake_run(cmd)
            if cmd[1:] == ["-a", "disablesleep", "1"]:
                self.g_fails = True
            return result

        with mock.patch.object(awake, "run_cmd", g_fails_after_set):
            rc, out = self.cli("--timeout", "1m")
        self.assertEqual(rc, 1)
        self.assertIn("could not set pmset disablesleep 1", out)
        self.assertIn("SleepDisabled is not 0", out)


class AwakeMacosTest(unittest.TestCase):
    """awake_macos with caffeinate, the clock and the battery faked; real caffeinate never runs."""

    def setUp(self):
        self.code = None  # caffeinate's exit code; None while it runs
        self.batteries = []
        self.reads = 0
        self.clock = FakeClock()
        self.proc = mock.MagicMock()
        self.proc.poll.side_effect = lambda: self.code
        self.proc.wait.side_effect = self.wait
        self.proc.terminate.side_effect = self.terminated
        self.popen = mock.MagicMock(return_value=self.proc)
        for p in (
            mock.patch.object(awake.subprocess, "Popen", self.popen),
            mock.patch.object(awake, "battery_get_macos", self.battery),
            mock.patch.object(awake, "time", self.clock),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.handlers = {s: signal.getsignal(s) for s in awake.LID_SIGNALS}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self.handlers.items()])

    def terminated(self):
        self.code = -signal.SIGTERM

    def wait(self, timeout=None):
        """Popen.wait stand-in: time passes on the fake clock until caffeinate exits."""
        if timeout is not None:
            self.clock.sleep(timeout)
            if self.code is None:
                raise subprocess.TimeoutExpired("caffeinate", timeout)
        for _ in range(1000):
            if self.code is not None:
                return self.code
            self.clock.sleep(awake.LID_POLL)
        raise AssertionError("caffeinate never exited")

    def exits_at(self, seconds, code=0):
        self.clock.on_sleep = lambda now: setattr(self, "code", code) if now >= seconds else None

    def battery(self):
        self.reads += 1
        return self.batteries.pop(0)

    def awake(self, floor, waitpid=None):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            rc = awake.awake_macos(
                False, False, False, False, False, 60 * 60 * 3, waitpid, floor
            )
        return rc, out.getvalue()

    def test_no_floor_no_battery_reads_and_tied_to_awake(self):
        self.exits_at(60)
        self.assertEqual(self.awake(None)[0], 0)
        self.assertEqual(self.reads, 0)
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[-2:], ["-w", str(os.getpid())])
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])
        self.proc.terminate.assert_not_called()
        # One wait until the end, so caffeinate's exit is seen at once.
        self.assertEqual(self.proc.wait.call_args_list[0], mock.call(timeout=60 * 60 * 3))

    def test_floor_waits_until_next_battery_check(self):
        self.exits_at(30)
        self.assertEqual(self.awake(40)[0], 0)
        self.assertEqual(self.proc.wait.call_args_list[0], mock.call(timeout=awake.LID_POLL))
        self.assertEqual(self.reads, 0)

    def test_waitpid_kept(self):
        self.exits_at(60)
        self.awake(None, waitpid=4242)
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd.count("-w"), 1)
        self.assertEqual(cmd[-2:], ["-w", "4242"])

    def test_wall_clock_deadline_releases_caffeinate(self):
        rc, out = self.awake(None)
        self.assertEqual(rc, 0)
        self.assertIn("Awake: time is up", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 60 * 3)
        self.proc.terminate.assert_called_once()

    def test_stop_during_launch_still_terminates(self):
        def launch(cmd, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            return self.proc

        self.popen.side_effect = launch
        rc, out = self.awake(40)
        self.assertEqual(rc, 0)
        self.assertIn("stopped by SIGTERM", out)
        self.proc.terminate.assert_called_once()

    def test_ignored_sighup_kept_other_stops_installed(self):
        for sig in (signal.SIGHUP, signal.SIGTSTP):
            signal.signal(sig, signal.SIG_IGN)
        seen = []

        def record(now):
            seen.append((signal.getsignal(signal.SIGHUP), signal.getsignal(signal.SIGTSTP)))
            self.code = 0

        self.clock.on_sleep = record
        self.assertEqual(self.awake(None)[0], 0)
        self.assertEqual(seen, [(signal.SIG_IGN, awake._raise_stop)])
        self.assertIs(signal.getsignal(signal.SIGTSTP), signal.SIG_IGN)

    def test_signal_during_cleanup_ignore_step(self):
        real, calls = awake._ignore_stops, []

        def signal_midway():
            calls.append(1)
            if len(calls) == 1:
                os.kill(os.getpid(), signal.SIGINT)
            real()

        self.exits_at(60, code=3)
        with mock.patch.object(awake, "_ignore_stops", signal_midway):
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                rc, _ = self.awake(None)
        self.assertEqual(rc, 1)
        self.assertEqual({s: signal.getsignal(s) for s in awake.LID_SIGNALS}, self.handlers)

    def test_on_ac_runs_until_caffeinate_ends(self):
        self.exits_at(60 * 3)
        self.batteries = [bat(10, "AC Power")] * 2
        self.assertEqual(self.awake(40)[0], 0)
        self.assertEqual(self.reads, 2)
        self.proc.terminate.assert_not_called()

    def test_switch_to_battery_at_floor_stops(self):
        self.batteries = [bat(41), bat(30, "AC Power"), bat(40)]
        rc, out = self.awake(40)
        self.assertEqual(rc, 0)
        self.assertIn("battery at 40%, at or below --stop-battery 40%; stopped", out)
        self.assertEqual(self.clock.now, 1000.0 + awake.LID_POLL * 3)
        self.proc.terminate.assert_called_once()

    def test_unreadable_battery_stops_after_three_reads_in_a_row(self):
        self.batteries = [None, bat(None), bat(80), None, bat(50, None), None]
        rc, out = self.awake(40)
        self.assertEqual(rc, 0)
        self.assertEqual(self.reads, 6)
        self.assertIn("could not read the power source or battery charge; stopped", out)
        self.proc.terminate.assert_called_once()

    def test_unreadable_battery_skipped_then_caffeinate_ends(self):
        self.exits_at(60 * 3)
        self.batteries = [None, bat(None)]
        rc, out = self.awake(40)
        self.assertEqual(rc, 0)
        self.assertNotIn("stopped", out)
        self.proc.terminate.assert_not_called()

    def test_ac_unreadable_charge_never_stops(self):
        self.exits_at(60 * 5)
        self.batteries = [bat(None, "AC Power")] * 4
        self.assertEqual(self.awake(40)[0], 0)
        self.proc.terminate.assert_not_called()

    def test_stop_signals_terminate_caffeinate(self):
        for sig in awake.LID_SIGNALS:
            with self.subTest(sig=sig):
                self.code = None
                self.proc.reset_mock()
                self.clock.on_sleep = lambda now, sig=sig: os.kill(os.getpid(), sig)
                rc, out = self.awake(None)
                self.assertEqual(rc, 0)
                self.assertIn(f"stopped by {sig.name}", out)
                self.proc.terminate.assert_called_once()
                self.assertEqual({s: signal.getsignal(s) for s in awake.LID_SIGNALS}, self.handlers)

    def test_stop_signal_during_cleanup_still_terminates(self):
        for name, batteries, first in (
            ("battery stop", [bat(40)], None),
            ("Ctrl-C", [], signal.SIGINT),
        ):
            for sig in (signal.SIGTERM, signal.SIGHUP):
                with self.subTest(name=name, sig=sig):
                    self.code, self.batteries = None, list(batteries)
                    self.proc.reset_mock()
                    self.clock.on_sleep = lambda now, first=first: (
                        os.kill(os.getpid(), first) if first else None
                    )

                    def terminate(sig=sig):
                        os.kill(os.getpid(), sig)
                        self.terminated()

                    self.proc.terminate.side_effect = terminate
                    with mock.patch("sys.stderr", new_callable=io.StringIO):
                        rc, _ = self.awake(40)
                    self.assertEqual(rc, 0)
                    self.proc.terminate.assert_called_once()
                    self.assertEqual(self.proc.wait.call_args_list[-1], mock.call())
                    restored = {s: signal.getsignal(s) for s in awake.LID_SIGNALS}
                    self.assertEqual(restored, self.handlers)

    def test_caffeinate_failure(self):
        self.exits_at(60, code=3)
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(self.awake(40)[0], 1)


class SudoRerunTest(unittest.TestCase):
    """common.sudo_rerun with Popen faked; real sudo never runs."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.script = os.path.join(self.dir, "settings.py")
        Path(self.script).write_text("")
        self.proc = mock.MagicMock()
        self.proc.wait.return_value = 0
        self.popen = mock.MagicMock(return_value=self.proc)
        drop = ("PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__")
        env = {k: v for k, v in os.environ.items() if k not in drop}
        main = mock.MagicMock(__file__=self.script)
        for p in (
            mock.patch.object(common.subprocess, "Popen", self.popen),
            mock.patch.dict(common.os.environ, env, clear=True),
            mock.patch.dict(sys.modules, {"__main__": main}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_command_and_result(self):
        self.proc.wait.return_value = 80
        self.assertEqual(common.sudo_rerun(["awake", "--lid-child"]), (80, False))
        self.popen.assert_called_once_with(
            ["sudo", "--", sys.executable, "-E", "-s", self.script, "awake", "--lid-child"]
        )

    def test_refuses_unsafe_paths(self):
        cases = (
            ({"PYTHONEXECUTABLE": "/tmp/x"}, self.script, sys.executable),
            ({"__PYVENV_LAUNCHER__": "/tmp/x"}, self.script, sys.executable),
            ({}, "settings.py", sys.executable),
            ({}, os.path.join(self.dir, "missing.py"), sys.executable),
            ({}, self.script, "python3"),
        )
        for env, script, exe in cases:
            with self.subTest(env=env, script=script, exe=exe):
                sys.modules["__main__"].__file__ = script
                with mock.patch.dict(common.os.environ, env), mock.patch.object(
                    common.sys, "executable", exe
                ):
                    with self.assertRaises(RuntimeError):
                        common.sudo_rerun([])
        self.popen.assert_not_called()

    def test_ctrl_z_ignored_while_waiting(self):
        before = signal.getsignal(signal.SIGTSTP)
        seen = []
        self.proc.wait.side_effect = lambda: seen.append(signal.getsignal(signal.SIGTSTP)) or 1
        self.assertEqual(common.sudo_rerun([]), (1, False))
        self.assertEqual(seen, [signal.SIG_IGN])
        self.assertEqual(signal.getsignal(signal.SIGTSTP), before)

    def test_ctrl_c_recorded_and_wait_continues(self):
        before = signal.getsignal(signal.SIGINT)

        def child_finishes_after_ctrl_c():
            os.kill(os.getpid(), signal.SIGINT)
            return 80

        self.proc.wait.side_effect = child_finishes_after_ctrl_c
        self.assertEqual(common.sudo_rerun([]), (80, True))
        self.assertEqual(signal.getsignal(signal.SIGINT), before)


if __name__ == "__main__":
    unittest.main()
