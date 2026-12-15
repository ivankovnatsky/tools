"""Shared utilities: AliasedGroup, constants, platform detection, state helpers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import click

# Ensure system binaries are available during Nix activation
os.environ["PATH"] = "/usr/bin:/bin:/usr/sbin:" + os.environ.get("PATH", "")
DISPLAYPLACER_PATH = "/opt/homebrew/bin/displayplacer"
TURNOFF_VOLUME_SET = 6

# Command aliases
COMMAND_ALIASES = {
    "a": "appearance",
    "m": "menubar",
    "s": "scaling",
    "scale": "scaling",
    "d": "dock",
    "ah": "autohide",
    "scroll": "scrolling",
    "loc": "location",
    "w": "awake",
    "sp": "spaces",
    "space": "spaces",
    "desktop": "spaces",
    "desktops": "spaces",
    "win": "windows",
    "vol": "volume",
    "v": "volume",
    "ac": "accessibility",
    "acc": "accessibility",
    "fda": "fulldiskaccess",
    "fd": "fulldiskaccess",
    "li": "login",
    "off": "turnoff",
    "b": "battery",
    "bat": "battery",
    "cf": "cpufreq",
    "freq": "cpufreq",
    "h": "help",
}

# Build reverse mapping: command -> list of aliases
REVERSE_ALIASES: dict[str, list[str]] = {}
for _alias, _target in COMMAND_ALIASES.items():
    REVERSE_ALIASES.setdefault(_target, []).append(_alias)


class AliasedGroup(click.Group):
    def get_command(self, ctx, cmd_name):
        rv = click.Group.get_command(self, ctx, cmd_name)
        if rv is not None:
            return rv
        target = COMMAND_ALIASES.get(cmd_name)
        if target:
            return click.Group.get_command(self, ctx, target)
        return None

    def resolve_command(self, ctx, args):
        cmd_name = args[0] if args else None
        if cmd_name and cmd_name in COMMAND_ALIASES:
            args = [COMMAND_ALIASES[cmd_name]] + args[1:]
        return super().resolve_command(ctx, args)

    def format_commands(self, ctx, formatter):
        commands = []
        for subcommand in self.list_commands(ctx):
            cmd = self.commands.get(subcommand)
            if cmd is None or cmd.hidden:
                continue
            help_text = cmd.get_short_help_str(limit=150)
            aliases = REVERSE_ALIASES.get(subcommand, [])
            if aliases:
                display = f"{subcommand} ({','.join(sorted(aliases))})"
            else:
                display = subcommand
            commands.append((display, help_text))
        if commands:
            with formatter.section("Commands"):
                formatter.write_dl(commands)


# Platform Detection
def is_macos() -> bool:
    import platform

    return platform.system() == "Darwin"


def is_linux() -> bool:
    import platform

    return platform.system() == "Linux"


def is_kde() -> bool:
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    if "KDE" in desktop or "Plasma" in desktop:
        return True
    try:
        subprocess.run(["pgrep", "plasmashell"], check=True, capture_output=True)
        return True
    except subprocess.CalledProcessError:
        return False


def quit_app(app_name: str) -> bool:
    """Quit a running macOS app by name. Returns True if quit (or not running)."""
    script = f'tell application "{app_name}" to quit'
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    return result.returncode == 0


NO_STATE = False


def state_disabled() -> bool:
    """True under `settings --no-state`: no command reads or writes the state dir."""
    return NO_STATE


def _user_home() -> Path:
    """Home of the user the state belongs to.

    Root under sudo (nix-darwin activation) uses SUDO_USER's home, since its own is
    /var/root. Anyone else uses their passwd home: home-manager activation runs as
    the user with SUDO_USER=root and HOME possibly still /var/root.
    """
    import pwd

    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user and sudo_user != "root":
        return Path(pwd.getpwnam(sudo_user).pw_dir)
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _get_state_dir() -> Path:
    """Return persistent state directory (~/.local/state/settings/)."""
    if state_disabled():
        raise RuntimeError("state directory used under --no-state")
    d = _user_home() / ".local" / "state" / "settings"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_state(name: str) -> list[str]:
    """Names in the comma-separated state file `name`; [] when absent or under --no-state."""
    if state_disabled():
        return []
    path = _get_state_dir() / name
    if not path.exists():
        return []
    return [a.strip() for a in path.read_text().split(",") if a.strip()]


def list_state_matches(name: str, items: list[str]) -> bool:
    if state_disabled():
        return False
    path = _get_state_dir() / name
    return path.exists() and path.read_text().strip() == ",".join(sorted(items))


def write_list_state(name: str, items: list[str]) -> None:
    """Record items sorted in state file `name`; a failed write only warns."""
    if state_disabled():
        return
    try:
        (_get_state_dir() / name).write_text(",".join(sorted(items)))
    except Exception as e:
        print(f"Warning: could not write state: {e}", file=sys.stderr)


def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    """Run cmd; (exit code, stdout, stderr). A missing binary is exit 127."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as e:
        return 127, "", str(e)
    return result.returncode, result.stdout, result.stderr


def is_root() -> bool:
    return os.geteuid() == 0


def sudo_rerun(extra: list[str]) -> tuple[int, int | None]:
    """Run this command again as root through sudo, adding `extra`, and wait for it.

    Returns (exit code, first stop signal seen while waiting). Raises RuntimeError if the
    script or interpreter can't be resolved safely.
    """
    if os.environ.get("PYTHONEXECUTABLE"):
        raise RuntimeError("PYTHONEXECUTABLE is set")
    script = getattr(sys.modules.get("__main__"), "__file__", None)
    if not (script and os.path.isabs(script) and os.path.isfile(script)):
        raise RuntimeError("could not resolve this script's path")
    if not os.path.isfile(sys.executable):
        raise RuntimeError("could not resolve the Python interpreter")
    import signal

    seen: list[int] = []
    proc: list[subprocess.Popen] = []

    def record(signum, frame):
        # Not fatal here: the root process must get to clean up. The tty sends SIGINT to it too.
        seen.append(signum)
        if signum != signal.SIGINT and proc:
            try:
                proc[0].send_signal(signum)
            except OSError:
                pass

    sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    old = {sig: signal.signal(sig, record) for sig in sigs}
    try:
        cmd = ["sudo", "--", sys.executable, script, *sys.argv[1:], *extra]
        proc.append(subprocess.Popen(cmd))
        # wait(), never run(): run() kills the child on Ctrl-C, and sudo is setuid.
        rc = proc[0].wait()
    except FileNotFoundError:
        raise RuntimeError("sudo not found") from None
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    return rc, (seen[0] if seen else None)


def require_root(what: str) -> None:
    """Exit 1 with a clear message unless running as root."""
    if not is_root():
        import sys

        print(f"Error: {what} needs root; run with sudo", file=sys.stderr)
        raise SystemExit(1)
