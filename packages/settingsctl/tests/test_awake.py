"""Tests for awake lid mode, pmset parsing and battery parsing; every subprocess is faked.

Run from the repo root: python -m unittest discover -s packages/settingsctl/tests
"""

import fcntl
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


class LidCheckTest(unittest.TestCase):
    def test_ok(self):
        self.assertIsNone(awake.lid_check(60 * 60, 20, bat(50)))
        self.assertIsNone(awake.lid_check(60 * 10, 20, bat(5, "AC Power")))

    def test_refusals(self):
        cases = {
            "no internal battery": (60 * 60, None),
            "1h maximum": (60 * 60 + 1, bat(50)),
            "below --min-battery 20%": (60 * 60, bat(19)),
            "could not read": (60 * 60, bat(None)),
        }
        for why, (timeout, info) in cases.items():
            with self.subTest(why=why):
                self.assertIn(why, awake.lid_check(timeout, 20, info))

    def test_stop_reason(self):
        self.assertIsNone(awake.lid_stop_reason(bat(30), 20))
        self.assertIsNone(awake.lid_stop_reason(bat(5, "AC Power"), 20))
        self.assertIn("below 20%", awake.lid_stop_reason(bat(19), 20))
        self.assertIn("could not read", awake.lid_stop_reason(None, 20))
        self.assertIn("could not read", awake.lid_stop_reason(bat(None), 20))
        self.assertIn("below 20%", awake.lid_stop_reason(bat(19, None), 20))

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
            mock.patch.object(awake, "battery_get_macos", lambda: self.battery),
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
        self.assertEqual(self.plain.call_args.args[5], awake.DEFAULT_TIMEOUT)

    def test_child_args_from_parsed_options(self):
        self.root = False
        self.cli("--display-off", "--min-battery", "30", "--timeout", "30m", "--")
        self.assertEqual(
            self.sudo.call_args.args[0],
            ["awake", "--lid", "--timeout", "1800", "--min-battery", "30", "--display-off"]
            + ["--lid-child", "--lid-parent", str(os.getpid())],
        )

    def test_parent_exit_codes(self):
        self.root = False
        cases = (
            ((80, False), 0),
            ((80, True), 0),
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
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertIn("stopped by its parent process exiting", out)
        self.assertNotIn("1", self.sets())

    def test_child_parent_gone_before_display_off(self):
        alive = iter([True, False])
        with mock.patch.object(awake, "_alive", lambda pid: next(alive)):
            rc, _ = self.cli("--lid-child", "--lid-parent", "4242", "--display-off")
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertNotIn(["displaysleepnow"], self.calls)
        self.assertEqual(self.sets(), ["1", "0"])

    def test_child_stops_when_parent_goes(self):
        alive = [True]
        self.clock.on_sleep = lambda now: alive.__setitem__(0, now < 60 * 2)
        with mock.patch.object(awake, "_alive", lambda pid: alive[0]):
            rc, out = self.cli("--lid-child", "--lid-parent", "4242")
        self.assertEqual(rc, awake.LID_CHILD_DONE)
        self.assertIn("stopped by its parent process exiting", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 2)
        self.assertEqual(self.sets(), ["1", "0"])

    def test_child_parent_must_be_positive(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                self.assertEqual(self.cli("--lid-child", "--lid-parent", value)[0], 2)
        self.assertEqual(self.sets(), [])

    def test_child_never_falls_back_as_root(self):
        cases = ((True, bat(10)), (False, bat(80)), (True, None))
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
        for args, info in (((), None), (("--no-lid",), bat(80)), (("--timeout", "2h"), bat(80))):
            with self.subTest(args=args):
                self.battery = info
                self.assertEqual(self.cli(*args)[0], 0)
        self.sudo.assert_not_called()

    def test_low_battery_falls_back(self):
        self.battery = bat(10)
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("lid mode off (battery at 10%", out)
        self.assertEqual(self.sets(), [])
        self.assertEqual(self.plain.call_args.args[5], awake.DEFAULT_TIMEOUT)

    def test_long_timeout_falls_back(self):
        rc, out = self.cli("--timeout", "2h")
        self.assertEqual(rc, 0)
        self.assertIn("1h maximum", out)
        self.assertEqual(self.plain.call_args.args[5], 60 * 60 * 2)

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

    def test_unknown_power_source_counts_as_battery(self):
        self.battery = bat(10, None)
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertIn("below --min-battery", out)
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
            (("--min-battery", "30"), None, "no internal battery"),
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

    def test_battery_drop_turns_lid_off_and_keeps_awake(self):
        def drain(now):
            if now >= 60 * 2:
                self.battery = bat(15)

        self.battery = bat(30)
        self.clock.on_sleep = drain
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("below 20%: lid mode off", out)
        self.assertEqual(self.clock.now, 1000.0 + 60 * 60)

    def test_failed_battery_revert_retried(self):
        self.revert_failures = 1
        self.battery = bat(30)

        def drain(now):
            if now >= 60:
                self.battery = bat(15)

        self.clock.on_sleep = drain
        rc, out = self.cli()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.sets(), ["1", "0", "0"])
        self.assertIn("could not re-enable sleep; retrying", out)
        self.assertIn("Lid: sleep re-enabled\n", out)

    def test_unreadable_battery_stops_lid(self):
        def lose(now):
            if now >= 60:
                self.battery = None

        self.clock.on_sleep = lose
        rc, out = self.cli()
        self.assertEqual(rc, 0)
        self.assertEqual(self.sets(), ["1", "0"])
        self.assertIn("could not read the battery charge: lid mode off", out)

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
