"""The `kconfig` backend: KDE rc files through kreadconfig6/kwriteconfig6.

Writes and deletes go through `kwriteconfig6` by absolute path: a relative
name would cascade /etc/xdg, where writing a value equal to the system default
is a no-op. Reads go through `kreadconfig6` on a copy of the file under a
neutral name, so neither /etc/xdg nor the system kdeglobals (merged into
$XDG_CONFIG_HOME/kdeglobals) is seen; an unset key reads as a sentinel
`--default`. Both run with LC_ALL=C so `key[xx]` translations are not preferred
over `key`. No --notify (KConfig ignores it for absolute paths): apps see
changes when they reload their config. Every write and delete is read back;
one that does not take (an immutable `[$i]` file, group, parent group or key)
is an error.
"""

import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from tools.user.defaults import fmt_value
from tools.user.ini.base import (
    MISSING,
    Groups,
    IniError,
    ReadBackError,
    config_home,
    label,
)
from tools.util import run_command

NAME = "kconfig"
ROOT_GROUP = "<default>"  # kreadconfig6/kwriteconfig6's name for the root group
MISSING_TOOLS = "kreadconfig6/kwriteconfig6 not found (install Plasma's kconfig)"
_UNSET = "\x01tools-kconfig-unset\x01"


def name_error(kind: str, name: str) -> Optional[str]:
    """Why `name` can't be a group or key name. KConfig would read it back as a
    comment (`#`), a flag (`$`, `[$i]`), a locale or nested group (`[`, `]`),
    an escape (`\\`) or split it at `=`."""
    if kind == "group" and name == ROOT_GROUP:
        return f"{ROOT_GROUP!r} is the root group; put its keys directly under the file"
    if name != name.strip() or name[0] in "#$" or any(c in name for c in "[]=\\\n\r\0"):
        return (
            f"{kind} name {name!r} must not start with '#' or '$', contain '[', ']', '=', "
            "'\\' or newlines, or have surrounding spaces"
        )
    return None


def value_error(text: str) -> Optional[str]:
    if "\0" in text or "\r" in text:
        # \r would not survive reading kreadconfig6's output back as text.
        return "value must not contain NUL or carriage returns"
    return None


def _global_file() -> str:
    return os.path.realpath(os.path.join(config_home(), "kdeglobals"))


def _c_locale_env() -> Dict[str, str]:
    """KConfig's locale is QLocale().name(); under C it skips `key[xx]` lines."""
    env = dict(os.environ, LC_ALL="C", LANG="C")
    env.pop("LANGUAGE", None)
    return env


@dataclass
class KConfigBackend:
    kread: str
    kwrite: str
    run: Callable = run_command
    exists: Callable[[str], bool] = os.path.lexists

    @classmethod
    def for_host(cls) -> Optional["KConfigBackend"]:
        kread, kwrite = shutil.which("kreadconfig6"), shutil.which("kwriteconfig6")
        return cls(kread, kwrite) if kread and kwrite else None

    def _args(self, file: str, groups: Groups, key: str) -> List[str]:
        args = [f"--file={file}"]
        args += [f"--group={g}" for g in (groups or (ROOT_GROUP,))]
        return args + [f"--key={key}"]

    def _check(self, cmd: List[str], what: str) -> str:
        rc, stdout, stderr = self.run(cmd, env=_c_locale_env())
        if rc != 0:
            msg = (stderr or stdout or "").strip()
            if not msg:
                # kwriteconfig6 exits 2 without a word for an immutable key or read-only file.
                msg = "refused: immutable ([$i]) or not writable" if rc == 2 else f"exit {rc}"
            raise IniError(f"{what}: {msg}")
        return stdout

    def _kread(self, file: str, groups: Groups, key: str, what: str):
        cmd = [self.kread, *self._args(file, groups, key), f"--default={_UNSET}"]
        out = self._check(cmd, what)
        out = out[:-1] if out.endswith("\n") else out
        return MISSING if out == _UNSET else out

    def inherited(self, path: str, groups: Groups, key: str):
        """The value a key of $XDG_CONFIG_HOME/kdeglobals has from the system
        kdeglobals, which KConfig merges into that file only; MISSING elsewhere.
        kwriteconfig6 does not write a missing key set to that same value."""
        if os.path.realpath(path) != _global_file():
            return MISSING
        return self._kread(path, groups, key, f"read {label(path, groups, key)}")

    def read(self, path: str, groups: Groups, key: str):
        what = f"read {label(path, groups, key)}"
        with tempfile.TemporaryDirectory(prefix="tools-kconfig-") as tmp:
            probe = os.path.join(tmp, "probe.rc")
            try:
                shutil.copyfile(path, probe)
            except FileNotFoundError:
                return MISSING
            except OSError as e:
                raise IniError(f"{what}: {e}") from e
            return self._kread(probe, groups, key, what)

    def _read_back(self, path: str, groups: Groups, key: str, want, what: str) -> None:
        try:
            got = self.read(path, groups, key)
        except IniError as e:
            raise ReadBackError(f"{what} ran, but reading it back failed: {e}") from e
        if got is not want and got != want:
            # The command succeeded, so it may have changed something: keep state.
            raise ReadBackError(
                f"{what}: reads back {fmt_value(got)} (immutable [$i] or not writable?)"
            )

    def write(self, path: str, groups: Groups, key: str, value: str) -> None:
        what = f"write {label(path, groups, key)}"
        self._check([self.kwrite, *self._args(path, groups, key), "--", value], what)
        self._read_back(path, groups, key, value, what)

    def delete(self, path: str, groups: Groups, key: str) -> None:
        what = f"delete {label(path, groups, key)}"
        self._check([self.kwrite, *self._args(path, groups, key), "--delete"], what)
        self._read_back(path, groups, key, MISSING, what)
