"""What the `ini` section and its backends share: paths, labels, errors and the
backend interface."""

import os
from typing import Optional, Protocol, Tuple

from tools.user.defaults import MISSING

Groups = Tuple[str, ...]

__all__ = ["MISSING"]


class IniError(Exception):
    """Reading or writing a file failed."""


class ReadBackError(IniError):
    """A write ran but reading it back failed or differs: whether it landed is unknown."""


class Backend(Protocol):
    """Reads and writes single keys of one file format. Values are strings; a
    missing key reads as MISSING. `write` and `delete` must verify the result
    and raise ReadBackError when the command ran but the outcome is unknown."""

    def exists(self, path: str) -> bool: ...

    def read(self, path: str, groups: Groups, key: str): ...

    def inherited(self, path: str, groups: Groups, key: str):
        """The value the format's own defaults give a key missing from the file,
        when writing that same value would be a no-op; else MISSING."""

    def write(self, path: str, groups: Groups, key: str, value: str) -> None: ...

    def delete(self, path: str, groups: Groups, key: str) -> None: ...


def config_home() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    return xdg if os.path.isabs(xdg) else os.path.join(os.path.expanduser("~"), ".config")


def declared_path(name: str) -> Optional[str]:
    """Absolute path of a file as declared: relative names live under config_home()."""
    path = os.path.expanduser(name)
    if not os.path.isabs(path):
        if ".." in path.split(os.sep):
            return None
        path = os.path.join(config_home(), path)
    return os.path.normpath(path)


def resolve_path(name: str) -> Optional[str]:
    """declared_path with symlinks resolved (parents only, if the file is missing)."""
    path = declared_path(name)
    return None if path is None else os.path.realpath(path)


def group_label(groups: Groups) -> str:
    """State key and display spelling of a group: `[A][B]`, the root group ''."""
    return "".join(f"[{g}]" for g in groups)


def parse_label(label: str) -> Groups:
    return tuple(label[1:-1].split("][")) if label else ()


def _short(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def label(path: str, groups: Groups, key: str) -> str:
    group = group_label(groups)
    return f"{_short(path)} {group} {key}" if group else f"{_short(path)} {key}"
