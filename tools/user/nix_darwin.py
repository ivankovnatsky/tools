"""Take over a Mac from nix-darwin: opt-in removal of what it and home-manager left.

Config shape::

    nixDarwin:
      takeOver: true   # default false: nothing is read or changed

Under sudo: daemons in /Library/LaunchDaemons that run from /nix/store are
booted out and deleted (org.nixos.activate-system would re-activate
nix-darwin at boot). Each /etc symlink into /etc/static is replaced in one step
by its ``<path>.before-nix-darwin`` (file or symlink, saved by nix-darwin's
first activation), or deleted when there is none; then /etc/static
itself. As your user: agents in ~/Library/LaunchAgents that run from
/nix/store, so launchd jobs with the same labels can be created. Jobs tools
tracks in state are never touched; Determinate Nix's own daemons don't run
from /nix/store and are left alone.

App and font copies go too, each only at its known path and only while it holds
nothing but what nix made: as root, nix-darwin's /Applications/Nix Apps and
/Library/Fonts/Nix Fonts (deleted: root has no Trash); as your user,
home-manager's ~/Applications/Home Manager Apps, ~/Library/Fonts/HomeManager and
their store links (directories go to the Trash). An apps directory qualifies
when it holds only links into /nix/store or .app copies that keep the store's mtime or
(home-manager's only) whose name is in a *-home-manager-applications store env;
a fonts directory when every file in it has the store's mtime (1) or is a link into
/nix/store.

Runs before `files` (root) and `launchd` (user). Nothing is recorded in state:
once nothing is left, the section is a no-op. Darwin only.
"""

import os
import plistlib
import stat
import sys
from typing import Dict, Iterable, List, Optional, Set, Tuple
from xml.parsers.expat import ExpatError

from tools import fsutil
from tools.log import Color, log
from tools.util import run_command

KEYS = ("takeOver",)
ETC = "/etc"
STATIC = "/etc/static"
BEFORE = ".before-nix-darwin"
STORE = "/nix/store/"
LAUNCHCTL = "/bin/launchctl"
SHELLS = ("/bin/sh", "/bin/bash", "/bin/zsh")
WAIT_STORE = "/bin/wait4path /nix/store"
# nix-darwin's own Nix daemon (nix.enable): booting it out would stop Nix itself.
KEEP = frozenset({"org.nixos.nix-daemon"})
DAEMON_DIR = "/Library/LaunchDaemons"
AGENT_DIR = "~/Library/LaunchAgents"
# launchctl bootout: ESRCH (3) and 113 mean the job was not loaded.
_NOT_LOADED = (3, 113)

# (kind, path, detail): "job" (detail: label), "restore" (detail: backup), "remove",
# "leftover" (detail: what it is and how it goes)
Action = Tuple[str, str, Optional[str]]

# (path, who made it, shape): "apps" holds .app bundles, "fonts" a tree of fonts,
# "link" counts only as a symlink into /nix/store.
ROOT_LEFTOVERS = (
    ("/Applications/Nix Apps", "nix-darwin", "apps"),
    ("/Library/Fonts/Nix Fonts", "nix-darwin", "fonts"),
)
USER_LEFTOVERS = (
    ("~/Applications/Home Manager Apps", "home-manager", "apps"),
    ("~/Applications/Nix Apps", "nix-darwin", "link"),
    ("~/Library/Fonts/HomeManager", "home-manager", "fonts"),
    ("~/Library/Fonts/.home-manager-fonts-version", "home-manager", "link"),
)
STORE_DIR = "/nix/store"
APP_ENVS = ("-home-manager-applications",)
# Nix normalizes every store mtime to 1; rsync --archive copies keep it.
STORE_MTIME = 1
# Finder writes these into any directory it shows.
FINDER_FILES = frozenset({".DS_Store", ".localized"})


def parse(raw) -> Tuple[bool, List[str]]:
    """(takeOver, errors)."""
    if raw is None:
        return False, []
    if not isinstance(raw, dict):
        return False, [f"nixDarwin must be a mapping, got {type(raw).__name__}"]
    unknown = sorted(set(raw) - set(KEYS), key=str)
    if unknown:
        return False, [f"nixDarwin: unknown keys {unknown}"]
    take = raw.get("takeOver", False)
    if not isinstance(take, bool):
        return False, [f"nixDarwin.takeOver must be a bool, got {type(take).__name__}"]
    return take, []


def has_work(raw) -> bool:
    return raw is not None


def _static_target(target: str, static: str) -> bool:
    return target == static or target.startswith(static + "/")


def etc_links(etc: str = ETC, static: str = STATIC) -> List[str]:
    """Symlinks under ``etc`` (not /etc/static itself) that point into ``static``."""
    real = os.path.realpath(etc)  # /etc is a symlink to /private/etc
    skip = os.path.join(real, "static")
    found = []
    for dirpath, dirnames, filenames in os.walk(real):
        # os.walk lists symlinks to directories in dirnames and does not follow them.
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if path == skip or not os.path.islink(path):
                continue
            try:
                target = os.readlink(path)
            except OSError:
                continue
            if _static_target(target, static):
                found.append(etc + path[len(real) :])
    return sorted(found)


def _runs_from_store(plist: Dict) -> bool:
    """The job's executable is in /nix/store, or it is nix-darwin's shell wrapper
    (`/bin/sh -c "/bin/wait4path /nix/store && exec ..."`). A store path that is
    only a data argument does not count."""
    args = plist.get("ProgramArguments")
    args = args if isinstance(args, list) else []
    program = plist.get("Program") or (args[0] if args else None)
    if isinstance(program, str) and program.startswith(STORE):
        return True
    return (
        program in SHELLS
        and len(args) >= 3
        and args[1] == "-c"
        and isinstance(args[2], str)
        and args[2].lstrip().startswith(WAIT_STORE)
    )


def nix_jobs(directory: str, owned: Iterable[str] = ()) -> List[Tuple[str, str]]:
    """(plist path, label) of jobs in ``directory`` that run from /nix/store."""
    owned = set(owned)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    jobs = []
    for name in names:
        if not name.endswith(".plist"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "rb") as f:
                plist = plistlib.load(f)
        except (OSError, plistlib.InvalidFileException, ValueError, ExpatError, OverflowError):
            continue
        label = plist.get("Label") if isinstance(plist, dict) else None
        if (
            isinstance(label, str)
            and label not in owned
            and label not in KEEP
            and _runs_from_store(plist)
        ):
            jobs.append((path, label))
    return jobs


def _store_link(path: str) -> bool:
    try:
        return os.readlink(path).startswith(STORE)
    except OSError:
        return False


def _store_bundles(store: str) -> Set[str]:
    """Names of the .app bundles in home-manager's store apps envs
    (``*-home-manager-applications``) not yet garbage-collected."""
    names: Set[str] = set()
    try:
        entries = os.listdir(store)
    except OSError:
        return names
    for entry in entries:
        if entry.endswith(APP_ENVS):
            try:
                names.update(os.listdir(os.path.join(store, entry, "Applications")))
            except OSError:
                continue
    return names


def _store_mtime(path: str) -> bool:
    try:
        return os.lstat(path).st_mtime == STORE_MTIME
    except OSError:
        return False


def _apps_dir(path: str, store: Optional[str] = STORE_DIR) -> bool:
    """Every top entry is a link into /nix/store or a nix-made .app copy: it keeps the
    store's mtime (nix-darwin's rsync --archive), or, with ``store`` given, a bundle of
    that name is in a store apps env (home-manager's copyApps does not keep mtimes)."""
    known: Optional[Set[str]] = None
    for name in os.listdir(path):
        entry = os.path.join(path, name)
        if name in FINDER_FILES or _store_link(entry):
            continue
        if os.path.islink(entry) or not (name.endswith(".app") and os.path.isdir(entry)):
            return False
        if _store_mtime(entry) or _store_mtime(os.path.join(entry, "Contents", "Info.plist")):
            continue
        if store is None:
            return False
        if known is None:
            known = _store_bundles(store)
        if name not in known:
            return False
    return True


def _fonts_dir(path: str) -> bool:
    """Every file below has the store's mtime or is a link into /nix/store."""
    unreadable: List[OSError] = []
    for dirpath, dirnames, filenames in os.walk(path, onerror=unreadable.append):
        # os.walk lists symlinks to directories in dirnames and does not follow them.
        for name in dirnames + filenames:
            entry = os.path.join(dirpath, name)
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                if not _store_link(entry):
                    return False
            elif stat.S_ISREG(st.st_mode):
                if name not in FINDER_FILES and st.st_mtime != STORE_MTIME:
                    return False
            elif not stat.S_ISDIR(st.st_mode):
                return False
    return not unreadable


def _leftover(
    path: str, owner: str, shape: str, root: bool, store: str = STORE_DIR
) -> Optional[str]:
    """Row detail when ``path`` is a nix-made leftover, else None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return f"{owner} link into /nix/store, delete" if _store_link(path) else None
    if shape == "link" or not stat.S_ISDIR(st.st_mode):
        return None
    try:
        # nix-darwin's copies keep the store mtime; only home-manager's need the name lookup.
        by_name = None if owner == "nix-darwin" else store
        made = _apps_dir(path, by_name) if shape == "apps" else _fonts_dir(path)
    except OSError:
        made = False
    if not made:
        log(f"nixDarwin: leaving {path}: it holds more than {owner} copied", Color.YELLOW)
        return None
    return f"{owner} {shape} copied from /nix/store, {'delete' if root else 'move to Trash'}"


def leftovers(root: bool, paths=None, store: str = STORE_DIR) -> List[Action]:
    paths = paths if paths is not None else (ROOT_LEFTOVERS if root else USER_LEFTOVERS)
    actions: List[Action] = []
    for path, owner, shape in paths:
        path = os.path.expanduser(path)
        detail = _leftover(path, owner, shape, root, store)
        if detail:
            actions.append(("leftover", path, detail))
    return actions


def _owned(state: Optional[Dict]) -> Set[str]:
    services = ((state or {}).get("launchd") or {}).get("services") or {}
    return set(services) if isinstance(services, dict) else set()


def plan(
    root: bool,
    state: Optional[Dict] = None,
    etc: str = ETC,
    static: str = STATIC,
    daemons: str = DAEMON_DIR,
    agents: str = AGENT_DIR,
    leftover_paths=None,
    store: str = STORE_DIR,
) -> List[Action]:
    jobs_dir = daemons if root else os.path.expanduser(agents)
    actions: List[Action] = [("job", p, label) for p, label in nix_jobs(jobs_dir, _owned(state))]
    actions += leftovers(root, leftover_paths, store)
    if not root:
        return actions
    for link in etc_links(etc, static):
        backup = link + BEFORE
        if os.path.islink(backup) or os.path.isfile(backup):
            actions.append(("restore", link, backup))
        else:
            actions.append(("remove", link, None))
    static_link = os.path.join(etc, "static")
    if os.path.islink(static_link) and os.readlink(static_link).startswith(STORE):
        actions.append(("remove", static_link, None))
    return actions


def row(action: Action) -> str:
    kind, path, detail = action
    if kind == "job":
        return f"  - {detail}: boot out, delete {path} (runs from /nix/store)"
    if kind == "restore":
        return f"  ~ {path}: replace link into /etc/static with {detail}"
    if kind == "leftover":
        return f"  - {path}: {detail}"
    return f"  - {path}: nix-darwin link, delete"


def _target(label: str, root: bool) -> str:
    return f"system/{label}" if root else f"gui/{os.getuid()}/{label}"


def _do(action: Action, root: bool) -> Optional[str]:
    """None on success, else why it failed."""
    kind, path, detail = action
    try:
        if kind == "job":
            rc, out, err = run_command([LAUNCHCTL, "bootout", _target(detail, root)])
            if rc != 0 and rc not in _NOT_LOADED:
                return f"bootout {detail} failed ({rc}): {(err or out).strip()}"
            fsutil.remove_managed(path)
        elif kind == "restore":
            # Replaces the link in one step: on failure nothing has changed.
            os.rename(detail, path)
        elif kind == "leftover" and root and not os.path.islink(path):
            # Root has no Trash to move it to; it is a copy of store paths.
            fsutil.force_rmtree(path)
        else:
            fsutil.remove_managed(path)
    except OSError as e:
        return f"{path}: {e}"
    return None


def diff_nix_darwin(raw, state: Optional[Dict] = None, root: Optional[bool] = None) -> List[str]:
    if sys.platform != "darwin":
        return []
    take, errors = parse(raw)
    if errors:
        return [f"  ! {e}" for e in errors]
    if not take:
        return []
    root = os.geteuid() == 0 if root is None else root
    return [row(a) for a in plan(root, state)]


def install_nix_darwin(raw, state: Optional[Dict] = None, root: Optional[bool] = None) -> bool:
    if sys.platform != "darwin":
        return True
    take, errors = parse(raw)
    for e in errors:
        log(e, Color.RED)
    if errors or not take:
        return not errors
    root = os.geteuid() == 0 if root is None else root
    ok = True
    for action in plan(root, state):
        kind, path, _ = action
        if not ok and kind == "remove" and os.path.basename(path) == "static":
            # A link left in place still points into /etc/static: keep it working.
            log(f"nixDarwin: keeping {path}: earlier steps failed", Color.YELLOW)
            continue
        err = _do(action, root)
        if err:
            log(f"nixDarwin: {err}", Color.RED)
            ok = False
        else:
            log(f"nixDarwin: {row(action).strip()[2:]}", Color.GREEN)
    return ok
