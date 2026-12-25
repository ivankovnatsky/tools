"""macOS permissions, login items, appearance and host settings through settingsctl
(`settings`).

Config shape::

    settingsctl:
      path: ~/.local/bin/settings                # optional; see "Finding settings" below
      fullDiskAccess: [kitty, Terminal]          # settings fulldiskaccess --enable / revoke
      accessibility: [Hammerspoon]               # settings accessibility enable / revoke
      loginItems: [Hammerspoon, LosslessSwitcher]  # settings login add / remove
      appearanceInit: true                       # settings appearance --init, once
      scalingInit: true                          # settings scaling --init, while pending
      locationInit: true                         # settings location --init, while off
      defaultBrowser: firefox                    # settings defaultbrowser set
      # root only (sudo tools deploy):
      hostName: my-mac                           # settings hostname set --host-name
      localHostName: my-mac                      # ... --local-host-name
      computerName: My Mac                       # ... --computer-name
      timeZone: Europe/Helsinki                  # settings timezone set
      timeZoneFile: ~/.config/time-zone          # ... read from a file, instead of timeZone
      sleep: {computer: never, display: 10, disk: never}  # settings sleep set
      remoteLogin: true                          # settings remotelogin set on|off

Every command runs as `settings --no-state ...`, so settingsctl keeps no state of its
own; state.json under `settingsctl` records what tools granted. A privacy list with
names not recorded as granted reads the pane (`settings <pane> list --json`) and enables the
ones not on; login items are read with `settings login list --json` every run and missing
ones added with `settings login add`. A name matches any item with that name; an app path
only an item at that path, and same-name items elsewhere are removed by path first. A
recorded name that leaves its list (or the key or section goes, or the list is `[]`) is
revoked: `settings <pane> revoke` for privacy panes, `settings login remove` per login
item. Names tools never recorded are left alone. The record lists every name tools
granted or tried to grant, so revokes cover them all; `settingsctl.unconfirmed` holds
the ones a failed step left unverified, which count as not granted until a live read or
an apply confirms them. Names whose revoke failed stay recorded. An unreadable login item
list fails the section.

`appearanceInit` runs `settings appearance --init` once and records it. `scalingInit`
runs `settings scaling --init` while `settings scaling --status --json` reports it
pending; once a status read shows it done it is recorded, and an unreadable status (a
`settings` without `--json`) then skips it. `locationInit` runs `settings location --init` (which
only reports) while `settings location --status` is not enabled. Every other key is read
first (`settings ... get --json`) and set only when it differs; a default browser the read
cannot name is left alone when tools last wrote the declared one. `update` (`deploy
--update`) runs what only a record skipped. Root keys
run in the sudo phase; as the user they are read and reported in a note. The first set
of a scalar key records its prior value under `settingsctl.previous` (root's records for
root keys); when the key leaves config that value is set again if the key still holds
what tools wrote, and the record is forgotten when it holds the prior value already, was
changed by hand, or the prior value cannot be set with `settings` (Remote Login is never
turned off, to keep SSH). A restore that fails, or a browser change macOS asks to confirm,
is tried once and forgotten with a warning; a failed read keeps the record. Keys tools
set before it recorded prior values are left as is. Root's records wait for `sudo tools
deploy`; without sudo the user phase names them in a note.

With `settings` missing while records remain, the section fails and keeps them all, even
when the section was removed; keep `settings` installed until removal finishes.

Finding settings: `path` when given; otherwise, as the user, `settings` on PATH and
then in `paths.uvBin`. Root never searches its own PATH: it uses `path`, `paths.uvBin`
or the user's usual tool dirs (~/.local/bin, /opt/homebrew/bin, /opt/homebrew/sbin) and
fails when none has it.
"""

import json
import os
import pwd
import re
import shutil
import sys
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set, Tuple

from tools import privilege
from tools.log import Color, log
from tools.state import ROOT_KEY
from tools.util import run_command

LIST_KEYS = ("fullDiskAccess", "accessibility", "loginItems")
BOOL_KEYS = ("appearanceInit", "scalingInit", "locationInit")
NAME_KEYS = {
    "hostName": "--host-name",
    "localHostName": "--local-host-name",
    "computerName": "--computer-name",
}
ZONE_FILE = "timeZoneFile"
ZONE_ERROR = "timeZoneError"
ROOT_KEYS = (*NAME_KEYS, "timeZone", ZONE_FILE, "sleep", "remoteLogin")
USER_KEYS = LIST_KEYS + BOOL_KEYS + ("defaultBrowser",)
KEYS = ("path",) + USER_KEYS + ROOT_KEYS
SLEEP_KEYS = ("computer", "display", "disk")
ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*")
ZONE_FILE_MAX = 255
ROOT_HINT = "run sudo tools deploy --scope settingsctl"
PREVIOUS = "previous"
ROOT_IDS = (*NAME_KEYS, "timeZone", *(f"sleep.{n}" for n in SLEEP_KEYS), "remoteLogin")
USER_IDS = ("defaultBrowser",)

NO_STATE = "--no-state"
SUDO_VARS = ("SUDO_USER", "SUDO_UID", "SUDO_GID", "SUDO_COMMAND")
APPEARANCE_INIT = ["appearance", "--init"]
EVERY_RUN = {"scalingInit": ["scaling", "--init"], "locationInit": ["location", "--init"]}
SCALING_STATUS = ("scaling", "--status")
REVOKE_DELETES = ("accessibility",)
# `settings` exit code when the app running it lacks Accessibility (privacy_pane.py).
NO_ACCESS_EXIT = 3
PANE = {"fullDiskAccess": "fulldiskaccess", "accessibility": "accessibility"}
ENABLE = {
    "fullDiskAccess": ["fulldiskaccess", "--enable"],
    "accessibility": ["accessibility", "enable"],
}


def _name(key: str, app: str) -> str:
    if key == "loginItems":
        return os.path.splitext(os.path.basename(app))[0] if "/" in app else app
    return app.partition("=")[0].strip()


def _names(key: str, apps: List[str]) -> List[str]:
    return [_name(key, a) for a in apps]


def _sleep_error(value) -> Optional[str]:
    if value == "never":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 180:
        return f"must be minutes (1-180) or 'never', got {value!r}"
    return None


def _value_error(key: str, value) -> Optional[str]:
    if key in BOOL_KEYS or key == "remoteLogin":
        return None if isinstance(value, bool) else "must be true or false"
    if key == "path":
        if not isinstance(value, str) or not os.path.isabs(os.path.expanduser(value)):
            return "must be an absolute path to the settings binary"
        return None
    if key == ZONE_FILE:
        if not isinstance(value, str) or not os.path.isabs(os.path.expanduser(value)):
            return "must be an absolute path to a file holding the time zone"
        return None
    if key == "sleep":
        if not isinstance(value, dict) or not value:
            return f"must map {list(SLEEP_KEYS)} to minutes or 'never'"
        unknown = set(value) - set(SLEEP_KEYS)
        if unknown:
            return f"unknown keys {sorted(unknown, key=str)} (expected {list(SLEEP_KEYS)})"
        for name, minutes in value.items():
            why = _sleep_error(minutes)
            if why:
                return f"{name}: {why}"
        return None
    if not isinstance(value, str) or not value.strip() or "\n" in value:
        return "must be a non-empty single-line string"
    if value.startswith("-"):
        return "must not start with '-'"
    return None


def parse(raw) -> Tuple[Dict, List[str]]:
    """Validate `settingsctl`. Returns ({key: value} for declared keys, errors); any error
    holds the whole section. Names, zones and browsers are checked by settingsctl."""
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        return {}, [f"settingsctl must be a mapping, got {type(raw).__name__}"]
    errors = []
    unknown = set(raw) - set(KEYS)
    if unknown:
        errors.append(f"unknown keys {sorted(unknown, key=str)} (expected {sorted(KEYS)})")
    spec: Dict = {}
    for key in LIST_KEYS:
        apps = raw.get(key)
        if apps is None:
            continue
        if not isinstance(apps, list) or not all(
            isinstance(a, str) and a.strip() and "," not in a for a in apps
        ):
            errors.append(f"{key}: must be a list of app names without commas")
            continue
        spec[key] = [a.strip() for a in apps]
    for key in KEYS:
        if key in LIST_KEYS or raw.get(key) is None:
            continue
        why = _value_error(key, raw[key])
        if why:
            errors.append(f"{key}: {why}")
            continue
        spec[key] = raw[key]
    if raw.get("timeZone") is not None and raw.get(ZONE_FILE) is not None:
        errors.append(f"timeZone and {ZONE_FILE} are both set; use one")
    return ({} if errors else spec), errors


def _read_zone(path: str) -> str:
    """The zone name in path. Errors never quote the content."""
    path = os.path.expanduser(path)
    try:
        if not os.path.isfile(path):
            raise RuntimeError(f"{ZONE_FILE} {path} is missing or not a file")
        with open(path, encoding="utf-8") as f:
            text = f.read(ZONE_FILE_MAX + 1)
    except OSError as e:
        raise RuntimeError(f"cannot read {ZONE_FILE} {path}: {e.strerror or e}") from e
    except UnicodeDecodeError as e:
        raise RuntimeError(f"{ZONE_FILE} {path} does not hold a time zone name") from e
    value = text.strip()
    if len(text) > ZONE_FILE_MAX or not ZONE_NAME.fullmatch(value):
        raise RuntimeError(f"{ZONE_FILE} {path} does not hold a time zone name")
    return value


def _load_zone(spec: Dict) -> Dict:
    """spec with `timeZone` read from `timeZoneFile`: None when it cannot be read, so the
    key still counts as declared and its records are kept."""
    if ZONE_FILE not in spec:
        return spec
    try:
        zone = _read_zone(spec[ZONE_FILE])
    except RuntimeError as e:
        return {**spec, "timeZone": None, ZONE_ERROR: str(e)}
    return {**spec, "timeZone": zone}


# --------------------------------------------------------------------------
# Finding and running settings
# --------------------------------------------------------------------------


@dataclass
class Runner:
    cli: str
    run: Callable
    env: Optional[Dict[str, str]] = None

    def call(self, *args: str) -> Tuple[int, str, str]:
        rc, stdout, stderr = self.run([self.cli, NO_STATE, *args], env=self.env)
        if rc != 0 and NO_STATE in (stderr or "") and "No such option" in (stderr or ""):
            stderr = (
                f"{self.cli} is too old for {NO_STATE}; update it "
                "(tools deploy --update --only uv:settingsctl, or rebuild its nix package)"
            )
        return rc, stdout, stderr

    def get(self, *args: str) -> Dict:
        rc, stdout, stderr = self.call(*args, "--json")
        if rc != 0:
            raise RuntimeError(f"settings {' '.join(args)}: {(stderr or stdout).strip() or rc}")
        try:
            data = json.loads(stdout)
        except ValueError as e:
            raise RuntimeError(f"settings {' '.join(args)}: not JSON: {e}") from e
        if not isinstance(data, dict):
            raise RuntimeError(f"settings {' '.join(args)}: expected a JSON object")
        return data


def _env(root: bool) -> Optional[Dict[str, str]]:
    """As the user: HOME from passwd and no SUDO_*, since activation may run us with
    root's HOME or SUDO_USER=root and settingsctl derives its home from them."""
    if root:
        return None
    env = {k: v for k, v in os.environ.items() if k not in SUDO_VARS}
    env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    return env


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_cli(
    spec: Dict,
    paths: Optional[Dict],
    root: bool,
    which: Callable = shutil.which,
    executable: Callable[[str], bool] = _executable,
    home: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """(absolute path of `settings` or None, where it was looked for)."""
    if spec.get("path"):
        path = os.path.expanduser(spec["path"])
        return (path if executable(path) else None), path
    dirs = []
    uv_bin = (paths or {}).get("uvBin")
    if isinstance(uv_bin, str) and uv_bin:
        dirs.append(os.path.expanduser(uv_bin))
    if root:
        home = home or privilege.invoker().home
        dirs += [d.format(home=home) for d in privilege.USER_PATH_DIRS]
    else:
        found = which("settings")
        if found:
            return os.path.abspath(found), "PATH"
    for d in dict.fromkeys(dirs):
        candidate = os.path.join(d, "settings")
        if executable(candidate):
            return candidate, candidate
    return None, ("PATH, " if not root else "") + ", ".join(dict.fromkeys(dirs))


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------


def _fmt(value) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None:
        return "(not set)"
    return repr(value) if isinstance(value, str) and value != "never" else str(value)


def _shown(args: List[str]) -> str:
    return " ".join(a if a.startswith("-") or " " not in a else repr(a) for a in args)


def plan_root(
    spec: Dict, runner: Runner, priors: Optional[Dict] = None, held: Optional[set] = None
) -> Tuple[List[Tuple[str, List[str]]], List[str]]:
    """([(diff row, settings args)], read errors) for declared root keys; reads only.
    `priors` gets {record id: current value} for every key a set would change, `held`
    the ids a read showed at their declared value."""
    priors = {} if priors is None else priors
    held = set() if held is None else held
    todo: List[Tuple[str, List[str]]] = []
    errors: List[str] = []

    def guarded(key, fn):
        try:
            fn()
        except RuntimeError as e:
            errors.append(f"{key}: {e}")

    def names():
        current = runner.get("hostname", "get")
        args, was = [], []
        for key, flag in NAME_KEYS.items():
            if key in spec and current.get(key) != spec[key]:
                args += [flag, spec[key]]
                priors[key] = current.get(key)
                was.append(f"{key} {_fmt(current.get(key))}")
            elif key in spec:
                held.add(key)
        if args:
            cmd = ["hostname", "set", *args]
            todo.append((f"  ~ settings {_shown(cmd)} (now {', '.join(was)})", cmd))

    def zone():
        want = spec["timeZone"]
        if want is None:
            raise RuntimeError(spec[ZONE_ERROR])
        try:
            current = runner.get("timezone", "get", want)
        except RuntimeError as e:
            if ZONE_FILE not in spec:
                raise
            # The file may hold something other than a zone, so never quote it.
            why = str(e).replace(want, "<zone>")
            raise RuntimeError(f"{why} (from {ZONE_FILE} {spec[ZONE_FILE]})") from None
        if not current.get("matches"):
            cmd = ["timezone", "set", want]
            priors["timeZone"] = current.get("timeZone")
            now = _fmt(current.get("timeZone"))
            todo.append((f"  ~ settings {_shown(cmd)} (now {now})", cmd))
        else:
            held.add("timeZone")

    def sleep():
        sources = runner.get("sleep", "get").get("sources") or {}
        if not sources:
            raise RuntimeError("settings sleep get: no power sources")
        args, was = [], []
        for name, want in spec["sleep"].items():
            values = {src: (vals or {}).get(name) for src, vals in sources.items()}
            if all(v == want for v in values.values()):
                held.add(f"sleep.{name}")
                continue
            args += [f"--{name}", str(want)]
            priors[f"sleep.{name}"] = values
            seen = set(values.values())
            now = (
                _fmt(next(iter(seen)))
                if len(seen) == 1
                else ", ".join(f"{s} {_fmt(v)}" for s, v in values.items())
            )
            was.append(f"{name} {now}")
        if args:
            cmd = ["sleep", "set", *args]
            todo.append((f"  ~ settings {_shown(cmd)} (now {'; '.join(was)})", cmd))

    def remote_login():
        want = spec["remoteLogin"]
        current = runner.get("remotelogin", "get")
        enabled, loaded = bool(current.get("enabled")), bool(current.get("loaded"))
        done = (enabled and loaded) if want else not (enabled or loaded)
        if not done:
            priors["remoteLogin"] = _remote_login(current)
            mode = "on" if want else "off"
            cmd = ["remotelogin", "set", mode]
            state = f"enabled {_fmt(enabled)}, loaded {_fmt(loaded)}"
            todo.append((f"  ~ settings {_shown(cmd)} (now {state})", cmd))
        else:
            held.add("remoteLogin")

    if any(k in spec for k in NAME_KEYS):
        guarded("hostname", names)
    if "timeZone" in spec:
        guarded("timeZone", zone)
    if "sleep" in spec:
        guarded("sleep", sleep)
    if "remoteLogin" in spec:
        guarded("remoteLogin", remote_login)
    return todo, errors


def _login_items(runner: Runner) -> List[Tuple[str, Optional[str]]]:
    """Current login items as (name, path); RuntimeError when they cannot be read. Paths
    are None from a `settings` too old for `login list --json`, which lists names only."""
    rc, stdout, stderr = runner.call("login", "list", "--json")
    if rc == 0:
        try:
            items = json.loads(stdout)["items"]
        except (ValueError, TypeError, KeyError) as e:
            raise RuntimeError(f"settings login list: not the expected JSON: {e}") from e
        if not isinstance(items, list):
            raise RuntimeError("settings login list: expected a JSON list of items")
        return [
            (i["name"], i.get("path") if isinstance(i.get("path"), str) else None)
            for i in items
            if isinstance(i, dict) and isinstance(i.get("name"), str)
        ]
    if "No such option" not in (stderr or ""):
        raise RuntimeError(f"settings login list: {(stderr or stdout).strip() or rc}")
    rc, stdout, stderr = runner.call("login", "list")
    if rc != 0:
        raise RuntimeError(f"settings login list: {(stderr or stdout).strip() or rc}")
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    return [] if lines == ["No login items found."] else [(n, None) for n in lines]


def _read(
    key: str, runner: Optional[Runner], errors: Optional[List[str]] = None
) -> Optional[Tuple[set, set]]:
    """(names granted now, names still revocable) for key; None when unreadable, with the
    reason appended to `errors` for a pane."""
    if not runner:
        return None
    if key == "loginItems":
        try:
            items = {name for name, _ in _login_items(runner)}
        except RuntimeError:
            return None
        return items, items
    try:
        items = runner.get(PANE[key], "list").get("items")
    except RuntimeError as e:
        if errors is not None:
            errors.append(str(e))
        return None
    if not isinstance(items, list):
        return None
    rows = [i for i in items if isinstance(i, dict) and isinstance(i.get("name"), str)]
    granted = {i["name"] for i in rows if i.get("enabled")}
    return granted, ({i["name"] for i in rows} if key in REVOKE_DELETES else granted)


def _live(key: str, runner: Optional[Runner], errors: Optional[List[str]] = None) -> Optional[set]:
    """Names granted now (enabled pane rows, or login items); None when unreadable."""
    read = _read(key, runner, errors)
    return None if read is None else read[0]


def _lists(section) -> Dict[str, List[str]]:
    if not isinstance(section, dict):
        return {}
    return {
        key: [n for n in names if isinstance(n, str)]
        for key, names in section.items()
        if key in LIST_KEYS and isinstance(names, list) and names
    }


def recorded(state: Optional[Dict]) -> Dict[str, List[str]]:
    """{list key: names tools granted or tried to grant} from state.json."""
    return _lists((state or {}).get("settingsctl"))


def unconfirmed(state: Optional[Dict]) -> Dict[str, List[str]]:
    """{list key: recorded names a failed step left unverified} from state.json."""
    section = (state or {}).get("settingsctl")
    return _lists(section.get("unconfirmed") if isinstance(section, dict) else None)


def _legacy_appearance_marker() -> str:
    home = pwd.getpwuid(os.getuid()).pw_dir
    return os.path.join(home, ".local/state/settings/appearance/last-run")


def _inited(state: Optional[Dict]) -> bool:
    section = (state or {}).get("settingsctl")
    return isinstance(section, dict) and section.get("appearanceInit") is True


def _init_done(state: Optional[Dict]) -> bool:
    """appearanceInit already ran: recorded, or settingsctl's own marker from before
    tools recorded it, so an upgrade never forces dark mode again."""
    return _inited(state) or os.path.exists(_legacy_appearance_marker())


@dataclass
class ListStep:
    key: str
    row: str
    args: List[str]
    revoke: List[str]
    grant: List[str]
    # args of a step that must succeed first, else this one is skipped
    after: Optional[List[str]] = None


def _step(key: str, sign: str, args: List[str], revoke: List[str], grant: List[str]) -> ListStep:
    return ListStep(key, f"  {sign} settings {_shown(args)}", args, revoke, grant)


def _expand(path: str) -> str:
    """``~`` as the passwd home of the user tools runs as, not $HOME (see _env)."""
    if path == "~" or path.startswith("~/"):
        return pwd.getpwuid(os.getuid()).pw_dir + path[1:]
    return os.path.expanduser(path)


def _norm(path: str) -> str:
    """Resolved, so an app behind a symlinked folder (~/Applications/Home Manager Apps
    into /nix/store) matches whichever path System Events lists."""
    return os.path.realpath(_expand(path))


def _app_exists(path: str) -> bool:
    return os.path.exists(_expand(path))


def _login_steps(
    app: str, current: List[Tuple[str, Optional[str]]], declared: Set[str]
) -> List[ListStep]:
    """Steps that make ``app`` a login item. A name matches any item with that name; a
    path matches only an item at that path, and same-name items at undeclared paths (a
    stale copy, say in ~/Applications/Home Manager Apps) are removed once the add
    succeeded, and only while the declared app exists. Items without a known path match
    by name."""
    name = _name("loginItems", app)
    if "/" not in app:
        return [] if any(n == name for n, _ in current) else [_add_step(app)]
    want = _norm(app)
    present = any(p is not None and _norm(p) == want for _, p in current)
    stale = sorted(
        {p for n, p in current if n == name and p is not None and _norm(p) not in declared}
    )
    if stale and not _app_exists(app):
        log(f"settingsctl: {app} is missing; keeping login item(s) {stale}", Color.YELLOW)
        return []
    remove = [_step("loginItems", "-", ["login", "remove", p], [], []) for p in stale]
    if present or (not stale and any(n == name and p is None for n, p in current)):
        return remove
    add = _add_step(app)
    for step in remove:
        step.after = add.args
    return [add] + remove


def _revoke_steps(
    name: str, current: Optional[List[Tuple[str, Optional[str]]]], declared: Set[str]
) -> List[ListStep]:
    """Remove a dropped login item: by name when the live list is unknown or has one
    item of that name, else each such item by its path, so same-name items at several
    paths all go. Declared paths are never removed."""
    matching = [p for n, p in (current or []) if n == name]
    single = len(matching) == 1 and (matching[0] is None or _norm(matching[0]) not in declared)
    if current is None or single:
        return [_step("loginItems", "-", ["login", "remove", name], [name], [])]
    paths = sorted({p for n, p in current if n == name and p is not None})
    steps = [
        _step("loginItems", "-", ["login", "remove", p], [name], [])
        for p in paths
        if _norm(p) not in declared
    ]
    if any(n == name and p is None for n, p in current):
        steps.append(_step("loginItems", "-", ["login", "remove", name], [name], []))
    return steps


def _add_step(app: str) -> ListStep:
    return _step("loginItems", "+", ["login", "add", app], [], [_name("loginItems", app)])


def plan_lists(
    spec: Dict,
    runner: Optional[Runner],
    record: Dict[str, List[str]],
    doubtful: Optional[Dict[str, List[str]]] = None,
) -> Tuple[List[ListStep], List[str]]:
    """(applies and revokes for the list keys, read errors); reads only. Every recorded
    name is revocable; unconfirmed ones count as not granted. Live reads decide which
    targets still need an apply."""
    steps: List[ListStep] = []
    errors: List[str] = []
    for key in LIST_KEYS:
        apps = spec.get(key) or []
        had = set(record.get(key) or [])
        granted = had - set((doubtful or {}).get(key) or [])
        dropped = sorted(had - set(_names(key, apps)))
        if key == "loginItems":
            if not apps and not dropped:
                continue
            current = None
            if runner:
                try:
                    current = _login_items(runner)
                except RuntimeError as e:
                    errors.append(f"loginItems: {e}")
            declared = {_norm(a) for a in apps if "/" in a}
            if current is None:
                steps += [_add_step(a) for a in apps if _name(key, a) not in granted]
            else:
                for app in apps:
                    steps += [
                        step
                        for step in _login_steps(app, current, declared)
                        if step.args not in [s.args for s in steps]
                    ]
            for name in dropped:
                steps += _revoke_steps(name, current, declared if current is not None else set())
            continue
        pending = [a for a in apps if _name(key, a) not in granted]
        unknown = False
        why: List[str] = []
        if pending:
            current = _live(key, runner, why)
            if current is not None:
                pending = [a for a in apps if _name(key, a) not in current]
            unknown = current is None and runner is not None
        if pending:
            args = [*ENABLE[key], ",".join(pending)]
            step = _step(key, "+", args, [], _names(key, pending))
            if unknown:
                # Unread pane: the apps may be on already, so don't show them as pending.
                reason = f" ({'; '.join(why)})" if why else ""
                step.row = (
                    f"  ? settings {_shown(args)}: could not read the {PANE[key]} list{reason}"
                )
            steps.append(step)
        if dropped:
            args = [PANE[key], "revoke", ",".join(dropped)]
            steps.append(_step(key, "-", args, dropped, []))
    return steps, errors


def plan_user(
    spec: Dict,
    runner: Optional[Runner],
    record: Optional[Dict[str, List[str]]] = None,
    inited: bool = False,
    doubtful: Optional[Dict[str, List[str]]] = None,
    state: Optional[Dict] = None,
    force: bool = False,
) -> Tuple[List[Tuple[str, List[str]]], List[str]]:
    """([(diff row, settings args)], read errors) for user keys and recorded lists."""
    steps, list_errors = plan_lists(spec, runner, record or {}, doubtful)
    todo, errors = plan_other(spec, runner, inited, state=state, force=force)
    return [(step.row, step.args) for step in steps] + todo, list_errors + errors


def _location_on(runner: Runner) -> bool:
    rc, stdout, _stderr = runner.call("location", "--status")
    return rc == 0 and stdout.strip() == "Location Services: enabled"


def _scaling_pending(runner: Optional[Runner]) -> Optional[bool]:
    """Whether `settings scaling --init` would change the display; None when unknown
    (a failed read, or a `settings` too old for `scaling --status --json`)."""
    if not runner:
        return None
    try:
        pending = runner.get(*SCALING_STATUS).get("initPending")
    except RuntimeError:
        return None
    return pending if isinstance(pending, bool) else None


def _scaled(state: Optional[Dict]) -> bool:
    section = (state or {}).get("settingsctl")
    return isinstance(section, dict) and section.get("scalingInit") is True


# Set on a defaultBrowser record once a read named the written browser: an unnamed read
# after that is drift, not a browser `defaultbrowser` cannot name.
NAMED = "named"


def _unnamed_written(entry: Dict):
    """The browser tools wrote, when no read ever named it, else None."""
    return None if entry.get(NAMED) else entry.get("written")


def plan_other(
    spec: Dict,
    runner: Optional[Runner],
    inited: bool = False,
    priors: Optional[Dict] = None,
    held: Optional[set] = None,
    state: Optional[Dict] = None,
    force: bool = False,
) -> Tuple[List[Tuple[str, List[str]]], List[str]]:
    """([(diff row, settings args)], read errors) for the user keys that are not lists.
    A setting the live read cannot settle is skipped when state records it applied with
    the declared value, unless ``force``; a definite read always decides. `held` gets
    `scalingInit` when it needs no run."""
    priors = {} if priors is None else priors
    held = set() if held is None else held
    todo: List[Tuple[str, List[str]]] = []
    errors: List[str] = []
    if spec.get("appearanceInit") and not inited:
        todo.append((f"  ~ settings {_shown(APPEARANCE_INIT)}", APPEARANCE_INIT))
    for key, cmd in EVERY_RUN.items():
        if not spec.get(key):
            continue
        if key == "locationInit" and runner and _location_on(runner):
            continue
        if key == "scalingInit":
            pending = _scaling_pending(runner)
            if pending is False or (pending is None and _scaled(state) and not force):
                held.add(key)
                continue
        todo.append((f"  ~ settings {_shown(cmd)}", cmd))
    if "defaultBrowser" in spec and runner:
        want = spec["defaultBrowser"]
        try:
            current = runner.get("defaultbrowser", "get")
            if want not in (current.get("browsers") or []):
                errors.append(
                    f"defaultBrowser: {want!r} is not an installed browser"
                    f" (have {', '.join(current.get('browsers') or []) or 'none'})"
                )
            elif (
                current.get("defaultBrowser") is None
                and not force
                and _unnamed_written(previous(state).get("defaultBrowser", {})) == want
            ):
                # `defaultbrowser` marks no current browser for some apps (seen with Chrome).
                pass
            elif current.get("defaultBrowser") != want:
                cmd = ["defaultbrowser", "set", want]
                priors["defaultBrowser"] = current.get("defaultBrowser")
                now = _fmt(current.get("defaultBrowser"))
                todo.append((f"  ~ settings {_shown(cmd)} (now {now})", cmd))
            else:
                held.add("defaultBrowser")
        except RuntimeError as e:
            errors.append(f"defaultBrowser: {e}")
    return todo, errors


# --------------------------------------------------------------------------
# Prior values of scalar keys
# --------------------------------------------------------------------------


def _remote_login(current: Dict) -> Optional[bool]:
    """On, off, or None when sshd is only half on (enabled xor loaded)."""
    enabled, loaded = bool(current.get("enabled")), bool(current.get("loaded"))
    return enabled if enabled == loaded else None


def previous(state: Optional[Dict]) -> Dict[str, Dict]:
    """{record id: {"prior", "written"}} from state.json."""
    section = (state or {}).get("settingsctl")
    records = section.get(PREVIOUS) if isinstance(section, dict) else None
    if not isinstance(records, dict):
        return {}
    return {k: dict(v) for k, v in records.items() if isinstance(v, dict) and "prior" in v}


def _store_previous(state: Optional[Dict], records: Dict[str, Dict]) -> None:
    if state is None:
        return
    section = state.get("settingsctl")
    section = section if isinstance(section, dict) else {}
    if records:
        section[PREVIOUS] = records
    else:
        section.pop(PREVIOUS, None)
    if section:
        state["settingsctl"] = section
    else:
        state.pop("settingsctl", None)


def _wanted(spec: Dict, ids) -> Dict[str, object]:
    """{record id: declared value} for the ids in spec."""
    out = {}
    for rid in ids:
        key, _, sub = rid.partition(".")
        if sub:
            if sub in (spec.get(key) or {}):
                out[rid] = spec[key][sub]
        elif key in spec:
            out[rid] = spec[key]
    return out


def _remember(records: Dict[str, Dict], wanted: Dict[str, object], priors: Dict, held: set) -> None:
    """Record the prior value of ids first set now. Recorded ids a read showed at their
    declared value take it as `written`; ids about to be set keep theirs until the set
    succeeds (`_apply_sets`), and ids whose read failed keep theirs."""
    for rid, cur in priors.items():
        if rid not in records:
            records[rid] = {"prior": cur}
    for rid in held:
        if rid in records and rid in wanted:
            records[rid]["written"] = wanted[rid]


SET_IDS = {
    "hostname": tuple(NAME_KEYS),
    "timezone": ("timeZone",),
    "sleep": tuple(f"sleep.{n}" for n in SLEEP_KEYS),
    "remotelogin": ("remoteLogin",),
    "defaultbrowser": ("defaultBrowser",),
}


def _apply_sets(
    runner: Runner,
    todo: List[Tuple[str, List[str]]],
    records: Dict[str, Dict],
    wanted: Dict[str, object],
    priors: Dict,
) -> bool:
    """Apply each set; a successful one records its declared values as `written`. A failed
    one may have applied some values (`hostname set`, `sleep set`), so those a read now
    shows at their declared value are recorded as `written` too."""
    success = True
    for row, args in todo:
        ok = _run(runner, args) == 0
        success = ok and success
        for rid in SET_IDS.get(args[0], ()):
            if rid not in priors or rid not in records:
                continue
            if not ok:
                try:
                    if not _holds(rid, wanted[rid], runner):
                        continue
                except (RuntimeError, UnknownValue):
                    continue
            records[rid]["written"] = wanted[rid]
    return success


def _unrestorable(rid: str, prior, runner: Runner) -> Optional[str]:
    """Why `settings` cannot set prior back, or None."""
    key, _, sub = rid.partition(".")
    if sub:
        seen = set(prior.values()) if isinstance(prior, dict) and prior else {None}
        if len(seen) != 1:
            return "it differed per power source and settings sets all of them at once"
        value = next(iter(seen))
        if value is None:
            return "it was not set"
        return _sleep_error(value)
    if prior is None:
        return {
            "remoteLogin": "sshd was half on",
            "timeZone": "it was not a zoneinfo zone",
        }.get(key, "it was not set and settings cannot unset it")
    if key == "remoteLogin" and not prior:
        return (
            "turning Remote Login off could cut off SSH; turn it off by hand with"
            " `sudo settings remotelogin set off`"
        )
    if key == "defaultBrowser":
        browsers = runner.get("defaultbrowser", "get").get("browsers") or []
        if prior not in browsers:
            return "it is no longer installed"
    return None


def _restore_args(rid: str, prior) -> List[str]:
    key, _, sub = rid.partition(".")
    if sub:
        return ["sleep", "set", f"--{sub}", str(next(iter(prior.values())))]
    if key in NAME_KEYS:
        return ["hostname", "set", NAME_KEYS[key], prior]
    if key == "remoteLogin":
        return ["remotelogin", "set", "on" if prior else "off"]
    return [{"timeZone": "timezone", "defaultBrowser": "defaultbrowser"}[key], "set", prior]


def _browser_unnamed(runner: Runner) -> bool:
    """`defaultbrowser` names no current browser (see plan_other)."""
    return runner.get("defaultbrowser", "get").get("defaultBrowser") is None


class UnknownValue(Exception):
    """A recorded value settings rejects (a zone it no longer knows)."""


def _holds(rid: str, value, runner: Runner) -> bool:
    """The live setting for rid equals value (a recorded prior or written value). A failed
    read raises RuntimeError; a value settings rejects raises UnknownValue."""
    key, _, sub = rid.partition(".")
    if sub:
        sources = runner.get("sleep", "get").get("sources") or {}
        if not sources:
            raise RuntimeError("settings sleep get: no power sources")
        now = {src: (vals or {}).get(sub) for src, vals in sources.items()}
        if isinstance(value, dict):
            return now == value
        return bool(now) and all(v == value for v in now.values())
    if key in NAME_KEYS:
        return runner.get("hostname", "get").get(key) == value
    if key == "timeZone":
        if not value:
            return runner.get("timezone", "get").get("timeZone") is None
        try:
            return bool(runner.get("timezone", "get", value).get("matches"))
        except RuntimeError:
            runner.get("timezone", "get")
            raise UnknownValue(f"settings no longer knows zone {value!r}") from None
    if key == "remoteLogin":
        return _remote_login(runner.get("remotelogin", "get")) == value
    return runner.get("defaultbrowser", "get").get("defaultBrowser") == value


def plan_restore(
    spec: Dict, runner: Runner, records: Dict[str, Dict], ids
) -> Tuple[List[Tuple[str, List[str], str]], List[Tuple[str, str]], List[str]]:
    """([(diff row, settings args, record id)] restores, [(record id, reason)] to forget,
    read errors) for recorded ids among `ids` that left config; reads only."""
    restores: List[Tuple[str, List[str], str]] = []
    forget: List[Tuple[str, str]] = []
    errors: List[str] = []
    declared = _wanted(spec, ids)
    for rid in [r for r in ids if r in records and r not in declared]:
        entry = records[rid]
        prior = entry.get("prior")
        try:
            # Unreadable, as in plan_other: trust what tools wrote, so restore.
            unnamed = (
                rid == "defaultBrowser"
                and _unnamed_written(entry) is not None
                and _browser_unnamed(runner)
            )
            written = unnamed or ("written" in entry and _holds(rid, entry["written"], runner))
            if not unnamed and _holds(rid, prior, runner):
                forget.append((rid, "already gone"))
                continue
            if not written:
                forget.append((rid, "changed by hand; left as is"))
                continue
            why = _unrestorable(rid, prior, runner)
        except UnknownValue as e:
            forget.append((rid, f"{e}; left as is"))
            continue
        except RuntimeError as e:
            # A failed read keeps the record for the next run.
            errors.append(f"{rid}: {e}")
            continue
        if why:
            forget.append((rid, f"cannot restore {_fmt_prior(prior)}: {why}; left as is"))
            continue
        args = _restore_args(rid, prior)
        restores.append((f"  - settings {_shown(args)} (restore {rid})", args, rid))
    return restores, forget, errors


def _fmt_prior(prior) -> str:
    if isinstance(prior, dict):
        return ", ".join(f"{src} {_fmt(v)}" for src, v in prior.items()) or "(not set)"
    return _fmt(prior)


def _forget_rows(forget: List[Tuple[str, str]]) -> List[str]:
    return [f"  ~ forget {rid} ({why})" for rid, why in forget if why != "already gone"]


def _settle(
    runner: Runner,
    records: Dict[str, Dict],
    restores: List[Tuple[str, List[str], str]],
    forget: List[Tuple[str, str]],
) -> bool:
    """Forget and restore. A failed restore fails this run and is forgotten with a
    warning, so a prior value settings cannot set again never fails every deploy."""
    for rid, why in forget:
        if why != "already gone":
            log(f"settingsctl: releasing {rid}: {why}", Color.YELLOW)
        records.pop(rid, None)
    success = True
    for row, args, rid in restores:
        prior = records.get(rid, {}).get("prior")
        if _run(runner, args) == 0:
            records.pop(rid, None)
            log(f"Restored: {rid} = {_fmt_prior(prior)}", Color.YELLOW)
            if rid == "defaultBrowser":
                log(
                    "settingsctl: macOS asks to confirm the browser change; if declined,"
                    " the browser stays as is and is no longer managed"
                )
        else:
            log(f"settingsctl: releasing {rid}: restore failed; left as is", Color.YELLOW)
            records.pop(rid, None)
            success = False
    return success


def _needs_cli_as_user(
    spec: Dict, record: Dict[str, List[str]], prev: Optional[Dict] = None
) -> bool:
    others = any(k in spec for k in USER_KEYS if k not in LIST_KEYS)
    return others or bool(record) or bool(prev) or any(spec.get(k) for k in LIST_KEYS)


# --------------------------------------------------------------------------
# Section entry points
# --------------------------------------------------------------------------


def has_work(raw, state: Optional[Dict] = None) -> bool:
    return (
        raw is not None
        or bool(recorded(state))
        or _inited(state)
        or _scaled(state)
        or bool(previous(state))
        or bool(_root_previous(state))
    )


def _root_previous(state: Optional[Dict]) -> Dict[str, Dict]:
    """Root's prior-value records, read from the user's state (never root's own)."""
    root = (state or {}).get(ROOT_KEY)
    return previous(root if isinstance(root, dict) else None)


def _hint_root_restores(spec: Dict, state: Optional[Dict]) -> None:
    """As the user without sudo: say when host keys that left config wait in root's
    records, since only `sudo tools deploy` restores or forgets them."""
    if privilege.UNDER_SUDO:
        return
    declared = _wanted(spec, ROOT_IDS)
    waiting = [rid for rid in _root_previous(state) if rid in ROOT_IDS and rid not in declared]
    if waiting:
        msg = f"{len(waiting)} removed system setting(s) wait in root's records"
        log(f"settingsctl: {msg} ({', '.join(waiting)}); {ROOT_HINT}", Color.YELLOW)


def has_root_work(raw, state: Optional[Dict] = None) -> bool:
    """Root keys declared or recorded (root's records in state), or a config that fails to
    parse (so the sudo phase stops)."""
    if previous(state):
        return True
    if raw is None:
        return False
    spec, errors = parse(raw)
    return bool(errors) or any(k in spec for k in ROOT_KEYS)


KEEP_CLI = "keep `settings` installed until its records are revoked or restored"


def _has_records(state: Optional[Dict]) -> bool:
    """Records that need `settings` to revoke or restore (appearanceInit needs none)."""
    return bool(recorded(state) or previous(state))


def _is_root() -> bool:
    return os.geteuid() == 0


def diff_settingsctl(
    raw,
    paths: Optional[Dict] = None,
    which: Callable = shutil.which,
    run: Optional[Callable] = None,
    root: Optional[bool] = None,
    executable: Callable[[str], bool] = _executable,
    state: Optional[Dict] = None,
    update: bool = False,
) -> List[str]:
    if sys.platform != "darwin":
        return []
    root = _is_root() if root is None else root
    spec, errors = parse(raw)
    if errors:
        return [f"  ! {err}" for err in errors]
    spec = _load_zone(spec)
    cli, looked = find_cli(spec, paths, root, which, executable)
    runner = Runner(cli, run or run_command, _env(root)) if cli else None
    has_root = any(k in spec for k in ROOT_KEYS)
    prev = previous(state)
    if not runner and _has_records(state):
        return [f"  ! `settings` not found (looked in {looked}); {KEEP_CLI}"]
    if root:
        if not has_root and not prev:
            return []
        if not runner:
            return [f"  ! `settings` not found (looked in {looked})"]
        todo, read_errors = plan_root(spec, runner)
        restores, forget, restore_errors = plan_restore(spec, runner, prev, ROOT_IDS)
        rows = [f"  ? {e}" for e in read_errors + restore_errors] + [row for row, _ in todo]
        return rows + [row for row, _, _ in restores] + _forget_rows(forget)
    rows: List[str] = []
    record = recorded(state)
    if _needs_cli_as_user(spec, record, prev) and not runner:
        rows.append(f"  ? `settings` not found (looked in {looked})")
    todo, read_errors = plan_user(
        spec, runner, record, _init_done(state), unconfirmed(state), state, update
    )
    rows += [f"  ? {e}" for e in read_errors] + [row for row, _ in todo]
    if runner and prev:
        restores, forget, restore_errors = plan_restore(spec, runner, prev, USER_IDS)
        rows += [f"  ? {e}" for e in restore_errors] + [row for row, _, _ in restores]
        rows += _forget_rows(forget)
    _hint_root_restores(spec, state)
    if has_root and not privilege.UNDER_SUDO:
        _hint_root_pending(spec, runner)
    return rows


def _hint_root_pending(spec: Dict, runner: Optional[Runner]) -> None:
    """As the user: count the root keys that differ from live state (they need sudo)."""
    if not runner:
        log(f"settingsctl: cannot check system settings, `settings` not found; {ROOT_HINT}")
        return
    pending, unreadable = plan_root(spec, runner)
    if pending:
        msg = f"{len(pending)} system setting(s) differ; {ROOT_HINT}"
        log(f"settingsctl: {msg}", Color.YELLOW)
    for err in unreadable:
        log(f"settingsctl: cannot check {err}; {ROOT_HINT}", Color.YELLOW)


def _run(runner: Runner, args: List[str]) -> int:
    rc, stdout, stderr = runner.call(*args)
    for line in stdout.splitlines():
        log(f"  {line}")
    for line in stderr.splitlines():
        log(f"  {line}", Color.YELLOW)
    if rc != 0:
        log(f"settingsctl: settings {' '.join(args[:2])} failed (exit {rc})", Color.RED)
    return rc


def _still_recorded(
    key: str,
    spec: Dict,
    doubtful: Dict[str, List[str]],
    results: List[Tuple[ListStep, bool]],
    runner: Runner,
) -> Tuple[List[str], List[str]]:
    """(names tools own for key after this run, those not confirmed granted). Owned are
    the targets plus dropped names whose revoke failed and the live list still shows
    (any Accessibility row, since its revoke deletes rows), or all of them when it
    cannot be read. After a failed step the targets the live list lacks are unconfirmed;
    when it cannot be read, the targets of failed applies and earlier unconfirmed ones
    no apply confirmed."""
    target = set(_names(key, spec.get(key) or []))
    steps = [(step, ok) for step, ok in results if step.key == key]
    if all(ok for _step, ok in steps):
        return sorted(target), []
    unrevoked = {name for step, ok in steps if not ok for name in step.revoke}
    read = _read(key, runner)
    if read is not None:
        live, present = read
        return sorted(target | (unrevoked & present)), sorted(target - live)
    owned = target | unrevoked
    failed = {name for step, ok in steps if not ok for name in step.grant}
    applied = {name for step, ok in steps if ok for name in step.grant}
    earlier = set(doubtful.get(key) or []) - applied
    return sorted(owned), sorted((failed | earlier) & target)


def _store(
    state: Optional[Dict],
    lists: Optional[Dict[str, Tuple[List[str], List[str]]]],
    inited: bool,
    scaled: bool = False,
) -> None:
    """Write the `settingsctl` record; lists None keeps the recorded lists."""
    if state is None:
        return
    section = state.get("settingsctl")
    section = section if isinstance(section, dict) else {}
    if lists is not None:
        doubtful = {}
        for key in LIST_KEYS:
            owned, unsure = lists.get(key) or ([], [])
            if owned:
                section[key] = owned
            else:
                section.pop(key, None)
            if unsure:
                doubtful[key] = unsure
        if doubtful:
            section["unconfirmed"] = doubtful
        else:
            section.pop("unconfirmed", None)
    for key, done in (("appearanceInit", inited), ("scalingInit", scaled)):
        if done:
            section[key] = True
        else:
            section.pop(key, None)
    if section:
        state["settingsctl"] = section
    else:
        state.pop("settingsctl", None)


def install_settingsctl(
    raw,
    paths: Optional[Dict] = None,
    which: Callable = shutil.which,
    run: Optional[Callable] = None,
    root: Optional[bool] = None,
    executable: Callable[[str], bool] = _executable,
    state: Optional[Dict] = None,
    update: bool = False,
) -> bool:
    if sys.platform != "darwin":
        log("settingsctl: skipping, not macOS", Color.YELLOW)
        return True
    root = _is_root() if root is None else root
    spec, errors = parse(raw)
    for err in errors:
        log(f"settingsctl: {err}", Color.RED)
    if errors:
        return False
    spec = _load_zone(spec)
    has_root = any(k in spec for k in ROOT_KEYS)
    prev = previous(state)
    if root and not has_root and not prev:
        return True
    record = {} if root else recorded(state)
    inited = bool(spec.get("appearanceInit")) and _init_done(state)
    scaled = bool(spec.get("scalingInit")) and _scaled(state)
    cli, looked = find_cli(spec, paths, root, which, executable)
    if not root:
        if has_root and not privilege.UNDER_SUDO:
            _hint_root_pending(spec, Runner(cli, run or run_command, _env(root)) if cli else None)
        _hint_root_restores(spec, state)
        if not _needs_cli_as_user(spec, record, prev):
            _store(state, None, inited, scaled)
            return True
    if not cli:
        hint = f"; {KEEP_CLI}" if _has_records(state) else ""
        log(f"settingsctl: `settings` not found (looked in {looked}){hint}", Color.RED)
        return False
    runner = Runner(cli, run or run_command, _env(root))
    if root:
        priors: Dict = {}
        held: set = set()
        todo, read_errors = plan_root(spec, runner, priors, held)
        restores, forget, restore_errors = plan_restore(spec, runner, prev, ROOT_IDS)
        read_errors += restore_errors
        for err in read_errors:
            log(f"settingsctl: {err}", Color.RED)
        wanted = _wanted(spec, ROOT_IDS)
        _remember(prev, wanted, priors, held)
        _store_previous(state, prev)
        success = _apply_sets(runner, todo, prev, wanted, priors)
        success = _settle(runner, prev, restores, forget) and success
        _store_previous(state, prev)
        return success and not read_errors
    doubtful = unconfirmed(state)
    plan, list_errors = plan_lists(spec, runner, record, doubtful)
    priors = {}
    held = set()
    todo, other_errors = plan_other(spec, runner, inited, priors, held, state, update)
    scaled = scaled or "scalingInit" in held
    restores, forget, restore_errors = plan_restore(spec, runner, prev, USER_IDS)
    read_errors = list_errors + other_errors + restore_errors
    wanted = _wanted(spec, USER_IDS)
    _remember(prev, wanted, priors, held)
    if "defaultBrowser" in held and "defaultBrowser" in prev:
        prev["defaultBrowser"][NAMED] = True
    _store_previous(state, prev)
    for err in read_errors:
        log(f"settingsctl: {err}", Color.RED)
    results: List[Tuple[ListStep, bool]] = []
    failed: List[List[str]] = []
    no_access = False
    for step in plan:
        if step.after is not None and step.after in failed:
            log(f"settingsctl: skipping settings {_shown(step.args)}: its add failed", Color.YELLOW)
            ok = False
        elif no_access and step.key in PANE:
            log(
                f"settingsctl: skipping settings {_shown(step.args)}: no Accessibility",
                Color.YELLOW,
            )
            ok = False
        else:
            rc = _run(runner, step.args)
            ok = rc == 0
            no_access = no_access or (rc == NO_ACCESS_EXIT and step.key in PANE)
        results.append((step, ok))
        if not ok:
            failed.append(step.args)
    success = all(ok for _step, ok in results)
    for row, args in todo:
        ok = _run(runner, args) == 0
        success = ok and success
        if args == APPEARANCE_INIT and ok:
            inited = True
        # Recorded only when a status read confirms it (an old `settings` exits 0 on
        # failure); an unknown status after a run keeps the record as it was.
        if args == EVERY_RUN["scalingInit"]:
            after = _scaling_pending(runner) if ok else True
            if after is not None:
                scaled = after is False
        if args[0] == "defaultbrowser" and "defaultBrowser" in prev:
            entry = prev["defaultBrowser"]
            if ok:
                entry["written"] = wanted["defaultBrowser"]
                entry.pop(NAMED, None)
            elif entry.get("written") == wanted["defaultBrowser"]:
                # A failed set must not leave a record that later skips it.
                entry.pop("written", None)
                entry.pop(NAMED, None)
    success = _settle(runner, prev, restores, forget) and success
    if state is not None:
        lists = {key: _still_recorded(key, spec, doubtful, results, runner) for key in LIST_KEYS}
        _store(state, lists, inited, scaled)
        _store_previous(state, prev)
    return success and not read_errors
