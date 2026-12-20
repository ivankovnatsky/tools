"""Arch Linux packages from the official repositories, installed with pacman.

Config shape::

    pacman:
      packages:
        - base-devel
        - neovim
      protected:          # never removed or demoted; names or globs
        - linux
        - openssh

Root only (`sudo tools deploy`); as the user, `deploy` and `diff` print a note.

- A plain deploy installs missing packages with `pacman -S --needed` from the
  sync databases as they are; it never refreshes them (`-Sy` alone is a
  partial upgrade, unsupported on Arch). It refuses to install while `pacman
  -Qu` lists upgrades not marked `[ignored]`: the databases are newer than the
  system, so installing would be a partial upgrade.
- `deploy --update --scope pacman` runs `pacman -Syu`, then installs.
- A repository in /etc/pacman.conf without a sync database (a new `[multilib]`)
  can only be fetched by a full upgrade. Deploy warns and asks before running
  `pacman -Syu`; `--update` pre-confirms, `--approve` does not. Declined, or
  without a terminal, it installs nothing and the section fails: while a
  database is missing, `-Qu` and `-S` fail.
- A listed package installed as a dependency is marked explicit (`-D
  --asexplicit`); a listed package already explicit is left as is and never
  recorded, so tools never removes it.
- Removal touches only what tools recorded: a package it marked goes back to
  a dependency; a package it installed is removed with `-Rs` unless another
  installed package requires or optionally needs it, in which case it stays
  as a plain dependency and is forgotten. `-Rs` also takes the dependencies
  nothing else requires, even ones another package only optionally uses.
- A listed package that is installed from anywhere (AUR included) counts as
  present. A missing one must be in the sync databases: AUR packages go in the
  `aur` section.
- Packages matching the machine's `protected` names or globs are never
  removed or demoted: one that leaves config fails the deploy until it is
  listed again or dropped from `protected`, and a removal that would take one
  along is refused.
  tools has no built-in list: each machine lists its own boot and reach set.
- The aur section's names count as wanted (marked explicit, never removed), and
  aur records its builds here, so this removal step is the only one for both.
- IgnorePkg, IgnoreGroup and HoldPkg live in /etc/pacman.conf (a `files`
  entry); pacman applies them, and with `--noconfirm` a HoldPkg removal is
  refused.
"""

import fnmatch
import os
import pwd
import re
import sys
from typing import Callable, Dict, List, Optional, Set, Tuple

import click

from tools import privilege
from tools.log import Color, debug, log
from tools.util import run_command

PACMAN = "/usr/bin/pacman"
PACMAN_CONF = "/usr/bin/pacman-conf"
KEYS = ("packages", "protected")
ROOT_HINT = "run sudo tools deploy --scope pacman"
UPDATE_HINT = "run sudo tools deploy --update --scope pacman"
_NAME = re.compile(r"[a-z0-9@_+][a-z0-9@._+-]*")
_PATTERN = re.compile(r"[a-z0-9@_+*][a-z0-9@._+*-]*")
_NEEDED_BY = ("Required By", "Optional For")
_TRUST_ERRORS = ("signature", "keyring", "corrupted", "failed retrieving file", "PGP")


def protected(name: str, guard: Tuple[str, ...] = ()) -> bool:
    """True when `name` matches one of the machine's `protected` names or globs."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in guard)


def _list(raw: Dict, key: str, pattern: re.Pattern, what: str) -> Tuple[List[str], List[str]]:
    value = raw.get(key, [])
    if not isinstance(value, list):
        return [], [f"pacman.{key} must be a list, got {type(value).__name__}"]
    errors = [
        f"pacman.{key}: {v!r} is not {what}"
        for v in value
        if not isinstance(v, str) or not pattern.fullmatch(v) or not v.strip("*")
    ]
    return ([] if errors else list(dict.fromkeys(value))), errors


def parse(raw) -> Tuple[List[str], Tuple[str, ...], List[str]]:
    """Validate `pacman`. Returns (package names, protected patterns, errors); any
    error holds the section."""
    if raw is None:
        return [], (), []
    if not isinstance(raw, dict):
        return [], (), [f"pacman must be a mapping, got {type(raw).__name__}"]
    unknown = sorted(set(raw) - set(KEYS), key=str)
    if unknown:
        return [], (), [f"pacman: unknown keys {unknown} (expected {list(KEYS)})"]
    packages, errors = _list(raw, "packages", _NAME, "a package name")
    guard, guard_errors = _list(raw, "protected", _PATTERN, "a package name or glob")
    errors += guard_errors
    if errors:
        return [], (), errors
    return packages, tuple(guard), []


def _records(state: Optional[Dict]) -> Tuple[Set[str], Set[str]]:
    """(installed, marked): what tools installed, and what it turned explicit."""
    section = (state or {}).get("pacman")
    if not isinstance(section, dict):
        return set(), set()

    def names(key: str) -> Set[str]:
        value = section.get(key)
        return {n for n in value if isinstance(n, str)} if isinstance(value, list) else set()

    return names("installed"), names("marked")


def has_work(raw, state: Optional[Dict] = None) -> bool:
    installed, marked = _records(state)
    return raw is not None or bool(installed or marked)


class _Pacman:
    def __init__(self, run: Callable):
        self.run = run
        # Under sudo, act_as points HOME at the user's; scriptlets and hooks run as root.
        pw = pwd.getpwuid(os.geteuid())
        self.env = {
            **os.environ,
            "LC_ALL": "C",
            "HOME": pw.pw_dir,
            "USER": pw.pw_name,
            "LOGNAME": pw.pw_name,
        }

    def call(self, *args: str) -> Tuple[int, str, str]:
        return self.run([PACMAN, "--color", "never", *args], env=self.env)

    def lines(self, *args: str) -> List[str]:
        """Output lines of a query; a query that matches nothing (exit 1, no output) is
        empty. Raises RuntimeError on any other failure."""
        rc, out, err = self.call(*args)
        if rc == 1 and not out.strip() and not err.strip():
            return []
        if rc != 0:
            why = (err or out).strip() or f"exit {rc}"
            raise RuntimeError(f"pacman {' '.join(args)} failed: {why}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def conf(self, *args: str) -> List[str]:
        rc, out, err = self.run([PACMAN_CONF, *args], env=self.env)
        if rc != 0:
            why = (err or out).strip() or f"exit {rc}"
            raise RuntimeError(f"pacman-conf {' '.join(args)} failed: {why}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def new_repos(self) -> List[str]:
        """Repositories in pacman.conf that sync (Usage unset, All or Sync) and have no
        sync database yet."""
        repos = self.conf("--repo-list")
        if not repos:
            return []
        dbpath = (self.conf("DBPath") or ["/var/lib/pacman/"])[0]
        sync = os.path.join(dbpath, "sync")
        missing = [r for r in repos if not os.path.isfile(os.path.join(sync, f"{r}.db"))]
        return [r for r in missing if self._syncs(r)]

    def _syncs(self, repo: str) -> bool:
        usage = self.conf("--repo", repo, "Usage")
        return not usage or "All" in usage or "Sync" in usage

    def pending_upgrades(self) -> List[str]:
        """Installed packages older than the sync databases, minus ignored ones."""
        return [line.split()[0] for line in self.lines("-Qu") if not line.endswith("[ignored]")]

    def needed_by(self, names: List[str]) -> Dict[str, Set[str]]:
        """{name: packages that require or optionally need it}, from `pacman -Qi`."""
        if not names:
            return {}
        rc, out, err = self.call("-Qi", *names)
        if rc != 0:
            raise RuntimeError(f"pacman -Qi failed: {(err or out).strip() or f'exit {rc}'}")
        result: Dict[str, Set[str]] = {}
        name, field = None, None
        for line in out.splitlines():
            if not line.strip():
                field = None
                continue
            if not line[0].isspace():
                field, _, value = (part.strip() for part in line.partition(":"))
                if field == "Name":
                    name = value
                    result[name] = set()
            else:
                value = line.strip()
            if name and field in _NEEDED_BY and value != "None":
                result[name].update(value.split())
        missing = set(names) - set(result)
        if missing:
            raise RuntimeError(f"pacman -Qi printed nothing for {sorted(missing)}")
        return result


class _Plan:
    def __init__(self):
        self.errors: List[str] = []
        self.install: List[str] = []
        self.blocked: Optional[str] = None
        self.mark: List[str] = []
        self.restore: List[str] = []
        self.remove: List[str] = []
        self.keep: Dict[str, Set[str]] = {}
        self.later: List[str] = []
        self.forget: List[str] = []
        self.unsafe: List[str] = []

    def rows(self, update: bool = False, new_repos: Optional[List[str]] = None) -> List[str]:
        rows = ["  ~ upgrade every package (pacman -Syu)"] if update else []
        if new_repos:
            rows = [
                f"  ~ upgrade every package (pacman -Syu): new repository"
                f" {', '.join(new_repos)} has no sync database; deploy asks first"
                " (--update pre-confirms)"
            ]
        rows += [f"  ! {e}" for e in self.errors + self.unsafe]
        if self.blocked:
            rows.append(f"  ! {self.blocked}")
        rows += [f"  + install {n}" for n in self.install]
        rows += [f"  ~ mark {n} as explicitly installed" for n in self.mark]
        rows += [f"  ~ mark {n} as a dependency again" for n in self.restore]
        rows += [f"  - remove {n} (and dependencies nothing else requires)" for n in self.remove]
        rows += [
            f"  - remove {n} once the removal above takes along what needs it" for n in self.later
        ]
        rows += [
            f"  ~ keep {n} as a dependency (needed by {', '.join(sorted(by))})"
            for n, by in sorted(self.keep.items())
        ]
        rows += [f"  ~ forget {n} (no longer installed)" for n in self.forget]
        return rows


def _plan(
    spec: List[str],
    state: Optional[Dict],
    pm: _Pacman,
    update: bool,
    removals: bool = True,
    guard: Tuple[str, ...] = (),
    extra: Optional[List[str]] = (),
) -> _Plan:
    """What deploy changes; reads only. With ``update`` the sync databases are about to be
    refreshed, so missing packages are neither checked against them nor blocked.
    ``extra`` (the aur section's names) is wanted too but never installed here; None
    (aur config errors) holds removals."""
    p = _Plan()
    installed, marked = _records(state)
    present = set(pm.lines("-Qq"))
    explicit = set(pm.lines("-Qqe"))
    desired = set(spec) | set(extra or ())

    missing = [n for n in spec if n not in present]
    if missing and not update:
        known = set(pm.lines("-Slq"))
        unknown = [n for n in missing if n not in known]
        for n in unknown:
            p.errors.append(
                f"{n}: not in the sync databases (AUR packages go in the aur section; groups and"
                f" provided names are not package names; stale databases: {UPDATE_HINT})"
            )
        missing = [n for n in missing if n in known]
        pending = pm.pending_upgrades() if missing else []
        if pending:
            shown = ", ".join(pending[:5]) + (", ..." if len(pending) > 5 else "")
            p.blocked = (
                f"not installing {', '.join(missing)}: {len(pending)} package(s) have"
                f" upgrades pending in the sync databases ({shown}); installing now would"
                f" be a partial upgrade; {UPDATE_HINT}"
            )
            missing = []
    p.install = missing
    p.mark = sorted((desired & present) - explicit)

    restore = (marked - desired) & present
    leaving_all = (installed - desired) & present
    p.unsafe += [
        f"{n} left config but is protected: list it again, or drop it from"
        " pacman.protected to let tools remove it; not removing anything"
        for n in sorted(n for n in restore | leaving_all if protected(n, guard))
    ]
    if extra is None:
        p.unsafe.append("aur config has errors; not removing anything")
    if not removals or extra is None:
        return p
    p.restore = sorted(n for n in restore if not protected(n, guard))
    leaving = sorted(n for n in leaving_all if not protected(n, guard))
    p.forget = sorted(((installed | marked) - desired) - present)
    needed = pm.needed_by(leaving)
    removable = set(leaving)
    changed = True
    while changed:
        changed = False
        for n in sorted(removable):
            if needed[n] - removable:
                removable.discard(n)
                changed = True
    p.remove = sorted(removable)
    taken: Set[str] = set()
    if p.remove:
        try:
            # --noconfirm: the HoldPkg question comes before --print is honored.
            taken = set(pm.lines("-Rsp", "--noconfirm", "--print-format", "%n", *p.remove))
        except RuntimeError as e:
            p.unsafe.append(f"{e}; not removing anything")
        hit = sorted(n for n in taken if protected(n, guard))
        if hit:
            p.unsafe.append(
                f"removing {', '.join(p.remove)} would also remove protected"
                f" {', '.join(hit)}; not removing anything"
            )
    # Deploy plans again after each removal; show what that next round frees.
    later = set(leaving) - removable
    changed = True
    while changed:
        changed = False
        for n in sorted(later):
            if needed[n] - removable - taken - later:
                later.discard(n)
                changed = True
    p.later = sorted(later)
    p.keep = {n: needed[n] - removable for n in leaving if n not in removable | later}
    return p


def _is_root() -> bool:
    return os.geteuid() == 0


def _host() -> str:
    """The section's host kind: darwin (ignored), missing (no pacman) or arch."""
    if sys.platform == "darwin":
        return "darwin"
    return "arch" if os.path.exists(PACMAN) else "missing"


def _rows(
    spec: List[str],
    state: Optional[Dict],
    pm: _Pacman,
    update: bool,
    guard: Tuple[str, ...],
    listed: bool = True,
    extra: Optional[List[str]] = (),
) -> List[str]:
    """The diff; a new repository shows the full upgrade deploy will ask for, unless the
    section left config (``listed`` False) and only removes."""
    repos = pm.new_repos() if listed and not update else []
    p = _plan(spec, state, pm, update or bool(repos), guard=guard, extra=extra)
    return p.rows(update, repos)


def _note_as_user(
    spec: List[str],
    state: Optional[Dict],
    pm: _Pacman,
    update: bool,
    guard: Tuple[str, ...],
    listed: bool = True,
    extra: Optional[List[str]] = (),
) -> None:
    if privilege.UNDER_SUDO:
        return
    try:
        rows = _rows(spec, state, pm, update, guard, listed, extra)
    except RuntimeError as e:
        log(f"pacman: {e}", Color.YELLOW)
        return
    if rows:
        log(f"pacman: {len(rows)} change(s); {UPDATE_HINT if update else ROOT_HINT}", Color.YELLOW)


def diff_pacman(
    raw,
    state: Optional[Dict] = None,
    update: bool = False,
    root: Optional[bool] = None,
    run: Optional[Callable] = None,
    aur: Optional[List[str]] = (),
) -> List[str]:
    """``aur``: the aur section's package names, wanted here too (see `_plan`)."""
    if not has_work(raw, state) or (root is False and privilege.UNDER_SUDO):
        return []
    # A dropped section only removes: no -Syu.
    update = update and raw is not None
    host = _host()
    if host == "darwin":
        return []
    spec, guard, errors = parse(raw)
    if errors:
        return [f"  ! {e}" for e in errors]
    if host == "missing":
        return [f"  ? pacman not found at {PACMAN}"]
    pm = _Pacman(run or run_command)
    root = _is_root() if root is None else root
    if not root:
        _note_as_user(spec, state, pm, update, guard, raw is not None, aur)
        return []
    try:
        return _rows(spec, state, pm, update, guard, raw is not None, aur)
    except RuntimeError as e:
        return [f"  ! {e}"]


def _confirm_upgrade(repos: List[str]) -> bool:
    """Ask before the full upgrade a new repository needs; False without a terminal."""
    names = ", ".join(repos)
    if not sys.stdin.isatty():
        _skip_installs(names)
        return False
    log(
        f"pacman: new repository {names} in /etc/pacman.conf has no sync database.\n"
        "  Fetching it takes a full system upgrade (pacman -Syu): every installed package\n"
        "  is upgraded now, kernel included. Arch has no refresh-only way (-Sy alone is a\n"
        "  partial upgrade and can break the system).\n"
        "  Answer anything but 'yes' to skip it, and with it every pacman install\n"
        "  this run: pacman installs nothing while a database is missing.",
        Color.YELLOW,
    )
    answer = click.prompt("Type 'yes' to run a full system upgrade", default="no")
    if answer != "yes":
        _skip_installs(names)
        return False
    return True


def _skip_installs(names: str) -> None:
    log(
        f"pacman: new repository {names} needs a full upgrade first; not installing; run"
        f" sudo tools deploy again in a terminal and answer yes, or {UPDATE_HINT}",
        Color.RED,
    )


def _ok(pm: _Pacman, what: str, *args: str, who: str = "pacman") -> bool:
    log(f"{who}: {what}", Color.BLUE)
    rc, out, err = pm.call(*args)
    if rc != 0:
        why = (err or out).strip() or f"exit {rc}"
        log(f"{who}: {what} failed: {why}", Color.RED)
        if any(k in why for k in _TRUST_ERRORS):
            log(
                f"{who}: keyring or mirror problem; fix it by hand (archlinux-keyring, mirrorlist)."
                " tools never forces (no --overwrite, no -dd, no SigLevel change)",
                Color.YELLOW,
            )
        return False
    # A failed post-transaction hook (e.g. mkinitcpio) still exits 0.
    errors = False
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        if line.startswith("error:"):
            log(f"{who}: {line}", Color.RED)
            errors = True
        elif line.startswith("warning:"):
            log(f"{who}: {line}", Color.YELLOW)
    return not errors


def _save(state: Dict, installed: Set[str], marked: Set[str]) -> None:
    if installed or marked:
        state["pacman"] = {"installed": sorted(installed), "marked": sorted(marked)}
    else:
        state.pop("pacman", None)


INSTALL, REMOVE = "install", "remove"


def install_pacman(
    raw,
    state: Optional[Dict],
    update: bool = False,
    root: Optional[bool] = None,
    run: Optional[Callable] = None,
    phase: Optional[str] = None,
    aur: Optional[List[str]] = (),
) -> bool:
    """``phase`` INSTALL upgrades (with ``update``), marks and installs; REMOVE demotes and
    removes; None does both. ``aur``: the aur section's names, wanted here too."""
    if not has_work(raw, state) or (root is False and privilege.UNDER_SUDO):
        return True
    update = update and raw is not None
    host = _host()
    if host != "arch":
        if host == "missing":
            log(f"pacman: not found at {PACMAN}, skipping", Color.YELLOW)
        return True
    spec, guard, errors = parse(raw)
    for e in errors:
        log(e, Color.RED)
    if errors:
        return False
    pm = _Pacman(run or run_command)
    root = _is_root() if root is None else root
    if not root or state is None:
        _note_as_user(spec, state, pm, update, guard, raw is not None, aur)
        return True
    installed, marked = _records(state)
    try:
        if phase != REMOVE and not update and raw is not None:
            repos = pm.new_repos()
            if repos:
                if not _confirm_upgrade(repos):
                    return False
                update = True
        if phase != REMOVE and not _install(spec, state, pm, update, installed, marked, aur):
            return False
        if phase != INSTALL:
            return _remove(spec, state, pm, installed, marked, guard, aur)
        return True
    except RuntimeError as e:
        log(f"pacman: {e}", Color.RED)
        return False
    finally:
        _save(state, installed, marked)


def _install(
    spec: List[str],
    state: Dict,
    pm: _Pacman,
    update: bool,
    installed: Set[str],
    marked: Set[str],
    extra: Optional[List[str]] = (),
) -> bool:
    """Upgrade, mark and install; False when removals must not follow."""
    if update and not _ok(pm, "upgrading every package (-Syu)", "-Syu", "--noconfirm"):
        # The wiki: finish a failed -Syu before any other package operation.
        return False
    p = _plan(spec, state, pm, update=False, removals=False, extra=extra)
    for e in p.errors + ([p.blocked] if p.blocked else []):
        log(f"pacman: {e}", Color.RED)
    if p.mark:
        if not _ok(pm, f"marking {', '.join(p.mark)} explicit", "-D", "--asexplicit", *p.mark):
            # Unmarked, a listed dependency could go with a removal's -Rs. pacman sets
            # reasons per target without rollback, so record the ones it did mark.
            marked |= (set(p.mark) & set(pm.lines("-Qqe"))) - installed
            return False
        marked |= set(p.mark) - installed
    if p.install:
        ok = _ok(
            pm, f"installing {', '.join(p.install)}", "-S", "--needed", "--noconfirm", *p.install
        )
        installed |= set(p.install) if ok else set(p.install) & set(pm.lines("-Qq"))
        marked -= installed
        if not ok:
            log(f"pacman: if the mirror no longer has a package file, {UPDATE_HINT}", Color.YELLOW)
            return False
    if not (p.install or p.mark):
        debug("pacman: nothing to install", Color.BLUE)
    return not p.errors and not p.blocked


def _remove(
    spec: List[str],
    state: Dict,
    pm: _Pacman,
    installed: Set[str],
    marked: Set[str],
    guard: Tuple[str, ...] = (),
    extra: Optional[List[str]] = (),
) -> bool:
    """Demote and remove what left config, planned after installs changed the graph and
    again after each removal, which can free packages kept only for what it removed."""
    while True:
        tracked = {"pacman": {"installed": sorted(installed), "marked": sorted(marked)}}
        p = _plan(spec, tracked, pm, True, guard=guard, extra=extra)
        installed -= set(p.forget)
        marked -= set(p.forget)
        if p.unsafe:
            for e in p.unsafe:
                log(f"pacman: {e}", Color.RED)
            return False
        if p.mark:
            # Still unmarked (e.g. --scope narrowed installs away): -Rs could take them.
            log(f"pacman: {', '.join(p.mark)} not explicit yet; not removing anything", Color.RED)
            return False
        if p.install:
            # Config read again for this phase may list packages the install phase never saw.
            log(
                f"pacman: {', '.join(p.install)} not installed yet; not removing anything",
                Color.RED,
            )
            return False
        if not p.remove:
            break
        if not _ok(pm, f"removing {', '.join(p.remove)}", "-Rs", "--noconfirm", *p.remove):
            # Kept packages are demoted only after removals, so they stay explicit and
            # tracked here; what -Rs left installed stays tracked for a retry.
            installed -= set(p.remove) - set(pm.lines("-Qq"))
            return False
        installed -= set(p.remove)
    # After -Rs, which would take these along while they are dependencies.
    demote = p.restore + sorted(p.keep)
    if not demote:
        return True
    if not _ok(pm, f"marking {', '.join(demote)} as dependencies", "-D", "--asdeps", *demote):
        return False
    marked -= set(p.restore)
    installed -= set(p.keep)
    for n in sorted(p.keep):
        log(f"pacman: {n} stays as a dependency of {', '.join(sorted(p.keep[n]))}", Color.YELLOW)
    return True
