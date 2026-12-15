"""Awake: Prevent system from sleeping (macOS + Linux)."""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime

import click

from battery import battery_get_macos
from common import is_linux, is_macos, is_root, run_cmd, sudo_rerun
from sleep import PMSET, sleep_parse_live

DEFAULT_TIMEOUT = 43200  # 12 hours in seconds

DURATION_SUFFIXES = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class Duration(click.ParamType):
    """Duration like '30m', '2h', '90s', '1d', or raw seconds."""

    name = "duration"

    def convert(self, value, param, ctx):
        if isinstance(value, int):
            return value
        text = str(value).strip().lower()
        try:
            if text and text[-1] in DURATION_SUFFIXES:
                seconds = int(text[:-1]) * DURATION_SUFFIXES[text[-1]]
            else:
                seconds = int(text)
        except ValueError:
            self.fail(f"{value!r} is not a valid duration (e.g. 90s, 15m, 2h, 1d)")
        if seconds <= 0:
            self.fail(f"{value!r} must be above 0")
        return seconds


def awake_macos(
    display: bool,
    idle: bool,
    disk: bool,
    system: bool,
    user_active: bool,
    timeout: int | None,
    waitpid: int | None,
) -> int:
    """Prevent sleep on macOS using caffeinate(8)."""
    cmd: list[str] = ["/usr/bin/caffeinate"]
    if display:
        cmd.append("-d")
    if idle:
        cmd.append("-i")
    if disk:
        cmd.append("-m")
    if system:
        cmd.append("-s")
    if user_active:
        cmd.append("-u")
    if timeout is not None:
        cmd.extend(["-t", str(timeout)])
    if waitpid is not None:
        cmd.extend(["-w", str(waitpid)])
    print(f"Running: {' '.join(cmd)}")
    try:
        subprocess.run(cmd, check=True)
        return 0
    except KeyboardInterrupt:
        print("\nStopped")
        return 0
    except subprocess.CalledProcessError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


LID_MAX_TIMEOUT = 60 * 60
LID_POLL = 60
LID_WATCHDOG_POLL = 5  # seconds
LID_WATCHDOG_MARGIN = 60 * 2
LID_MIN_BATTERY = 20
LID_LOCK = "/var/run/settings-awake-lid.lock"
# Exit codes of the sudo child (--lid-child): lid mode ran (DONE + its exit code), or not.
LID_CHILD_DONE = 80
LID_CHILD_NOT_STARTED = 82
LID_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)

# Runs detached. After the parent exits, or the deadline passes (wall or monotonic clock,
# whichever is first), it reverts unless a newer run holds the lock, and checks the revert
# stuck. Parses SleepDisabled itself so a broken import can't skip the revert.
LID_WATCHDOG = r"""
import fcntl, os, re, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_DFL)
pid, deadline, lock, pmset = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4]
poll = float(sys.argv[5])
mono = time.monotonic() + deadline - time.time()
alive = True
while time.time() < deadline and time.monotonic() < mono:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        alive = False
        break
    time.sleep(poll)
try:
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # Parent gone: a newer run holds it. Parent alive: revert only its own hung run.
        if not alive or os.read(fd, 32).decode().strip() != str(pid):
            sys.exit(0)
except Exception:
    pass


def reverted():
    out = subprocess.run([pmset, "-g"], capture_output=True, text=True).stdout
    flag = re.search(r"^\s*SleepDisabled\s+(\d+)", out, re.MULTILINE)
    return "System-wide power settings" in out and not (flag and flag.group(1) != "0")


for _ in range(5):
    try:
        subprocess.run([pmset, "-a", "disablesleep", "0"])
        # Waiting first lets an in-flight `disablesleep 1` land before the check.
        time.sleep(poll)
        if reverted():
            break
    except Exception:
        time.sleep(poll)
"""


class LidStop(Exception):
    """Raised from a stop signal so the revert in `finally` runs."""


class LidError(Exception):
    """Lid mode could not be set up."""


def lid_on_battery(info: dict) -> bool:
    # An unknown source counts as battery, so the floor still applies.
    return info.get("source") != "AC Power"


def lid_check(timeout: int, min_battery: int, info: dict | None) -> str | None:
    """Why lid mode must not start, or None."""
    if info is None:
        return "pmset shows no internal battery"
    if timeout > LID_MAX_TIMEOUT:
        return "--timeout is above its 1h maximum"
    if info.get("percent") is None:
        return "could not read the battery charge"
    if lid_on_battery(info) and info["percent"] < min_battery:
        return f"battery at {info['percent']}%, below --min-battery {min_battery}%"
    return None


def lid_stop_reason(info: dict | None, min_battery: int) -> str | None:
    """Why a running lid mode must end; an unreadable battery ends it too."""
    percent = info.get("percent") if info else None
    if percent is None:
        return "could not read the battery charge"
    if lid_on_battery(info) and percent < min_battery:
        return f"battery at {percent}%, below {min_battery}%"
    return None


def lid_flag() -> bool | None:
    """Current SleepDisabled, or None if pmset fails."""
    rc, out, _ = run_cmd([PMSET, "-g"])
    lid = sleep_parse_live(out)["lid"] if rc == 0 else None
    return None if lid is None else not lid


def lid_set(on: bool) -> bool:
    rc, _, _ = run_cmd([PMSET, "-a", "disablesleep", "1" if on else "0"])
    return rc == 0


def lid_lock() -> int | None:
    """Hold the lid-mode lock for this process, or None if another run holds it."""
    fd = os.open(LID_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def lid_lock_busy() -> bool:
    """Whether another lid-mode run holds the lock; works without root."""
    try:
        fd = os.open(LID_LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def lid_as_root() -> str | None:
    """Run lid mode in a sudo child; exits unless it never started, then returns why."""
    if lid_lock_busy():
        return "another lid-mode run is active"
    print("Lid mode (pmset disablesleep) needs root; asking sudo", file=sys.stderr)
    try:
        rc, sig = sudo_rerun(["--lid-child"])
    except RuntimeError as e:
        return str(e)
    if rc in (LID_CHILD_DONE, LID_CHILD_DONE + 1):
        sys.exit(rc - LID_CHILD_DONE)
    if rc < 0:
        sys.exit(128 - rc)
    if sig is not None:
        # Ctrl-C at the password prompt means stop, not a 12h fallback.
        sys.exit(128 + sig)
    return "sudo was refused, or lid mode could not start as root"


def lid_off(watchdog: subprocess.Popen) -> bool:
    """Re-enable sleep; the watchdog stays as a fallback if that fails."""
    reverted = lid_set(False) and lid_flag() is False
    if reverted:
        # SIGKILL: an inherited SIG_IGN can't stop it, even before the script starts.
        watchdog.kill()
        watchdog.wait()
    return reverted


def _say(text: str, err: bool = False) -> None:
    # The terminal may be gone after SIGHUP; printing must not block the revert.
    try:
        print(text, file=sys.stderr if err else sys.stdout, flush=True)
    except OSError:
        pass


def _ignore_stops() -> None:
    for sig in LID_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def _raise_stop(signum, frame):
    # Later signals must not interrupt the revert.
    _ignore_stops()
    raise LidStop(signal.Signals(signum).name)


def _restore(handlers: dict) -> None:
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


def awake_lid(timeout: int, min_battery: int, keep_display: bool) -> int | None:
    """Keep a laptop awake with the lid closed via `pmset disablesleep` (macOS).

    None if another lid-mode run holds the lock.
    """
    handlers = {sig: signal.getsignal(sig) for sig in LID_SIGNALS}
    # No stop signal between taking the lock and arming the watchdog.
    _ignore_stops()
    lock = lid_lock()
    if lock is None:
        _restore(handlers)
        return None
    wall, mono = time.time() + timeout, time.monotonic() + timeout
    watchdog = subprocess.Popen(
        [sys.executable, "-I", "-c", LID_WATCHDOG, str(os.getpid())]
        + [str(wall + LID_WATCHDOG_MARGIN), LID_LOCK, PMSET, str(LID_WATCHDOG_POLL)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    caffeinate = None
    lid_on, reverted, stopped, error = True, False, None, None

    def left() -> float:
        # Wall clock counts time the Mac slept; monotonic ignores clock changes.
        return min(wall - time.time(), mono - time.monotonic())

    try:
        for sig in LID_SIGNALS:
            signal.signal(sig, _raise_stop)
        leftover = lid_flag()
        if leftover is None:
            raise LidError("could not read pmset -g")
        if leftover:
            _say("Lid: SleepDisabled was already 1 (left over); it is reverted at the end")
        if not lid_set(True) or not lid_flag():
            raise LidError("could not set pmset disablesleep 1")
        # Own session: Ctrl-Z must not stop it; -w still ends it with this process.
        caffeinate = subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-m", "-s", "-w", str(os.getpid())],
            start_new_session=True,
        )
        until = datetime.fromtimestamp(wall)
        _say(f"Lid: sleep disabled until {until:%H:%M}; the lid can be closed")
        _say(f"Lid: lid mode ends on battery below {min_battery}%; Ctrl-C to stop")
        if not keep_display:
            run_cmd([PMSET, "displaysleepnow"])
            _say("Lid: display off (--keep-display to skip)")

        while (remaining := left()) > 0:
            time.sleep(min(LID_POLL, remaining))
            if left() <= 0:
                break
            if not lid_on:
                if not reverted and (reverted := lid_off(watchdog)):
                    _say("Lid: sleep re-enabled")
                continue
            why = lid_stop_reason(battery_get_macos(), min_battery)
            if why:
                lid_on, reverted = False, lid_off(watchdog)
                _say(
                    f"Warning: {why}: lid mode off; awake without it until {until:%H:%M}",
                    err=True,
                )
                if not reverted:
                    _say("Error: could not re-enable sleep; retrying", err=True)
                continue
            # macOS can reset the flag on a power source switch.
            if lid_flag() is False:
                _say("Lid: SleepDisabled was reset; setting it again")
                lid_set(True)
        _say("Lid: time is up")
    except KeyboardInterrupt:
        stopped = "SIGINT"
    except LidStop as e:
        stopped = str(e)
    except LidError as e:
        error = str(e)
    finally:
        try:
            _ignore_stops()
        except (KeyboardInterrupt, LidStop) as e:
            # A signal right as cleanup starts; the handler already ignores the rest.
            stopped = stopped or str(e) or "SIGINT"
        if not reverted:
            reverted = lid_off(watchdog)
        if caffeinate is not None:
            caffeinate.kill()
            caffeinate.wait()
        os.close(lock)
        _restore(handlers)
    if stopped:
        _say(f"Lid: stopped by {stopped}")
    if error:
        _say(f"Error: {error}", err=True)
    if not reverted:
        _say(
            f"Error: SleepDisabled is not 0; run: sudo {PMSET} -a disablesleep 0",
            err=True,
        )
        return 1
    _say("Lid: sleep re-enabled (SleepDisabled 0)")
    return 1 if error else 0


def awake_linux_systemd() -> int:
    """Prevent sleep on Linux using systemd-inhibit (indefinite)."""
    print("Preventing sleep on Linux (indefinite, Ctrl-C to stop)...")
    try:
        subprocess.run(
            [
                "systemd-inhibit",
                "--what=idle:sleep:handle-lid-switch",
                "--who=settings-awake",
                "--why=User requested to prevent sleep",
                "--mode=block",
                "sleep",
                "infinity",
            ],
            check=True,
        )
        return 0
    except KeyboardInterrupt:
        print("\nStopped")
        return 0
    except subprocess.CalledProcessError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def awake_linux_xset() -> int:
    """Prevent sleep on Linux using xset (X11, indefinite)."""
    print("Preventing sleep on Linux using xset (indefinite, Ctrl-C to stop)...")
    try:
        while True:
            subprocess.run(
                ["xset", "s", "off", "-dpms"], check=True, capture_output=True
            )
            time.sleep(60)
    except KeyboardInterrupt:
        print("\nStopped")
        return 0
    except subprocess.CalledProcessError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def open_manpage() -> int:
    """Open caffeinate(8) man page."""
    try:
        return subprocess.run(["man", "caffeinate"]).returncode
    except FileNotFoundError:
        print("Error: 'man' not found", file=sys.stderr)
        return 1


def register(cli):
    @cli.command()
    @click.option(
        "--display",
        is_flag=True,
        help="Prevent the display from sleeping (caffeinate -d).",
    )
    @click.option(
        "--idle",
        is_flag=True,
        help="Prevent the system from idle sleeping (caffeinate -i).",
    )
    @click.option(
        "--disk",
        is_flag=True,
        help="Prevent the disk from idle sleeping (caffeinate -m).",
    )
    @click.option(
        "--system",
        "system_",
        is_flag=True,
        help="Prevent the system from sleeping; AC power only (caffeinate -s).",
    )
    @click.option(
        "--user-active",
        is_flag=True,
        help="Declare user is active; turns display on if off (caffeinate -u).",
    )
    @click.option(
        "--timeout",
        type=Duration(),
        default=None,
        help=(
            "Timeout before the assertion is dropped (caffeinate -t): seconds "
            "or a duration like 90s, 15m, 2h, 1d. "
            f"Default when no flags are given: {DEFAULT_TIMEOUT} (12h); lid mode: 1h."
        ),
    )
    @click.option(
        "--waitpid",
        type=int,
        default=None,
        metavar="PID",
        help="Wait for process PID to exit, then release the assertion (caffeinate -w).",
    )
    @click.option(
        "--lid/--no-lid",
        default=None,
        help=(
            "Stay awake with the lid closed too (pmset disablesleep 1). Default "
            "on laptops: asks sudo itself, at most 1h (default 1h), always reverted. "
            "--no-lid: caffeinate only."
        ),
    )
    @click.option(
        "--min-battery",
        type=click.IntRange(1, 100),
        default=None,
        metavar="PERCENT",
        help=f"Lid mode: off on battery below this charge (default {LID_MIN_BATTERY}).",
    )
    @click.option(
        "--keep-display",
        is_flag=True,
        help="Lid mode: leave the display on at start (default turns it off).",
    )
    @click.option("--lid-child", is_flag=True, hidden=True)
    @click.option(
        "--manpage",
        is_flag=True,
        help="Open caffeinate(8) man page and exit (macOS only).",
    )
    def awake(
        display: bool,
        idle: bool,
        disk: bool,
        system_: bool,
        user_active: bool,
        timeout: int | None,
        waitpid: int | None,
        lid: bool | None,
        min_battery: int | None,
        keep_display: bool,
        lid_child: bool,
        manpage: bool,
    ):
        """Prevent system from sleeping (macOS + Linux).

        On a macOS laptop this is lid mode by default (asks sudo itself): sleep
        stays off with the lid closed too for --timeout (default and max 1h),
        with idle/system/disk assertions held, and the display is turned off.
        Battery below --min-battery or --timeout above 1h: a warning and
        caffeinate only. Battery falling below it while running: lid mode
        off, caffeinate until the timeout. Sleep is always re-enabled.
        --no-lid, or a Mac without a battery, uses caffeinate only.

        Without lid mode, options map directly to caffeinate(8) flags. With
        no options, defaults to --display --idle --disk --system
        --timeout=43200 (stop all sleep activities for 12 hours).

        On Linux, all options are ignored — the command runs indefinitely
        until interrupted.
        """
        if manpage:
            if not is_macos():
                print(
                    "Error: --manpage is macOS-only (caffeinate is not available on this platform)",
                    file=sys.stderr,
                )
                sys.exit(1)
            sys.exit(open_manpage())

        lid_options = lid or min_battery is not None or keep_display
        if not is_macos() and lid_options:
            print("Warning: lid mode is macOS-only; ignored", file=sys.stderr)
        elif is_macos() and lid is False and lid_options:
            print("Warning: --min-battery and --keep-display ignored with --no-lid", file=sys.stderr)
        elif is_macos() and lid is not False:
            info = battery_get_macos()
            # Desktops: plain awake, with a warning if lid mode was asked for.
            if info is not None or lid_options:
                caffeinate_flags = [display, idle, disk, system_, user_active]
                if any(caffeinate_flags) or waitpid is not None:
                    print(
                        "Error: lid mode takes only --timeout, --min-battery and "
                        "--keep-display; pass --no-lid for caffeinate options",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                minimum = LID_MIN_BATTERY if min_battery is None else min_battery
                lid_timeout = LID_MAX_TIMEOUT if timeout is None else timeout
                reason = lid_check(lid_timeout, minimum, info)
                if not reason and lid_child and not is_root():
                    reason = "not root under sudo"
                elif not reason and not is_root():
                    reason = lid_as_root()
                elif not reason:
                    rc = awake_lid(lid_timeout, minimum, keep_display)
                    if rc is not None:
                        sys.exit(LID_CHILD_DONE + rc if lid_child else rc)
                    reason = "another lid-mode run is active"
                print(
                    f"Warning: lid mode off ({reason}); caffeinate only",
                    file=sys.stderr,
                )
        if lid_child:
            # The unprivileged parent runs the fallback, not root.
            sys.exit(LID_CHILD_NOT_STARTED)

        if is_macos():
            no_flags = (
                not any(
                    [display, idle, disk, system_, user_active, waitpid is not None]
                )
                and timeout is None
            )
            if no_flags:
                display = idle = disk = system_ = True
                timeout = DEFAULT_TIMEOUT
            result = awake_macos(
                display, idle, disk, system_, user_active, timeout, waitpid
            )
        elif is_linux():
            if (
                any([display, idle, disk, system_, user_active, waitpid is not None])
                or timeout is not None
            ):
                print(
                    "Warning: caffeinate options are ignored on Linux; running indefinitely",
                    file=sys.stderr,
                )
            if shutil.which("systemd-inhibit"):
                result = awake_linux_systemd()
            elif shutil.which("xset"):
                result = awake_linux_xset()
            else:
                print(
                    "Error: Could not find systemd-inhibit or xset",
                    file=sys.stderr,
                )
                sys.exit(1)
        else:
            print("Unsupported platform", file=sys.stderr)
            sys.exit(1)

        if result != 0:
            sys.exit(result)
