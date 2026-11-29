"""Per-OS hardcoded paths for system utilities.

The reconcilers used to receive every binary path through the config
dict, injected by the nix-config module from `${pkgs.foo}/bin`. That
coupled the runtime to nix-store hashes and forced every nixpkgs bump
to flow through the activation config.

This module replaces that injection for tier-1 system utilities —
tools that ship with the OS and live at stable, hand-writable paths.
Tier-2 tool managers (`bun`, `uv`, `nodejs`, `python`) still come
through the config dict for now.

Linux is treated as a generic distribution (Arch, Debian, Fedora, ...)
using `/usr/bin/<tool>`; all of them merge /bin and /sbin into /usr, and
Arch also links /usr/sbin to /usr/bin, so the `/usr/sbin` paths below
resolve on every one. NixOS is recognised by its `/etc/NIXOS` marker and
uses its system-profile paths (`/run/current-system/sw/bin/<tool>`).
"""

import os
import sys

# macOS: standard locations from the base system / Xcode CLT.
_DARWIN = {
    "git": "/usr/bin/git",
    "curl": "/usr/bin/curl",
    "bash": "/bin/bash",
    "perl": "/usr/bin/perl",
    "brew": "/opt/homebrew/bin/brew",
    "mas": "/opt/homebrew/bin/mas",
    "defaults": "/usr/bin/defaults",
    "killall": "/usr/bin/killall",
    "activateSettings": (
        "/System/Library/PrivateFrameworks/SystemAdministration.framework"
        "/Resources/activateSettings"
    ),
}

# Generic Linux (Debian, Arch, Ubuntu, Fedora, ...).
_LINUX = {
    "git": "/usr/bin/git",
    "curl": "/usr/bin/curl",
    "bash": "/bin/bash",
    "perl": "/usr/bin/perl",
    "systemctl": "/usr/bin/systemctl",
    "loginctl": "/usr/bin/loginctl",
    "pacman": "/usr/bin/pacman",
    "useradd": "/usr/sbin/useradd",
    "usermod": "/usr/sbin/usermod",
    "userdel": "/usr/sbin/userdel",
    "groupadd": "/usr/sbin/groupadd",
    "stat": "/usr/bin/stat",
    "systemd-analyze": "/usr/bin/systemd-analyze",
}

# NixOS variant of Linux: stable system-profile paths, no per-build
# hash baked in. Only what desktop uses today; dropped when it leaves NixOS.
_NIXOS = {
    "git": "/run/current-system/sw/bin/git",
    "curl": "/run/current-system/sw/bin/curl",
    "bash": "/run/current-system/sw/bin/bash",
    "perl": "/run/current-system/sw/bin/perl",
    "stat": "/run/current-system/sw/bin/stat",
    "systemctl": "/run/current-system/sw/bin/systemctl",
    "systemd-analyze": "/run/current-system/sw/bin/systemd-analyze",
}


def system_kind() -> str:
    """The path table in use: darwin, nixos, or linux (any other Linux, Arch included)."""
    if sys.platform == "darwin":
        return "darwin"
    if os.path.exists("/etc/NIXOS"):
        return "nixos"
    return "linux"


_TABLES = {"darwin": _DARWIN, "nixos": _NIXOS, "linux": _LINUX}


def _table():
    return _TABLES[system_kind()]


def system_path(name: str) -> str | None:
    """Return the hardcoded path for a system binary, whether or not it exists."""
    return _table().get(name)


def system_bin(name: str) -> str:
    """Return the absolute path to a system binary.

    Raises KeyError if the name is unknown, FileNotFoundError if the
    hardcoded path does not exist on disk.
    """
    table = _table()
    if name not in table:
        raise KeyError(
            f"system_paths: no entry for {name!r} on {system_kind()} (known: {sorted(table)})"
        )
    path = table[name]
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"system_paths: {name!r} expected at {path} but the file does not exist"
        )
    return path


def system_bin_optional(name: str) -> str | None:
    """Like system_bin but returns None instead of raising."""
    try:
        return system_bin(name)
    except (KeyError, FileNotFoundError):
        return None


def system_dir(name: str) -> str:
    """Return the directory containing a system binary (for PATH building)."""
    return os.path.dirname(system_bin(name))


def system_dir_optional(name: str) -> str | None:
    """Like system_dir but returns None instead of raising."""
    path = system_bin_optional(name)
    return os.path.dirname(path) if path else None
