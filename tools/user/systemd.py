"""systemd units, timers and drop-ins on Linux.

Config shape::

    systemd:
      system:                         # /etc/systemd/system, `sudo tools deploy`
        caddy.service:                # a packaged unit, changed by a drop-in
          dropIn: {Service: {LogsDirectory: caddy}}    # caddy.service.d/tools.conf
          enable: true
          restartOn: [/etc/caddy/Caddyfile]
          reload: true
        backup.service:
          unit: {Service: {Type: oneshot, ExecStart: /usr/local/bin/backup}}
        backup.timer:
          unit: {Timer: {OnCalendar: daily}, Install: {WantedBy: timers.target}}
          enable: true
        sleep.target: {mask: true}
      user:                           # ~/.config/systemd/user, `tools deploy`
        reposync.timer: {...}

`unit`/`dropIn` are a mapping of section -> key -> value (a list repeats the key,
`""` resets it) or raw unit-file text.

Layers, as in launchd: `parse_systemd(raw)` validates into `Unit`s, `plan(...)` reads
files and `systemctl show` and decides, `apply(...)` runs the plan. `Env` injects
every path and the command runner.

Each run manages one scope: as the login user `systemctl --user` and the user's
units only; as root (`sudo tools deploy`) the system units only. State records, per
unit, the hash of each file tools wrote and whether tools enabled or masked it; a
file tools did not write is never replaced (an identical one is adopted). A file
dropped from the config goes only while it still matches: to the Trash as the user,
deleted as root, which has no Trash. One edited by hand is left, still tracked, and a
dropped unit with such a file is not stopped or disabled. Vendor units are never edited:
change them with `dropIn`.
"""

import hashlib
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from tools import fsutil, privilege
from tools.log import Color, debug, log
from tools.system_paths import system_bin_optional
from tools.util import format_diff_bytes, looks_like_secret, run_command

SCOPES = ("system", "user")
SYSTEM_UNIT = "systemd:"
USER_UNIT = "systemd-user:"
UNIT_PREFIX = {"system": SYSTEM_UNIT, "user": USER_UNIT}
DROP_IN = "tools.conf"
# Remote access, networking, consoles and the core daemons: tools never stops, disables
# or masks these unless it wrote their unit file.
PROTECTED = frozenset(
    (
        "sshd", "getty", "autovt", "systemd-resolved", "NetworkManager", "wpa_supplicant",
        "tailscaled", "dbus", "dbus-broker", "systemd-logind", "systemd-journald",
        "systemd-udevd", "network", "network-online", "multi-user", "graphical", "default",
        "basic", "sysinit", "local-fs", "remote-fs", "systemd-user-sessions", "sddm",
    )
)  # fmt: skip

# Socket record keys naming a service tools stopped and could not start again: the
# socket's service (its group is repeated) and the old one after `Service=` changed.
_MARKS = ("restartService", "restartOld")

_ENTRY_KEYS = {"unit", "dropIn", "enable", "mask", "restartOn", "reload"}
_SUFFIXES = ("service", "socket", "device", "mount", "automount", "swap", "target", "path")
_SUFFIXES += ("timer", "slice")
_NAME = re.compile(
    r"[A-Za-z0-9:_\\][A-Za-z0-9:_.\\-]*(@[A-Za-z0-9:_.\\-]*)?\.(" + "|".join(_SUFFIXES) + r")"
)
_SECTION = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
# Restarting these does nothing useful or tears down what depends on them.
_RESTARTABLE = ("service", "socket", "timer")
# Unit file states `enable` changes; others (static, indirect, generated, ...) it can't.
_ENABLED = ("enabled", "enabled-runtime")
_ENABLEABLE = ("", "disabled", "linked", "linked-runtime", "masked", "masked-runtime")
_ACTIVE = ("active", "activating", "reloading")


def _linux() -> bool:
    return sys.platform.startswith("linux")


@dataclass
class Env:
    """`euid == 0` (under sudo): system units only. As your user: user units only."""

    system_dir: str = "/etc/systemd/system"
    user_dir: Optional[str] = None  # default $XDG_CONFIG_HOME or ~/.config, + systemd/user
    # The other unit dirs systemd searches (systemd.unit(5)), before and after tools' dir.
    upper_dirs: Optional[Tuple[str, ...]] = None
    vendor_dirs: Optional[Tuple[str, ...]] = None
    booted_marker: str = "/run/systemd/system"
    runtime_root: str = "/run/user"
    systemctl: Optional[str] = field(default_factory=lambda: system_bin_optional("systemctl"))
    analyze: Optional[str] = field(default_factory=lambda: system_bin_optional("systemd-analyze"))
    run: Callable[..., Tuple[int, str, str]] = run_command
    euid: int = field(default_factory=os.geteuid)
    uid: int = field(default_factory=os.getuid)
    home: Optional[str] = None
    environ: Dict[str, str] = field(default_factory=lambda: dict(os.environ))
    is_linux: bool = field(default_factory=_linux)
    exists: Callable[[str], bool] = os.path.exists
    trash: Callable[[str], bool] = fsutil.trash

    def __post_init__(self):
        if self.home is None:
            self.home = self.environ.get("HOME") or os.path.expanduser("~")
        if self.user_dir is None:
            config = self.environ.get("XDG_CONFIG_HOME") or ""
            if not os.path.isabs(config):
                config = os.path.join(self.home, ".config")
            self.user_dir = os.path.join(config, "systemd", "user")
        upper, vendor = self._search_path()
        if self.upper_dirs is None:
            self.upper_dirs = upper
        if self.vendor_dirs is None:
            self.vendor_dirs = vendor

    def _search_path(self) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        """systemd's unit search path (path-lookup.c) split around tools' dir."""
        if self.euid == 0:
            upper = ("/etc/systemd/system.control", "/run/systemd/system.control",
                     "/run/systemd/transient", "/run/systemd/generator.early")  # fmt: skip
            lower = (
                "/etc/systemd/system.attached",
                "/run/systemd/system",
                "/run/systemd/system.attached",
                "/run/systemd/generator",
                "/usr/local/lib/systemd/system",
                "/usr/lib/systemd/system",
                "/lib/systemd/system",
                "/run/systemd/generator.late",
            )
            return upper, lower
        e = self.environ
        data_home = e.get("XDG_DATA_HOME") or os.path.join(self.home, ".local", "share")
        config_dirs = (e.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":")
        data_dirs = (e.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
        runtime = e.get("XDG_RUNTIME_DIR") or os.path.join(self.runtime_root, str(self.uid))
        run = os.path.join(runtime, "systemd")
        upper = [self.user_dir + ".control"]
        upper += [os.path.join(run, d) for d in ("user.control", "transient", "generator.early")]
        dirs = [self.user_dir + ".attached"]
        dirs += [os.path.join(d, "systemd", "user") for d in config_dirs]
        dirs += ["/etc/systemd/user", os.path.join(run, "user"), os.path.join(run, "user.attached")]
        dirs += ["/run/systemd/user"]
        dirs += [os.path.join(run, "generator")]
        dirs += [os.path.join(d, "systemd", "user") for d in [data_home] + data_dirs]
        dirs += ["/usr/local/lib/systemd/user", "/usr/local/share/systemd/user"]
        dirs += ["/usr/lib/systemd/user", "/usr/share/systemd/user"]
        dirs += [os.path.join(run, "generator.late")]
        return (
            tuple(d for d in upper if os.path.isabs(d)),
            tuple(dict.fromkeys(d for d in dirs if os.path.isabs(d))),
        )

    @property
    def root(self) -> bool:
        return self.euid == 0

    @property
    def scope(self) -> str:
        return "system" if self.root else "user"

    @property
    def unit_dir(self) -> str:
        return self.system_dir if self.root else self.user_dir


def unavailable(env: Env) -> Optional[str]:
    """Why systemd can't be managed on this host at all, or None."""
    if not env.is_linux:
        return "not Linux"
    if not env.exists(env.booted_marker):
        return f"not booted with systemd ({env.booted_marker} missing)"
    if not env.systemctl:
        return "systemctl not found"
    return None


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


@dataclass
class Unit:
    name: str
    scope: str
    unit: Optional[bytes] = None
    drop_in: Optional[bytes] = None
    enable: bool = False
    mask: bool = False
    restart_on: List[str] = field(default_factory=list)
    reload: bool = False


def _value(value, where: str, key: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and (key == "UMask" or key.endswith("Mode")):
        # YAML reads 0077 as the integer 63.
        raise ValueError(f'{where}: quote {key} (e.g. "0077"); YAML reads it as a number')
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if "\n" in value or "\r" in value:
            raise ValueError(f"{where}: values must be one line")
        return value
    raise ValueError(f"{where}: value must be a string, number or bool")


def render(content, where: str) -> bytes:
    """Unit-file text from a section -> key -> value mapping, or raw text as is."""
    if isinstance(content, str):
        return (content if content.endswith("\n") else content + "\n").encode()
    if not isinstance(content, dict) or not content:
        raise ValueError(f"{where}: must be a non-empty mapping of sections, or unit-file text")
    lines: List[str] = []
    for section, keys in content.items():
        if not isinstance(section, str) or not _SECTION.fullmatch(section):
            raise ValueError(f"{where}: bad section name {section!r}")
        if not isinstance(keys, dict):
            raise ValueError(f"{where}.{section}: must be a mapping of keys")
        if lines:
            lines.append("")
        lines.append(f"[{section}]")
        for key, value in keys.items():
            at = f"{where}.{section}.{key}"
            if not isinstance(key, str) or not _KEY.fullmatch(key):
                raise ValueError(f"{where}.{section}: bad key {key!r}")
            for v in value if isinstance(value, list) else [value]:
                lines.append(f"{key}={_value(v, at, key)}")
    return ("\n".join(lines) + "\n").encode()


def valid_name(name) -> bool:
    return isinstance(name, str) and len(name) <= 255 and bool(_NAME.fullmatch(name))


def _bool(entry: Dict, key: str, where: str) -> bool:
    value = entry.get(key, False)
    if not isinstance(value, bool):
        raise ValueError(f"{where}.{key}: must be true or false")
    return value


def _parse_unit(name, entry, scope: str, home: str) -> Unit:
    where = f"systemd.{scope}.{name}"
    if not valid_name(name):
        raise ValueError(f"{where}: not a valid unit name (e.g. foo.service, foo@.timer)")
    if entry is None:
        entry = {}
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: must be a mapping")
    unknown = sorted(set(entry) - _ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown keys {', '.join(map(str, unknown))}")
    u = Unit(name=name, scope=scope)
    if "unit" in entry:
        u.unit = render(entry["unit"], f"{where}.unit")
    if "dropIn" in entry:
        u.drop_in = render(entry["dropIn"], f"{where}.dropIn")
    u.enable = _bool(entry, "enable", where)
    u.mask = _bool(entry, "mask", where)
    u.reload = _bool(entry, "reload", where)
    restart_on = entry.get("restartOn") or []
    if not isinstance(restart_on, list) or not all(isinstance(p, str) for p in restart_on):
        raise ValueError(f"{where}.restartOn: must be a list of paths")
    for p in restart_on:
        if scope == "system" and p.startswith("~"):
            raise ValueError(f"{where}.restartOn: {p}: system units take absolute paths")
        path = os.path.normpath(os.path.join(home, p[2:]) if p.startswith("~/") else p)
        if not os.path.isabs(path):
            raise ValueError(f"{where}.restartOn: {p} is not an absolute path")
        u.restart_on.append(path)
    if _template(name) and (u.enable or u.mask or u.restart_on or u.reload):
        raise ValueError(f"{where}: a template only takes unit and dropIn; list its instances")
    if u.mask and protected(name):
        raise ValueError(f"{where}: refusing to mask {name}: remote access or boot needs it")
    if u.mask and (u.unit or u.drop_in or u.enable or u.restart_on or u.reload):
        raise ValueError(f"{where}: mask can't be combined with other keys")
    if not (u.unit or u.drop_in or "enable" in entry or u.mask):
        raise ValueError(f"{where}: set at least one of unit, dropIn, enable, mask")
    if (u.restart_on or u.reload) and not _restartable(name):
        raise ValueError(f"{where}: restartOn/reload only for .service, .socket, .timer")
    return u


def parse_systemd(raw, home: str) -> Tuple[List[Unit], List[str]]:
    """(units of both scopes, errors). An error holds the whole section."""
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], ["systemd: must be a mapping with `system` and/or `user`"]
    errors = [f"systemd: unknown key {k}" for k in sorted(set(raw) - set(SCOPES), key=str)]
    units: List[Unit] = []
    for scope in SCOPES:
        group = raw.get(scope)
        if group is None:
            if scope in raw:
                errors.append(f"systemd.{scope}: must be a mapping (use {{}} for none)")
            continue
        if not isinstance(group, dict):
            errors.append(f"systemd.{scope}: must be a mapping of unit names")
            continue
        for name, entry in group.items():
            try:
                units.append(_parse_unit(name, entry, scope, home))
            except ValueError as e:
                errors.append(str(e))
    return units, errors


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def state_error(state: Dict, env: Optional[Env] = None) -> Optional[str]:
    """`env`: also refuse records made for another unit dir (XDG_CONFIG_HOME changed)."""
    section = state.get("systemd")
    if section is None:
        return None
    if not isinstance(section, dict) or not isinstance(section.get("units", {}), dict):
        return "state `systemd` is malformed; fix or delete it in the state file"
    where = section.get("dir")
    if where is not None and not isinstance(where, str):
        return "state `systemd` is malformed; fix or delete it in the state file"
    if env and where and where != env.unit_dir and section.get("units"):
        return (
            f"state `systemd` tracks units in {where}, not {env.unit_dir}; "
            "set XDG_CONFIG_HOME back, or move the units and fix `dir` in the state file"
        )
    return None


def _tracked(state: Dict) -> Dict[str, Dict]:
    units = (state.get("systemd") or {}).get("units") or {}
    return {n: e for n, e in units.items() if valid_name(n) and isinstance(e, dict)}


def _save(state: Dict, records: Dict[str, Dict], env: Env) -> None:
    if records:
        state["systemd"] = {"dir": env.unit_dir, "units": records}
    else:
        state.pop("systemd", None)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_hash(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return _sha(f.read())
    except FileNotFoundError:
        return None
    except OSError as e:
        log(f"systemd: restartOn {path} unreadable ({e}); changes not tracked", Color.YELLOW)
        return None


# --------------------------------------------------------------------------
# systemctl
# --------------------------------------------------------------------------


def _cmd_env(env: Env) -> Optional[Dict[str, str]]:
    if env.root:
        return None
    out = dict(env.environ)
    out.setdefault("XDG_RUNTIME_DIR", os.path.join(env.runtime_root, str(env.uid)))
    return out


def user_manager_error(env: Env) -> Optional[str]:
    """As the user: why `systemctl --user` can't reach the user manager, or None."""
    if env.root:
        return None
    runtime = _cmd_env(env)["XDG_RUNTIME_DIR"]
    if not env.exists(runtime):
        return f"{runtime} missing: no user manager (log in, or `loginctl enable-linger`)"
    return None


def systemctl(env: Env, *args: str) -> Tuple[int, str, str]:
    cmd = [env.systemctl] + ([] if env.root else ["--user"]) + list(args)
    debug(f"systemd: {' '.join(cmd)}")
    return env.run(cmd, env=_cmd_env(env))


@dataclass
class Live:
    load: str = ""
    active: str = ""
    file_state: str = ""
    need_reload: bool = False
    triggers: List[str] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return self.file_state not in _ENABLEABLE

    @property
    def masked(self) -> bool:
        return self.file_state.startswith("masked") or self.load == "masked"

    @property
    def running(self) -> bool:
        return self.active in _ACTIVE


def live(name: str, env: Env) -> Tuple[Optional[Live], str]:
    props = "LoadState,ActiveState,UnitFileState,NeedDaemonReload,Triggers"
    rc, out, err = systemctl(env, "show", f"--property={props}", name)
    if rc != 0:
        return None, (err or out).strip() or f"exit {rc}"
    got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    now = Live(got.get("LoadState", ""), got.get("ActiveState", ""), got.get("UnitFileState", ""))
    now.need_reload = got.get("NeedDaemonReload") == "yes"
    now.triggers = got.get("Triggers", "").split()
    return now, ""


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------


def verify(
    u: "Unit", env: Env, staged: List["Unit"] = (), hide=(), fall_back=(), going=()
) -> Optional[str]:
    """`systemd-analyze verify` on the unit as it would be after the write: its new
    unit file and drop-in, and those of `staged` (companions such as a socket's
    service), in a temp dir searched first. `hide`: units whose installed drop-in is
    being removed; it is masked in the temp dir. `fall_back`: units whose file (or
    mask) in tools' dir goes; the vendor file below stands in for it (not a template
    in `going`, removed by this plan). Why it fails, or None."""
    if not env.analyze:
        return "systemd-analyze not found; can't validate the unit"
    if _template(u.name):
        debug(f"systemd: {u.name}: templates are not verified")
        return None
    tmp = tempfile.mkdtemp(prefix="tools-systemd-verify-")
    try:
        target = os.path.join(tmp, u.name)
        for s in [u] + [s for s in staged if s.name != u.name]:
            base = os.path.join(tmp, s.name)
            if s.unit is not None:
                with open(base, "wb") as f:
                    f.write(s.unit)
            elif s.name in fall_back:
                # Under its own name: a file left at that name in tools' dir would win.
                t = _template_of(s.name)
                new = next((x.unit for x in staged if x.name == t and x.unit is not None), None)
                below = None if new is not None else _below(s.name, env, going)
                if new is not None:
                    with open(base, "wb") as f:
                        f.write(new)
                elif below:
                    shutil.copyfile(below, base)
            if s.drop_in is not None:
                os.mkdir(base + ".d")
                with open(os.path.join(base + ".d", DROP_IN), "wb") as f:
                    f.write(s.drop_in)
            elif s.name in hide:
                os.mkdir(base + ".d")
                os.symlink(os.devnull, os.path.join(base + ".d", DROP_IN))
        run_env = dict(_cmd_env(env) or env.environ)
        # A trailing colon keeps the default search path after the temp dir.
        run_env["SYSTEMD_UNIT_PATH"] = tmp + os.pathsep
        scope = [] if env.root else ["--user"]
        arg = target if u.unit is not None else u.name
        rc, out, err = env.run([env.analyze] + scope + ["verify", "--man=no", arg], env=run_env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if rc != 0:
        return (err or out).strip().replace(tmp + os.sep, "") or f"exit {rc}"
    return None


@dataclass
class FileChange:
    unit: str
    kind: str  # "unit" or "dropIn"
    path: str
    data: Optional[bytes]  # None: remove it
    old: Optional[bytes] = None
    action: str = ""  # create, update, adopt, remove, forget


@dataclass
class Plan:
    errors: List[str] = field(default_factory=list)
    blocked: List[Tuple[str, str]] = field(default_factory=list)
    files: List[FileChange] = field(default_factory=list)
    stop: List[str] = field(default_factory=list)  # removed: stop (and disable) first
    disowned: List[str] = field(default_factory=list)  # removed, enabled unit already gone
    disable: List[str] = field(default_factory=list)  # tools enabled it; no longer wanted
    unmask: List[str] = field(default_factory=list)
    mask: List[str] = field(default_factory=list)
    enable: List[str] = field(default_factory=list)  # enable --now
    reenable: List[str] = field(default_factory=list)  # [Install] may have changed
    restart: List[Tuple[str, str, List[str]]] = field(default_factory=list)  # name, verb, why
    sockets: List[Tuple[str, List[str], List[str]]] = field(default_factory=list)  # svc, socks, why
    group_enable: set = field(default_factory=set)  # stopped sockets enabled inside a group
    link_only: set = field(default_factory=set)  # enabled without --now: start waits for reboot
    unpaired: Dict[str, str] = field(default_factory=dict)  # socket -> old service to stop
    restart_old: set = field(default_factory=set)  # old services that are enabled: start again
    marked: List[Tuple[str, str, str]] = field(default_factory=list)  # socket, mark, started
    unmark: List[Tuple[str, str, str]] = field(default_factory=list)  # socket, mark, settled
    reset: List[str] = field(default_factory=list)  # unit file removed: reset-failed
    records: Dict[str, Dict] = field(default_factory=dict)  # state after a clean apply
    forget: List[Tuple[str, str]] = field(default_factory=list)  # name, why
    kept: List[Tuple[str, str]] = field(default_factory=list)  # edited, still tracked: name, why
    later: List[Tuple[str, str]] = field(default_factory=list)  # restart skipped: name, why
    units_done: set = field(default_factory=set)
    need_reload: bool = False  # a unit's files changed since the manager last loaded them

    def work(self) -> bool:
        return any(
            (
                self.stop,
                self.disable,
                self.unmask,
                self.mask,
                self.enable,
                self.restart,
                self.sockets,
            )
        ) or any(f.action in ("create", "update", "remove") for f in self.files)


def _install(data: Optional[bytes]) -> List[str]:
    """The [Install] section's lines: what `enable` links from."""
    lines, inside = [], False
    for line in (data or b"").decode(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line == "[Install]"
        elif inside and line and not line.startswith(("#", ";")):
            lines.append(line)
    return lines


def underneath(name: str, env: Env) -> bool:
    """A unit file of this name (or its template) exists below tools' dir: removing
    tools' file falls back to it instead of removing the unit."""
    names = {name, _template_of(name)} - {None}
    others = env.upper_dirs + env.vendor_dirs
    return any(os.path.isfile(os.path.join(d, n)) for d in others for n in names)


def _below(name: str, env: Env, going=()) -> Optional[str]:
    """The vendor file (of the unit, else its template) systemd falls back to. `going`:
    units whose file in tools' dir this plan removes."""
    t = _template_of(name)
    mine = () if t in going else (env.unit_dir,)
    others = env.upper_dirs + env.vendor_dirs
    for n, dirs in ((name, others), (t, env.upper_dirs + mine + env.vendor_dirs)):
        for d in dirs if n else ():
            if os.path.isfile(os.path.join(d, n)):
                return os.path.join(d, n)
    return None


def _left(name: str, p: "Plan", env: Env) -> bool:
    """A unit file still provides `name` once its own file in tools' dir goes: one
    below, or its template in tools' dir that this plan keeps or writes."""
    if underneath(name, env):
        return True
    t = _template_of(name)
    if not t:
        return False
    changes = [c.action for c in p.files if c.unit == t and c.kind == "unit"]
    if "remove" in changes:
        return False
    return os.path.isfile(os.path.join(env.unit_dir, t)) or bool(
        {"create", "update"} & set(changes)
    )


def _fileless(name: str, env: Env) -> bool:
    names = {name, _template_of(name)} - {None}
    mine = any(os.path.lexists(os.path.join(env.unit_dir, n)) for n in names)
    return not mine and not underneath(name, env)


def _template(name: str) -> bool:
    return name.rsplit(".", 1)[0].endswith("@")


def _template_of(name: str) -> Optional[str]:
    """An instance's template (`foo@bar.service` -> `foo@.service`), or None."""
    if "@" not in name or _template(name):
        return None
    return f"{name.split('@', 1)[0]}@.{name.rsplit('.', 1)[1]}"


def protected(name: str) -> bool:
    return name.rsplit(".", 1)[0].split("@", 1)[0] in PROTECTED


def _restartable(name: str) -> bool:
    return name.rsplit(".", 1)[1] in _RESTARTABLE


def paths(name: str, env: Env) -> Dict[str, str]:
    base = os.path.join(env.unit_dir, name)
    return {"unit": base, "dropIn": os.path.join(base + ".d", DROP_IN)}


def _read(path: str) -> Tuple[bool, Optional[bytes], Optional[str]]:
    """(exists, content, problem). Only a regular file has content."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, None, None
    except OSError as e:
        return True, None, f"{path}: {e.strerror}"
    if not os.path.isfile(path) or os.path.islink(path):
        return True, None, f"{path} is not a regular file"
    try:
        with open(path, "rb") as f:
            return True, f.read(), None
    except OSError as e:
        return True, None, f"{path}: {e.strerror} ({st.st_mode:o})"


def _mask_link(path: str) -> bool:
    try:
        return os.path.islink(path) and os.readlink(path) == os.devnull
    except OSError:
        return False


def _plan_file(
    p: Plan, name: str, kind: str, path: str, want, rec: Dict, unmasking: bool = False
) -> Optional[str]:
    """Add the change for one file; return why the unit is blocked, if it is. With
    `unmasking`, tools' mask link at the unit path is gone before files are written."""
    tracked = rec.get(kind)
    exists, old, problem = _read(path)
    if unmasking and kind == "unit" and _mask_link(path):
        exists, old, problem = False, None, None
    if kind == "dropIn" and os.path.islink(os.path.dirname(path)):
        problem = f"{os.path.dirname(path)} is a symlink"
    if want is None:
        if tracked is None:
            return None
        if kind in (rec.get("adopted") or []):
            p.files.append(FileChange(name, kind, path, None, old, "forget"))
            p.forget.append((f"{name} {kind}", f"{path} was there before tools; left"))
            return None
        if not exists:
            p.files.append(FileChange(name, kind, path, None, action="forget"))
        elif problem or _sha(old) != tracked:
            p.kept.append((f"{name} {kind}", f"{path} changed since tools wrote it"))
        else:
            p.files.append(FileChange(name, kind, path, None, old, "remove"))
        return None
    if problem:
        return problem
    if not exists:
        action = "create"
    elif old == want:
        action = "ok" if tracked == _sha(want) else "update" if tracked else "adopt"
    elif tracked is not None:
        action = "update"
    else:
        return f"{path} exists and is not managed by tools"
    p.files.append(FileChange(name, kind, path, want, old, action))
    return None


def plan(units: List[Unit], errors: List[str], state: Dict, env: Env,
         owed: Optional[Dict[str, List[str]]] = None) -> Plan:  # fmt: skip
    """`owed`: unit -> restartUnits sources that changed since it last started."""
    owed = owed or {}
    p = Plan(errors=list(errors))
    tracked = _tracked(state)
    # Templates first: their instances restart when they change.
    mine = sorted((u for u in units if u.scope == env.scope), key=lambda u: not _template(u.name))
    if p.errors:
        return p
    seen = set()
    # Dropped templates too, so their instances see the removal.
    configured = {u.name for u in mine}
    for name in sorted(n for n in tracked if _template(n) and n not in configured):
        seen.add(name)
        _plan_removal(p, name, tracked[name], env)
    for u in mine:
        seen.add(u.name)
        rec = dict(tracked.get(u.name) or {})
        where = paths(u.name, env)
        before = len(p.files)
        unmasking = bool(rec.get("masked")) and not u.mask
        blocked = _plan_file(
            p, u.name, "unit", where["unit"], u.unit, rec, unmasking
        ) or _plan_file(p, u.name, "dropIn", where["dropIn"], u.drop_in, rec)
        if blocked:
            del p.files[before:]
            p.blocked.append((u.name, blocked))
            continue
        changes = p.files[before:]
        now, why = (Live(), "") if _template(u.name) else live(u.name, env)
        if now is None:
            del p.files[before:]
            p.errors.append(f"systemd: {u.name}: systemctl show failed: {why}")
            continue
        if any(c.action in ("create", "update") for c in changes):
            dropping = any(c.kind == "dropIn" and c.action == "remove" for c in changes)
            removing = any(c.kind == "unit" and c.action == "remove" for c in changes)
            fall_back = {u.name} if removing or (unmasking and _mask_link(where["unit"])) else ()
            going = {c.unit for c in p.files if c.kind == "unit" and c.action == "remove"}
            bad = verify(u, env, mine, {u.name} if dropping else (), fall_back, going)
            if bad:
                del p.files[before:]
                p.errors.append(f"systemd: {u.name}: not applied, verify failed: {bad}")
                continue
        keep = ("unit", "dropIn", "enabled", "masked", "adopted", *_MARKS)
        new = {k: rec.get(k) for k in keep}
        for c in changes:
            new[c.kind] = _sha(c.data) if c.data is not None else None
            adopted = set(new.get("adopted") or [])
            if c.action == "adopt":
                adopted.add(c.kind)
            elif c.data is None or c.action == "create":
                adopted.discard(c.kind)
            new["adopted"] = sorted(adopted) or None
        if u.drop_in is not None:
            new["dropInDir"] = bool(rec.get("dropInDir")) or not os.path.isdir(
                os.path.dirname(where["dropIn"])
            )
        elif new["dropIn"]:
            new["dropInDir"] = rec.get("dropInDir")
        if u.mask:
            if not now.masked:
                p.mask.append(u.name)
                new["masked"] = True
        elif rec.get("masked"):
            p.unmask.append(u.name)
            new["masked"] = False
        starting = False
        p.need_reload |= now.need_reload or (_template(u.name) and bool(rec.get("pending")))
        t = _template_of(u.name)
        dropping_unit = any(c.kind == "unit" and c.action == "remove" for c in changes)
        own = u.unit is not None or (os.path.lexists(where["unit"]) and not dropping_unit)
        # An instance with a unit file of its own takes only the template's drop-ins.
        others = env.upper_dirs + env.vendor_dirs
        own_file = own or any(os.path.isfile(os.path.join(d, u.name)) for d in others)

        def mine_(c: FileChange) -> bool:
            return c.unit == u.name or (c.unit == t and not (c.kind == "unit" and own_file))

        writing = any(
            mine_(c) and c.action in ("create", "update") and _install(c.data) for c in p.files
        )
        # A unit file written now may gain an [Install] section its old state can't show.
        off = not now.enabled or (writing and now.file_state not in _ENABLED)
        # Its last `enable --now` failed, maybe after linking it: start it again.
        off = off or bool(rec.get("unstarted") and not now.running and not now.masked)
        if u.enable and off:
            p.enable.append(u.name)
            new["enabled"] = bool(rec.get("enabled")) or now.file_state not in _ENABLED
            starting = not now.running
        elif not u.enable and rec.get("enabled") and protected(u.name):
            p.forget.append((u.name, "protected unit left enabled; disable it by hand"))
            new["enabled"] = False
        elif not u.enable and rec.get("enabled"):
            p.disable.append(u.name)
            new["enabled"] = False
        orphaned = dropping_unit and not _left(u.name, p, env)
        template_going = any(
            c.unit == t and c.kind == "unit" and c.action == "remove" for c in p.files
        )
        # An instance left with no unit file at all.
        fileless = not own and template_going and not underneath(u.name, env)
        if orphaned or fileless:
            if now.running and u.name not in p.disable and not protected(u.name):
                # No unit file is left: stop it first, as a removal would.
                p.stop.append(u.name)
                p.reset.append(u.name)
                starting = True
            if u.name in p.enable:
                p.enable.remove(u.name)
                new["enabled"] = rec.get("enabled")
        hashes = {f: _file_hash(f) for f in u.restart_on}
        old_hashes = rec.get("restartOn") or {}
        new["restartOn"] = hashes
        ours = [c for c in p.files if mine_(c) and c.action in ("create", "update", "remove")]
        updated = [c.path for c in ours if c.unit == u.name or not fileless]
        why = updated + [
            f for f, h in hashes.items() if h and f in old_hashes and old_hashes[f] != h
        ]
        why += owed.get(u.name, [])
        # A unit left without a unit file only takes stop jobs.
        held = starting or orphaned or fileless or u.name in p.disable or u.mask
        held = held or not _restartable(u.name)
        relink = rec.get("reenable") or any(_install(c.old) != _install(c.data) for c in ours)
        if relink and u.enable and rec.get("enabled") and not (orphaned or fileless):
            p.reenable.append(u.name)
        if why and not held and now.running:
            verb = "try-reload-or-restart" if u.reload and not updated else "try-restart"
            p.restart.append((u.name, verb, why))
        elif (
            rec.get("pending")
            and not held
            and (now.running or now.active == "failed")
            and not _fileless(u.name, env)
        ):
            # A step tools ran last time failed: bring a failed unit back up too.
            verb = "try-restart" if now.running else "restart"
            p.restart.append((u.name, verb, why or ["last deploy failed"]))
        elif u.name in owed:
            # Not running, starting fresh, or not a unit a restart applies to.
            p.units_done.add(u.name)
        p.records[u.name] = {k: v for k, v in new.items() if v not in (False, None, {})}
    for name in sorted(set(tracked) - seen):
        _plan_removal(p, name, tracked[name], env)
    _pair_sockets(p, mine, tracked, env)
    return p


def _load(path: Optional[str]) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except (OSError, TypeError):
        return None


def _socket_keys(texts) -> Tuple[Optional[str], Optional[bool]]:
    """`[Socket]` Service= and Accept= as the files set them (None: not set)."""
    service, accept, section = None, None, ""
    for data in texts:
        for line in (data or b"").decode(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("["):
                section = line
            elif section == "[Socket]" and "=" in line:
                key, value = (x.strip() for x in line.split("=", 1))
                if key == "Service":
                    service = value
                elif key == "Accept":
                    accept = value.lower() in ("yes", "y", "true", "t", "on", "1")
    return service, accept


def _effective(name: str, env: Env, over: Dict[str, Optional[bytes]]) -> List[Optional[bytes]]:
    """The unit file and drop-ins systemd loads for `name` (systemd.unit(5): the instance's
    own file anywhere before its template's; a drop-in name's first dir wins), with `over`:
    path -> the content a plan writes there (None: it removes the file)."""

    def present(path: str) -> bool:
        return over[path] is not None if path in over else os.path.isfile(path)

    def load(path: str) -> Optional[bytes]:
        return over[path] if path in over else _load(path)

    def claims(path: str) -> bool:
        # A drop-in symlinked to /dev/null is read as empty, hiding lower ones of its name.
        if path in over:
            return over[path] is not None
        return os.path.exists(path) and not os.path.isdir(path)

    names = [n for n in (name, _template_of(name)) if n]
    dirs = env.upper_dirs + (env.unit_dir,) + env.vendor_dirs
    units = [os.path.join(d, n) for n in names for d in dirs]
    unit = next((load(f) for f in units if present(f)), None)
    confs: Dict[str, Optional[bytes]] = {}
    # By search path, then name; the type-level `socket.d` last (dropin.c).
    drop_ins = _dropin_names(name)
    kind = [name.rsplit(".", 1)[1]]
    for dd in [
        os.path.join(d, n + ".d") for group in (drop_ins, kind) for d in dirs for n in group
    ]:
        listed = set(os.listdir(dd)) if os.path.isdir(dd) else set()
        listed |= {os.path.basename(f) for f in over if os.path.dirname(f) == dd}
        for f in sorted(listed):
            path = os.path.join(dd, f)
            if f.endswith(".conf") and f not in confs and claims(path):
                confs[f] = load(path) or b""
    return [unit] + [confs[f] for f in sorted(confs)]


def _dropin_names(name: str) -> List[str]:
    """The names whose `.d` dirs hold drop-ins for `name`: itself, its template, and
    their dash prefixes (`foo-bar.socket` -> `foo-.socket`), as dropin.c expands them."""
    names = [name]
    t = _template_of(name)
    if t:
        names += _dropin_names(t)
    stem, kind = name.rsplit(".", 1)
    prefix, at, instance = stem.partition("@")
    if prefix.endswith("-"):
        prefix = prefix[:-1]
    dash = prefix.rfind("-")
    if dash <= 0:
        return names
    return names + _dropin_names(f"{prefix[: dash + 1]}{'@' + instance if t else ''}.{kind}")


def _expand(value: str, name: str) -> str:
    """Service='s unit-name specifiers (unit_name_printf); host and user ones stay as is."""
    stem = name.rsplit(".", 1)[0]
    prefix, _, instance = stem.partition("@")
    table = {"n": name, "N": stem, "p": prefix, "i": instance, "%": "%"}
    table["j"] = prefix.rsplit("-", 1)[-1]
    return re.sub(r"%(.)", lambda m: table.get(m.group(1), m.group(0)), value)


def _socket_service(name: str, p: "Plan", env: Env) -> Tuple[Optional[str], Optional[str]]:
    """(the service the socket starts, the one systemd has loaded if this plan changes
    it); None for Accept=yes. systemd's `Triggers`, unless this plan changes Service= or
    Accept= in the files systemd loads: then from the files as they will be."""
    over = {c.path: c.data for c in p.files if c.action in ("create", "update", "remove")}
    after = _socket_keys(_effective(name, env, over))
    before = _socket_keys(_effective(name, env, {}))
    now, _why = live(name, env)
    loaded = bool(now) and now.load not in ("", "not-found")
    # With Accept=yes, Triggers lists the per-connection instances.
    current = None
    if loaded and not before[1]:
        current = next((t for t in now.triggers if t.endswith(".service")), None)
    if loaded and not now.need_reload and before == after:
        return current, None
    service, accept = after
    new = (
        None
        if accept
        else _expand(service, name)
        if service
        else name[: -len(".socket")] + ".service"
    )
    return new, current if current != new else None


def _pair_sockets(p: Plan, mine: List[Unit], tracked: Dict[str, Dict], env: Env) -> None:
    """A service restarted alone keeps its socket's old listener: stop the service,
    restart its running sockets, start the service. A socket's `restartService` and
    `restartOld`: tools stopped that service and could not start it again."""
    planned = {n: (v, w) for n, v, w in p.restart}
    busy = set(p.stop) | set(p.disable) | set(p.mask) | set(p.unmask)
    busy |= {n for n, _why in p.blocked}
    enabled = {u.name for u in mine if u.enable}
    marks: Dict[str, List[str]] = {}
    olds: Dict[str, List[str]] = {}
    for n, rec in tracked.items():
        for key, owed in (("restartService", marks), ("restartOld", olds)):
            for m in _owed(rec, key):
                m_now, _why = live(m, env)
                stopping = m in p.stop or m in p.disable or m in p.mask
                settled = not m_now or m_now.load in ("", "not-found") or m_now.running
                # An old service is started again only while it is enabled.
                off = key == "restartOld" and m not in enabled
                if settled or stopping or (off and m_now.file_state not in _ENABLED):
                    p.unmark.append((n, key, m))
                else:
                    owed.setdefault(n, []).append(m)
    groups: Dict[str, List[str]] = {}
    for name in dict.fromkeys([u.name for u in mine] + list(planned)):
        if not name.endswith(".socket") or _template(name) or name in busy:
            continue
        svc, old = _socket_service(name, p, env)
        old_now = live(old, env)[0] if old and old not in busy else None
        old = old if old_now and old_now.running else None
        # Running services tools may not stop for this socket.
        held = [
            s
            for s in (svc, old)
            if s and (protected(name) or protected(s)) and (live(s, env)[0] or Live()).running
        ]
        if held:
            starting = name in planned or (
                name in p.enable and not (live(name, env)[0] or Live()).running
            )
            if starting:
                # systemd refuses to start a socket while its service runs.
                p.restart = [r for r in p.restart if r[0] != name]
                if name in p.enable:
                    p.link_only.add(name)
                p.later.append((name, f"{', '.join(held)} is never stopped"))
                p.units_done.add(name)
            continue
        if svc and svc not in busy and not protected(name) and not protected(svc):
            groups.setdefault(svc, []).append(name)
        if old:
            p.unpaired[name] = old
            if old_now.file_state in _ENABLED:
                enabled.add(old)
    for svc, names in groups.items():
        serv = planned.get(svc)
        changed = [n for n in names if n in planned]
        owed = [n for n in names if svc in marks.get(n, ())]
        lives = {n: Live(active="active") if n in planned else live(n, env)[0] for n in names}
        enabling = [n for n in names if n in p.enable and not (lives[n] and lives[n].running)]
        svc_now, _why = live(svc, env)
        if not (svc_now and svc_now.running or owed):
            continue
        if not (changed or enabling or owed) and not (serv and serv[0] != "try-reload-or-restart"):
            continue
        up = [n for n in names if lives[n] and lives[n].running]
        running = [n for n in names if n in enabling or n in owed or n in up]
        if not running:
            continue
        why = [w for n in running + [svc] for w in planned.get(n, ((), []))[1]]
        why += [f"{n} enabled" for n in enabling]
        why += [f"{svc} stopped by the last deploy" for _n in owed[:1]]
        p.restart = [r for r in p.restart if r[0] not in running + [svc]]
        p.group_enable |= set(enabling)
        p.sockets.append((svc, running, list(dict.fromkeys(why))))
        for n in owed:
            marks[n].remove(svc)
    restarting = {r[0] for r in p.restart} | {n for _s, socks, _w in p.sockets for n in socks}
    restarting |= set(p.enable) - p.link_only
    p.unpaired = {n: m for n, m in p.unpaired.items() if n in restarting}
    p.restart_old = {m for m in p.unpaired.values() if m in enabled}
    for key, owed in (("restartService", marks), ("restartOld", olds)):
        for n, ms in owed.items():
            for m in ms:
                # The socket now starts another service, or is not grouped: start it alone.
                if m not in {r[0] for r in p.restart}:
                    p.restart.append((m, "start", [f"{m} stopped by the last deploy"]))
                p.marked.append((n, key, m))


def _owed(rec: Dict, key: str) -> List[str]:
    """The services a socket record owes a start under `key` (one name or a list)."""
    value = rec.get(key)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return list(dict.fromkeys(v for v in value if isinstance(v, str)))
    return []


def _owe(records: Dict[str, Dict], name: str, key: str, svc: str) -> None:
    rec = records.setdefault(name, {})
    rec[key] = list(dict.fromkeys(_owed(rec, key) + [svc]))


def _settle(records: Dict[str, Dict], name: str, key: str, svc: str) -> None:
    rec = records.get(name)
    if rec is None:
        return
    left = [m for m in _owed(rec, key) if m != svc]
    if left:
        rec[key] = left
    else:
        rec.pop(key, None)


def _plan_removal(p: Plan, name: str, rec: Dict, env: Env) -> None:
    where = paths(name, env)
    before, forgotten, kept = len(p.files), len(p.forget), len(p.kept)
    _plan_file(p, name, "unit", where["unit"], None, rec)
    _plan_file(p, name, "dropIn", where["dropIn"], None, rec)
    # With no unit file left (its template goes), only the edited drop-in is kept.
    if len(p.kept) > kept and (os.path.lexists(where["unit"]) or _left(name, p, env)):
        why = "; ".join(w for _n, w in p.kept[kept:])
        del p.files[before:], p.forget[forgotten:]
        p.kept[kept:] = [(name, why)]
        return
    removing_unit = any(c.kind == "unit" and c.action == "remove" for c in p.files[before:])
    if _template(name):
        p.need_reload |= bool(rec.get("pending"))
        return  # no instance to stop: only its files go
    now, why = live(name, env)
    if now is None:
        del p.files[before:]
        p.errors.append(f"systemd: {name}: systemctl show failed: {why}")
        return
    p.need_reload |= now.need_reload
    # With a vendor unit below, the unit keeps existing: restart onto it, don't stop it.
    own_left = os.path.lexists(where["unit"]) and not removing_unit
    orphaned = not own_left and not _left(name, p, env)
    t = _template_of(name)
    template_going = any(c.unit == t and c.kind == "unit" and c.action == "remove" for c in p.files)
    gone = (removing_unit or template_going) and orphaned
    if protected(name):
        if gone and now.running:
            p.forget.append((name, "protected unit left running; stop it by hand"))
        gone = False
    if gone or (rec.get("enabled") and now.load != "not-found" and not protected(name)):
        p.stop.append(name)
    elif rec.get("enabled"):
        # The unit is gone (package removed), or must keep running: never disabled.
        if protected(name):
            p.forget.append((name, "protected unit left enabled; disable it by hand"))
        p.disowned.append(name)
    recover = rec.get("pending") and now.active == "failed"
    if name not in p.stop and (
        (any(c.action == "remove" for c in p.files[before:]) or rec.get("pending"))
        and _restartable(name)
        and (now.running or recover)
        and not orphaned
    ):
        # Our files go: restart a running unit so their settings drop too.
        verb = "try-restart" if now.running else "restart"
        p.restart.append((name, verb, ["tools' files removed"]))
    if rec.get("masked"):
        p.unmask.append(name)
    if gone:
        p.reset.append(name)


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------


def _ok(env: Env, what: str, *args: str) -> bool:
    rc, out, err = systemctl(env, *args)
    if rc != 0:
        log(f"systemd: {what} failed: {(err or out).strip() or f'exit {rc}'}", Color.RED)
        return False
    return True


def _write(c: FileChange) -> bool:
    try:
        os.makedirs(os.path.dirname(c.path), mode=0o755, exist_ok=True)
        fsutil.atomic_write(c.path, c.data, 0o644)
    except OSError as e:
        log(f"systemd: cannot write {c.path}: {e}", Color.RED)
        return False
    log(f"{'Created' if c.action == 'create' else 'Updated'} {c.path}", Color.GREEN)
    return True


def _remove(c: FileChange, rec: Dict, env: Env) -> bool:
    exists, now, problem = _read(c.path)
    if c.kind == "dropIn" and os.path.islink(os.path.dirname(c.path)):
        problem = f"{os.path.dirname(c.path)} is a symlink"
    if exists and (problem or now != c.old):
        log(f"systemd: not removing {c.path}: {problem or 'changed since planning'}", Color.RED)
        return False
    try:
        if not env.root:
            env.trash(c.path)
        elif exists:
            os.unlink(c.path)
    except OSError as e:
        log(f"systemd: cannot remove {c.path}: {e}", Color.RED)
        return False
    log(f"Removed {c.path}", Color.GREEN)
    if c.kind == "dropIn" and rec.get("dropInDir"):
        try:
            os.rmdir(os.path.dirname(c.path))
        except OSError:
            debug(f"systemd: {os.path.dirname(c.path)} not empty; left")
    return True


def apply(p: Plan, state: Dict, env: Env) -> bool:
    """Run the plan in a fixed order: stop, disable, unmask, write and remove files, one
    daemon-reload, mask, reenable, enable --now and restarts (sockets, then the rest),
    socket groups, reset-failed. State keeps a removed unit until its files are gone;
    a unit whose step failed is `pending`."""
    if p.errors:
        for err in p.errors:
            log(err, Color.RED)
        return False
    for name, why in p.blocked:
        log(f"systemd: skip {name}: {why}", Color.YELLOW)
    tracked = _tracked(state)
    records = {n: dict(r) for n, r in tracked.items() if n not in p.records}
    records.update({n: dict(r) for n, r in p.records.items()})
    failed: set = set()
    for name in p.stop:
        # A unit still configured is only stopped; its enablement is handled below.
        enabled = name not in p.records and (tracked.get(name) or {}).get("enabled")
        args = ("disable", "--now", name) if enabled else ("stop", name)
        if _ok(env, f"stop {name}", *args):
            if name not in p.records:
                records[name].pop("enabled", None)
        else:
            failed.add(name)
    for name in p.disowned:
        records[name].pop("enabled", None)

    def step(name: str, what: str, *args: str) -> None:
        """Run one step; when it fails or is skipped, keep the record as it was."""
        rec = records[name]
        if name not in failed and _ok(env, f"{what} {name}", *args):
            log(f"systemd: {what} {name}", Color.GREEN)
            if what == "unmask":
                rec.pop("masked", None)
            elif what == "enable":
                rec.pop("unstarted", None)
            return
        failed.add(name)
        if what == "reenable":
            rec["reenable"] = True
        elif what == "mask":
            rec.pop("masked", None)
        elif what == "unmask":
            rec["masked"] = True
        elif what == "disable":
            rec["enabled"] = True
        elif what == "enable":
            rec["unstarted"] = True
            if not (tracked.get(name) or {}).get("enabled"):
                # Ours to disable later only if the enable itself went through.
                now, _why = live(name, env)
                if not (now and now.file_state in _ENABLED):
                    rec.pop("enabled", None)

    # Before files: units stop while their old files are still there.
    for name in p.disable:
        step(name, "disable", "disable", "--now", name)
    # A mask is a symlink at the unit path.
    for name in p.unmask:
        step(name, "unmask", "unmask", name)

    def keep(c: FileChange) -> None:
        """The file was not written or removed: its record stays as it was."""
        failed.add(c.unit)
        old = tracked.get(c.unit) or {}
        rec = records.setdefault(c.unit, {})
        if old.get(c.kind):
            rec[c.kind] = old[c.kind]
        else:
            rec.pop(c.kind, None)
        if c.kind == "dropIn" and old.get("dropInDir"):
            rec["dropInDir"] = True

    reload = False
    for c in p.files:
        if c.unit in failed:
            if c.action in ("create", "update", "remove"):
                keep(c)
            continue
        if c.action in ("create", "update"):
            if _write(c):
                reload = True
            else:
                keep(c)
        elif c.action == "remove":
            if _remove(c, tracked.get(c.unit) or {}, env):
                reload = True
                records.get(c.unit, {}).pop(c.kind, None)
            else:
                keep(c)
        elif c.action == "forget":
            records.get(c.unit, {}).pop(c.kind, None)
    for name, why in p.forget:
        log(f"systemd: forget {name}: {why}", Color.YELLOW)
    for name, why in p.kept:
        log(f"systemd: not removing {name}: {why}; still tracked", Color.YELLOW)
    for name, why in p.later:
        log(f"systemd: {name} not restarted ({why}); takes effect after reboot", Color.YELLOW)
    reloaded = not (reload or p.need_reload) or _ok(env, "daemon-reload", "daemon-reload")
    if not reloaded:
        failed |= {c.unit for c in p.files if c.action in ("create", "update", "remove")}
        failed |= set(p.mask) | set(p.reenable) | set(p.enable) | {n for n, _v, _w in p.restart}
        failed |= {n for s, socks, _w in p.sockets for n in [s, *socks]}
        failed |= {n for n, r in tracked.items() if r.get("pending")}
    for name in p.mask:
        step(name, "mask", "mask", name)
    for name in p.reenable:
        step(name, "reenable", "reenable", name)
    # A socket's old service may still hold its listener.
    for name, old in p.unpaired.items():
        if name not in failed and not _ok(env, f"stop {old}", "stop", old):
            failed.add(name)
    # Sockets first: systemd refuses to start a socket while its service runs.
    for sockets in (True, False):
        for name in p.enable:
            if name.endswith(".socket") == sockets and name not in p.group_enable:
                now_ = () if name in p.link_only else ("--now",)
                step(name, "enable", "enable", *now_, name)
        for name, verb, why in p.restart:
            if name in failed or name.endswith(".socket") != sockets:
                continue
            if _ok(env, f"restart {name}", verb, name):
                p.units_done.add(name)
                log(f"Restarted {name} ({', '.join(why)} changed)", Color.GREEN)
            else:
                failed.add(name)
    for n, key, m in p.marked:
        if m in failed:
            _owe(records, n, key, m)
        else:
            _settle(records, n, key, m)
    for n, key, m in p.unmark:
        _settle(records, n, key, m)
    for svc, names, why in p.sockets:
        group = {svc, *names}
        if group & failed or not _ok(env, f"stop {svc}", "stop", svc):
            failed |= group
            continue
        for n in names:
            if n in p.group_enable:
                step(n, "enable", "enable", "--now", n)
            elif not _ok(env, f"restart {n}", "restart", n):
                failed.add(n)
        bad = group & failed
        if not _ok(env, f"start {svc}", "start", svc) or bad:
            failed |= group
            for n in names:
                _owe(records, n, "restartService", svc)
            continue
        for n in names:
            _settle(records, n, "restartService", svc)
        p.units_done |= group
        log(f"Restarted {', '.join(names + [svc])} ({', '.join(why)} changed)", Color.GREEN)
    # Even when the socket step failed: the next plan no longer sees the old service.
    for name, old in p.unpaired.items():
        if old in p.restart_old and old not in failed:
            if not _ok(env, f"start {old}", "start", old):
                failed.add(old)
                _owe(records, name, "restartOld", old)
    for name in p.reset:
        if name not in failed:
            systemctl(env, "reset-failed", name)
    untouched = {n for n, _why in p.blocked + p.kept}
    for name in list(records):
        if name in untouched:
            continue
        if name in failed:
            records[name]["pending"] = True
        else:
            records[name].pop("pending", None)
        gone = (
            name not in p.records
            and name not in failed
            and not any(
                records[name].get(k) for k in ("unit", "dropIn", "enabled", "masked", *_MARKS)
            )
        )
        if gone:
            del records[name]
    _save(state, records, env)
    p.units_done -= failed
    return reloaded and not failed


# --------------------------------------------------------------------------
# Frontend glue
# --------------------------------------------------------------------------


def _other_scope(units: List[Unit], env: Env) -> List[Unit]:
    return [u for u in units if u.scope != env.scope]


def _note_other_scope(units: List[Unit], env: Env) -> None:
    others = _other_scope(units, env)
    if not others or privilege.UNDER_SUDO:
        return
    if env.root:
        debug(f"systemd: {len(others)} user unit(s) skipped as root; they run as your user")
    else:
        log(
            f"systemd: {len(others)} system unit(s) not managed as user; "
            "run sudo tools deploy --scope systemd",
            Color.YELLOW,
        )


def _setup(raw, state: Dict, env: Env, owed):
    """(plan, units) or (None, error). Off systemd hosts: (None, None)."""
    if unavailable(env):
        return None, None
    units, errors = parse_systemd(raw, env.home)
    bad = state_error(state, env)
    if bad:
        return None, bad
    mine = [u for u in units if u.scope == env.scope]
    _note_other_scope(units, env)
    if not mine and not _tracked(state) and not errors:
        return Plan(), units
    problem = None if errors else user_manager_error(env)
    if problem:
        return None, f"user units: {problem}"
    return plan(units, errors, state, env, owed), units


def install_systemd(
    raw,
    state: Dict,
    env: Optional[Env] = None,
    owed: Optional[Dict[str, List[str]]] = None,
    done: Optional[set] = None,
) -> bool:
    """`owed`: this scope's pending restartUnits (unit -> changed sources). Units restarted,
    or with nothing to restart, are added to `done`."""
    env = env or Env()
    owed = owed or {}
    why = unavailable(env)
    if why:
        if raw:
            log(f"systemd: skipping, {why}", Color.YELLOW)
        if done is not None:
            done |= set(owed)
        return True
    p, units = _setup(raw, state, env, owed)
    if p is None:
        log(f"systemd: {units}; nothing done", Color.RED)
        return False
    ok = apply(p, state, env)
    if done is not None and not p.errors:
        configured = {u.name for u in units if u.scope == env.scope}
        stale = set(owed) - configured
        for name in sorted(stale):
            log(f"systemd: restartUnits: no unit {name} configured; dropped", Color.YELLOW)
        done |= (p.units_done & set(owed)) | stale
    if not p.work():
        debug("All systemd units up to date", Color.BLUE)
    return ok


def restart_units(
    raw,
    owed: Dict[str, List[str]],
    state: Dict,
    env: Optional[Env] = None,
    done: Optional[set] = None,
) -> bool:
    """For units --scope or --only left out: restart this scope's running units whose
    restartUnits sources changed (`owed`: unit -> sources) and apply nothing else. Units
    restarted, or with nothing to restart, are added to `done`. What only a run of the
    section can restart right stays owed, with a note."""
    env = env or Env()
    done = set() if done is None else done
    if unavailable(env):
        done |= set(owed)
        return True
    units, errors = parse_systemd(raw, env.home)
    if errors:
        for name in owed:
            log(f"systemd: restartUnits: {name} held: systemd config has errors", Color.YELLOW)
        return True
    mine = {u.name: u for u in units if u.scope == env.scope}
    for name in sorted(set(owed) - set(mine)):
        log(f"systemd: restartUnits: no unit {name} configured; dropped", Color.YELLOW)
        done.add(name)
    wanted = [mine[n] for n in owed if n in mine]
    problem = state_error(state, env) or (user_manager_error(env) if wanted else None)
    if problem:
        log(f"systemd: {problem}; nothing restarted", Color.RED)
        return False
    tracked = _tracked(state)
    ok = True
    for u in wanted:
        why = ", ".join(owed[u.name])
        if u.mask or _template(u.name) or not _restartable(u.name):
            done.add(u.name)
            continue
        now, error = live(u.name, env)
        if now is None:
            log(f"systemd: {u.name}: systemctl show failed: {error}", Color.RED)
            ok = False
            continue
        rec = tracked.get(u.name)
        held = _held(u, rec, now, env)
        if held:
            log(
                f"systemd: restart {u.name} ({why} changed) waits for "
                f"tools deploy --scope systemd: {held}",
                Color.YELLOW,
            )
            continue
        # Down since a restart by tools failed: bring it back up, as `plan` does.
        recover = bool(rec.get("pending")) and now.active == "failed"
        if not now.running and not recover:
            done.add(u.name)
            continue
        verb = "restart" if recover else "try-reload-or-restart" if u.reload else "try-restart"
        if _ok(env, f"restart {u.name}", verb, u.name):
            rec.pop("pending", None)
            done.add(u.name)
            log(f"Restarted {u.name}: {why} changed", Color.GREEN)
        else:
            rec["pending"] = True
            ok = False
    return ok


def _held(u: Unit, rec: Optional[Dict], now: Live, env: Env) -> Optional[str]:
    """Why `restart_units` can't restart a unit on its own, or None."""
    if u.name.endswith(".socket"):
        return "its service has to stop first"
    if rec is None:
        return "not deployed by tools yet"
    if now.need_reload:
        return "its unit file changed"
    where = paths(u.name, env)
    scratch = Plan()
    return _plan_file(scratch, u.name, "unit", where["unit"], u.unit, rec) or _plan_file(
        scratch, u.name, "dropIn", where["dropIn"], u.drop_in, rec
    )


def drop_stale_system_units(raw, owed: Dict[str, List[str]], env: Optional[Env] = None) -> set:
    """As the user: owed `systemd:` restarts no configured system unit has, to drop; all
    of them off systemd hosts. Configured ones stay owed for `sudo tools deploy`."""
    env = env or Env()
    if not owed:
        return set()
    if unavailable(env):
        return set(owed)
    units, errors = parse_systemd(raw, env.home)
    if errors:
        return set()
    stale = set(owed) - {u.name for u in units if u.scope == "system"}
    for name in sorted(set(owed) - stale if not privilege.UNDER_SUDO else ()):
        log(
            f"systemd: restart {name} ({', '.join(owed[name])} changed) waits for "
            "sudo tools deploy",
            Color.YELLOW,
        )
    return stale


def _file_diff(c: FileChange) -> List[str]:
    if c.old is None or c.data is None:
        return []
    if looks_like_secret(c.data) or looks_like_secret(c.old):
        return ["    (secret, diff suppressed)"]
    text = format_diff_bytes(c.data, c.old, c.path)
    return [text] if text else []


def diff_systemd(
    raw,
    state: Dict,
    env: Optional[Env] = None,
    owed: Optional[Dict[str, List[str]]] = None,
    system_owed: Optional[Dict[str, List[str]]] = None,
    held_owed: Optional[Dict[str, List[str]]] = None,
) -> List[str]:
    """`owed`: this scope's pending restartUnits; `system_owed` (as the user): the
    system units' ones, and `held_owed` user units' ones left in root's records, both
    shown as waiting for `sudo tools deploy`."""
    env = env or Env()
    if unavailable(env):
        return []
    p, units = _setup(raw, state, env, owed or {})
    if p is None:
        return [f"  ! {units}"]
    scope = env.scope
    rows = [f"  ! {err}" for err in p.errors]
    if p.errors:
        return rows  # deploy holds the whole scope
    rows += [f"  ! skip {scope}/{n}: {why}" for n, why in p.blocked]
    rows += [f"  - stop {scope}/{n}" for n in p.stop]
    for c in p.files:
        if c.action == "create":
            rows.append(f"  + create {c.path}")
        elif c.action == "adopt":
            rows.append(f"  ~ adopt {c.path} (identical)")
        elif c.action == "update":
            rows.append(f"  ~ update {c.path}")
            rows += _file_diff(c)
        elif c.action == "remove":
            rows.append(f"  - remove {c.path}")
    rows += [f"  ~ forget {n} ({why})" for n, why in p.forget]
    rows += [f"  ? not removing {n}: {why}; still tracked" for n, why in p.kept]
    rows += [f"  ~ unmask {scope}/{n}" for n in p.unmask]
    rows += [f"  ~ mask {scope}/{n}" for n in p.mask]
    rows += [f"  ~ disable --now {scope}/{n}" for n in p.disable]
    rows += [f"  ~ enable {'' if n in p.link_only else '--now '}{scope}/{n}" for n in p.enable]
    for n, m in p.unpaired.items():
        again = "; started again, it is enabled" if m in p.restart_old else ""
        rows.append(f"  - stop {scope}/{m} ({n} no longer starts it{again})")
    rows += [f"  ~ reenable {scope}/{n} (unit file changed)" for n in p.reenable]
    for name, verb, why in p.restart:
        verb = "reload" if verb == "try-reload-or-restart" else "restart"
        rows.append(f"  ~ {verb} {scope}/{name} ({', '.join(why)} changed)")
    for svc, names, why in p.sockets:
        for n in names + [svc]:
            rows.append(f"  ~ restart {scope}/{n} ({', '.join(why)} changed)")
    rows += [f"  ! {scope}/{n}: takes effect after reboot ({why})" for n, why in p.later]
    if not env.root and system_owed and not p.errors:
        configured = {u.name for u in _other_scope(units, env)}
        rows += [
            f"  ~ restart system/{n} ({', '.join(src)} changed; under sudo tools deploy)"
            for n, src in sorted(system_owed.items())
            if n in configured
        ]
    if not env.root and held_owed:
        configured = {u.name for u in units if u.scope == scope}
        rows += [
            f"  ~ restart user/{n} ({', '.join(src)} changed; under sudo tools deploy)"
            for n, src in sorted(held_owed.items())
            if n in configured
        ]
    return rows


def has_work(raw, state: Dict) -> bool:
    return raw is not None or bool(state.get("systemd"))
