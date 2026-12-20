"""Arch Linux packages built with makepkg, from the AUR or a PKGBUILD folder in the config.

Config shape::

    aur:
      packages:
        - zsa-zapp
        - name: immich-server
          pkgbase: immich        # split package: the AUR repo it is built from
        - name: foo
          pin: 4b667f1           # AUR git commit, only where an entry must not move
        - name: postgresql16
          path: machines/desktop/system/packages/aur/postgresql16   # from the config dir

Root only (`sudo tools deploy`), like pacman; ignored on macOS.

- Entries build one at a time in config order, each installed before the next
  builds, so an entry may depend on one listed before it.
- The invoking user (SUDO_USER) clones or fetches the AUR repo under
  ~/.cache/tools/aur and runs makepkg there (makepkg refuses root). Root installs
  the repo packages makepkg checks for (`depends`, `makedepends`) with `pacman -S
  --asdeps`, then the built packages with `pacman -U`.
- A plain deploy builds only entries not installed. `--update` fetches the AUR
  (or reads the folder's PKGBUILD) and rebuilds an entry whose version differs
  from the installed one; `-git` entries are always rebuilt.
- Nothing builds while `pacman -Qu` lists upgrades: installing repo dependencies
  then would be a partial upgrade.
- Records and cleanup are pacman's: what is built here is recorded as pacman
  installed it, and pacman's section counts these names as wanted, so its one
  removal step marks, demotes and removes for both. Exactly the packages pulled
  in for a build are removed after it (`pacman -Rn`), minus needed or protected ones.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from tools import privilege
from tools.log import Color, debug, log
from tools.user import pacman
from tools.util import run_command

GIT = "/usr/bin/git"
MAKEPKG = "/usr/bin/makepkg"
AUR_URL = "https://aur.archlinux.org"
KEYS = ("packages",)
ENTRY_KEYS = ("name", "pkgbase", "path", "pin")
ROOT_HINT = "run sudo tools deploy --scope aur"
UPDATE_HINT = "run sudo tools deploy --update --scope aur"
UP_TO_DATE = 3
_PIN = re.compile(r"[0-9a-f]{7,40}")
_LITERAL = r"^{}=(['\"]?)([A-Za-z0-9._+~]+)\1\s*$"


@dataclass
class Source:
    """One makepkg build: an AUR pkgbase or a PKGBUILD folder, and the listed packages
    it makes."""

    key: str
    names: List[str] = field(default_factory=list)
    pkgbase: Optional[str] = None
    path: Optional[str] = None
    rel: Optional[str] = None
    pin: Optional[str] = None

    @property
    def label(self) -> str:
        return self.rel if self.path else f"AUR {self.pkgbase}"

    @property
    def git(self) -> bool:
        return any(n.endswith("-git") for n in self.names + [self.pkgbase or ""])


class User(NamedTuple):
    """Runs a function as the invoking user (exit code back) and where its cache lives."""

    run_as: Callable[[Callable[[], int]], int]
    home: str
    stream: Callable


def parse(raw, config_dir: Optional[str] = None) -> Tuple[List[Source], List[str]]:
    """Validate `aur`. Returns (sources in config order, errors); any error holds the
    section. With ``config_dir``, each `path` must hold a PKGBUILD."""
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], [f"aur must be a mapping, got {type(raw).__name__}"]
    unknown = sorted(set(raw) - set(KEYS), key=str)
    if unknown:
        return [], [f"aur: unknown keys {unknown} (expected {list(KEYS)})"]
    packages = raw.get("packages", [])
    if not isinstance(packages, list):
        return [], [f"aur.packages must be a list, got {type(packages).__name__}"]
    sources: Dict[str, Source] = {}
    errors: List[str] = []
    for item in packages:
        entry = {"name": item} if isinstance(item, str) else item
        error = _entry_error(entry)
        if error:
            errors.append(f"aur.packages: {error}")
            continue
        name, path, pin = entry["name"], entry.get("path"), entry.get("pin")
        if any(name in s.names for s in sources.values()):
            errors.append(f"aur.packages: {name} is listed twice")
            continue
        if path:
            rel = os.path.normpath(path)
            key = "path-" + hashlib.sha256(rel.encode()).hexdigest()[:16]
            full = os.path.join(config_dir, rel) if config_dir else None
            if full and not os.path.isfile(os.path.join(full, "PKGBUILD")):
                errors.append(f"aur.packages: {name}: no PKGBUILD in {rel}")
                continue
            source = sources.setdefault(key, Source(key, path=full or rel, rel=rel))
        else:
            pkgbase = entry.get("pkgbase", name)
            key = f"aur-{pkgbase}"
            source = sources.setdefault(key, Source(key, pkgbase=pkgbase, pin=pin))
            if source.pin != pin:
                errors.append(f"aur.packages: {name}: pkgbase {pkgbase} has another pin")
                continue
        source.names.append(name)
    if errors:
        return [], errors
    return list(sources.values()), []


def _entry_error(entry) -> Optional[str]:
    if not isinstance(entry, dict):
        return f"{entry!r} is not a package name or mapping"
    unknown = sorted(set(entry) - set(ENTRY_KEYS), key=str)
    if unknown:
        return f"{entry!r}: unknown keys {unknown} (expected {list(ENTRY_KEYS)})"
    name = entry.get("name")
    if not isinstance(name, str) or not pacman._NAME.fullmatch(name):
        return f"{name!r} is not a package name"
    nulls = [k for k in ENTRY_KEYS if k in entry and entry[k] is None]
    if nulls:
        return f"{name}: {', '.join(nulls)} must not be null"
    pkgbase, path, pin = entry.get("pkgbase"), entry.get("path"), entry.get("pin")
    if pkgbase is not None and (
        not isinstance(pkgbase, str) or not pacman._NAME.fullmatch(pkgbase)
    ):
        return f"{name}: pkgbase {pkgbase!r} is not a package name"
    if pin is not None and (not isinstance(pin, str) or not _PIN.fullmatch(pin)):
        return f"{name}: pin {pin!r} is not a git commit (7-40 lowercase hex digits)"
    if path is not None:
        if not isinstance(path, str) or not path.strip():
            return f"{name}: path must be a non-empty string"
        if pkgbase is not None or pin is not None:
            return f"{name}: path takes no pkgbase or pin"
    return None


def names(config: Dict) -> Optional[List[str]]:
    """The listed package names, which pacman's cleanup keeps; None while the section is
    null (`aur:` with nothing under it) or has errors, which holds that cleanup."""
    if "aur" not in config:
        return []
    sources, errors = parse(config["aur"])
    return None if errors or config["aur"] is None else [n for s in sources for n in s.names]


def protected(config: Dict) -> Optional[Tuple[str, ...]]:
    """pacman's `protected` patterns; None while the pacman section has errors."""
    _, guard, errors = pacman.parse(config.get("pacman"))
    return None if errors else guard


def has_work(raw, state: Optional[Dict] = None) -> bool:
    return raw is not None


def _record(state: Dict, new: Set[str]) -> None:
    """Packages built and installed here are pacman's records: its cleanup removes them."""
    installed, marked = pacman._records(state)
    pacman._save(state, installed | new, marked - new)


def _mark(sources: List[Source], pm: pacman._Pacman, state: Dict) -> bool:
    """Mark listed entries installed as dependencies explicit, recorded as pacman records
    its marks, so pacman's cleanup holds without a pacman section too."""
    listed = {n for s in sources for n in s.names}
    mark = sorted((listed & set(pm.lines("-Qq"))) - set(pm.lines("-Qqe")))
    if not mark:
        return True
    ok = pacman._ok(
        pm, f"marking {', '.join(mark)} explicit", "-D", "--asexplicit", *mark, who="aur"
    )
    installed, marked = pacman._records(state)
    done = set(mark) if ok else set(mark) & set(pm.lines("-Qqe"))
    pacman._save(state, installed, marked | (done - installed))
    return ok


def _versions(pm: pacman._Pacman) -> Dict[str, str]:
    """{installed package: version}, from `pacman -Q`."""
    return dict(line.split()[:2] for line in pm.lines("-Q"))


def _wanted(source: Source, have: Dict[str, Optional[str]], update: bool, version: str) -> bool:
    if any(v is None for v in have.values()):
        return True
    return update and (source.git or any(v != version for v in have.values()))


def _version(pkgver: str, pkgrel: str, epoch: Optional[str]) -> str:
    version = f"{pkgver}-{pkgrel}"
    return f"{epoch}:{version}" if epoch and epoch != "0" else version


def srcinfo(text: str) -> Tuple[str, List[str]]:
    """(version, the dependencies makepkg checks) from `makepkg --printsrcinfo` output:
    the pkgbase block's depends and makedepends, this machine's arch included."""
    arch = os.uname().machine
    dep_keys = {f"{k}{a}" for k in ("depends", "makedepends") for a in ("", f"_{arch}")}
    fields: Dict[str, str] = {}
    deps: List[str] = []
    for line in text.splitlines():
        key, sep, value = line.strip().partition(" = ")
        if not sep:
            continue
        if key == "pkgname":
            break
        if key in ("pkgver", "pkgrel", "epoch"):
            fields.setdefault(key, value)
        elif key in dep_keys:
            deps.append(value)
    if "pkgver" not in fields or "pkgrel" not in fields:
        raise RuntimeError("makepkg --printsrcinfo printed no pkgver or pkgrel")
    return _version(fields["pkgver"], fields["pkgrel"], fields.get("epoch")), deps


def _local_version(path: str) -> Optional[str]:
    """The version a PKGBUILD folder builds, when its pkgver, pkgrel and epoch are literal."""
    try:
        with open(os.path.join(path, "PKGBUILD")) as f:
            text = f.read()
    except OSError:
        return None
    found = {}
    for key in ("pkgver", "pkgrel", "epoch"):
        match = re.search(_LITERAL.format(key), text, re.MULTILINE)
        found[key] = match.group(2) if match else None
    if not found["pkgver"] or not found["pkgrel"]:
        return None
    return _version(found["pkgver"], found["pkgrel"], found["epoch"])


def aur_versions(names: List[str]) -> Dict[str, str]:
    """{name: version} from the AUR RPC; names it does not know are left out."""
    query = urllib.parse.urlencode([("arg[]", n) for n in names])
    with urllib.request.urlopen(f"{AUR_URL}/rpc/v5/info?{query}", timeout=20) as response:
        data = json.load(response)
    return {r["Name"]: r["Version"] for r in data.get("results", [])}


def _drift(source: Source, name: str, have: str, aur: Dict[str, str]) -> Optional[str]:
    if source.git:
        return f"  ~ rebuild {name} (-git: every --update)"
    if source.pin:
        return f"  ~ {name}: rebuild at pin {source.pin} if its version is not {have}"
    want = _local_version(source.path) if source.path else aur.get(name)
    if want is None:
        return f"  ~ {name}: rebuild if its version is not {have} (version unknown)"
    return f"  ~ rebuild {name} {have} -> {want}" if want != have else None


def _rows(
    sources: List[Source],
    pm: pacman._Pacman,
    update: bool,
    lookup: Callable,
    marks: bool = True,
) -> List[str]:
    versions = _versions(pm)
    rows: List[str] = []
    aur: Dict[str, str] = {}
    asked = [
        n
        for s in sources
        if s.pkgbase and not s.pin and not s.git
        for n in s.names
        if n in versions
    ]
    if update and asked:
        try:
            aur = lookup(asked)
        except (OSError, ValueError) as e:
            rows.append(f"  ? AUR lookup failed: {e}")
    for s in sources:
        missing = [n for n in s.names if n not in versions]
        if missing:
            rows.append(f"  + build and install {', '.join(missing)} ({s.label})")
        if update:
            for n in s.names:
                row = n in versions and _drift(s, n, versions[n], aur)
                if row:
                    rows.append(row)
    if marks:
        listed = {n for s in sources for n in s.names}
        explicit = set(pm.lines("-Qqe"))
        rows += [
            f"  ~ mark {n} as explicitly installed"
            for n in sorted(listed & set(versions) - explicit)
        ]
    return rows


def _note_as_user(sources, pm, update, lookup, marks=True) -> None:
    if privilege.UNDER_SUDO:
        return
    try:
        rows = _rows(sources, pm, update, lookup, marks)
    except RuntimeError as e:
        log(f"aur: {e}", Color.YELLOW)
        return
    if rows:
        log(f"aur: {len(rows)} change(s); {UPDATE_HINT if update else ROOT_HINT}", Color.YELLOW)


def diff_aur(
    raw,
    state: Optional[Dict] = None,
    update: bool = False,
    root: Optional[bool] = None,
    run: Optional[Callable] = None,
    config_dir: Optional[str] = None,
    lookup: Optional[Callable] = None,
    marks: bool = True,
) -> List[str]:
    """``marks`` False: pacman's diff in the same run already shows the marks."""
    if raw is None or (root is False and privilege.UNDER_SUDO):
        return []
    host = pacman._host()
    if host == "darwin":
        return []
    sources, errors = parse(raw, config_dir)
    if errors:
        return [f"  ! {e}" for e in errors]
    if host == "missing":
        return [f"  ? pacman not found at {pacman.PACMAN}"]
    pm = pacman._Pacman(run or run_command)
    root = os.geteuid() == 0 if root is None else root
    if not root:
        _note_as_user(sources, pm, update, lookup or aur_versions, marks)
        return []
    try:
        return _rows(sources, pm, update, lookup or aur_versions, marks)
    except RuntimeError as e:
        return [f"  ! {e}"]


def _stream(cmd: List[str], cwd=None, env=None, stdout=None) -> int:
    """Run with output on the terminal (builds are long); the exit code."""
    try:
        return subprocess.run(
            cmd, cwd=cwd, env=env, stdout=stdout, stdin=subprocess.DEVNULL
        ).returncode
    except OSError as e:
        log(f"aur: {cmd[0]}: {e.strerror or e}", Color.RED)
        return 127


def _invoking_user() -> User:
    inv = privilege.invoker()
    return User(lambda fn: privilege.run_as_user(inv, fn), inv.home, _stream)


def _dir(home: str, kind: str, key: str = "") -> str:
    return os.path.join(home, ".cache", "tools", "aur", kind, key)


def _workdir(source: Source, home: str) -> str:
    return _dir(home, "work" if source.path else "git", source.key)


def _fetch(source: Source, user: User) -> int:
    """As the user: clone or fetch the AUR repo, then write `makepkg --printsrcinfo`."""
    run = user.stream
    if source.path:
        # A copy: makepkg writes in its start dir (a pkgver() rewrites the PKGBUILD).
        work = _workdir(source, user.home)
        if os.path.isdir(work):
            shutil.rmtree(work)
        shutil.copytree(source.path, work, symlinks=True)
    else:
        repo = _workdir(source, user.home)
        if os.path.isdir(os.path.join(repo, ".git")):
            rc = run([GIT, "-C", repo, "fetch", "--quiet", "origin"])
        else:
            os.makedirs(os.path.dirname(repo), exist_ok=True)
            rc = run([GIT, "clone", "--quiet", f"{AUR_URL}/{source.pkgbase}.git", repo])
        if rc == 0:
            target = source.pin or "origin/HEAD"
            rc = run([GIT, "-C", repo, "checkout", "--quiet", "--force", "--detach", target])
        if rc != 0:
            return rc
    info = _dir(user.home, "srcinfo", source.key)
    os.makedirs(os.path.dirname(info), exist_ok=True)
    with open(info, "w") as f:
        return run([MAKEPKG, "--printsrcinfo"], cwd=_workdir(source, user.home), stdout=f)


def _makepkg(source: Source, user: User) -> int:
    """As the user: build into a fresh package dir in the cache."""
    pkgdest = _dir(user.home, "pkg", source.key)
    if os.path.isdir(pkgdest):
        shutil.rmtree(pkgdest)
    env = {
        **os.environ,
        "BUILDDIR": _dir(user.home, "build"),
        "SRCDEST": _dir(user.home, "src", source.key),
        "PKGDEST": pkgdest,
    }
    for name in ("BUILDDIR", "SRCDEST", "PKGDEST"):
        os.makedirs(env[name], exist_ok=True)
    cmd = [MAKEPKG, "--cleanbuild", "--clean", "--nocheck", "--noconfirm"]
    return 0 if user.stream(cmd, cwd=_workdir(source, user.home), env=env) == 0 else 1


def _built(source: Source, home: str) -> Tuple[List[str], List[str]]:
    """(package files for the listed names, names makepkg built no file for)."""
    pkgdest = _dir(home, "pkg", source.key)
    files: Dict[str, str] = {}
    for f in sorted(os.listdir(pkgdest)) if os.path.isdir(pkgdest) else []:
        if ".pkg.tar" in f and not f.endswith(".sig"):
            files[f.rsplit("-", 3)[0]] = os.path.join(pkgdest, f)
    return [files[n] for n in source.names if n in files], [
        n for n in source.names if n not in files
    ]


def _unsatisfied(pm: pacman._Pacman, deps: List[str]) -> List[str]:
    """Dependencies no installed package satisfies (`pacman -T`)."""
    if not deps:
        return []
    rc, out, err = pm.call("-T", *deps)
    if rc not in (0, 127):
        raise RuntimeError(f"pacman -T failed: {(err or out).strip() or f'exit {rc}'}")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _build(
    source: Source, pm: pacman._Pacman, update: bool, user: User, state: Dict, guard
) -> bool:
    versions = _versions(pm)
    have = {n: versions.get(n) for n in source.names}
    names = ", ".join(source.names)
    log(f"aur: fetching {source.label}", Color.BLUE)
    if user.run_as(lambda: _fetch(source, user)) != 0:
        log(f"aur: fetching {source.label} failed", Color.RED)
        return False
    with open(_dir(user.home, "srcinfo", source.key)) as f:
        version, deps = srcinfo(f.read())
    if not _wanted(source, have, update, version):
        debug(f"aur: {names} {version} is up to date", Color.BLUE)
        return True
    missing = _unsatisfied(pm, deps)
    added: Set[str] = set()
    try:
        before = set(pm.lines("-Qq"))
        ok = not missing or pacman._ok(
            pm,
            f"installing build dependencies {', '.join(missing)} of {source.label}",
            "-S",
            "--needed",
            "--asdeps",
            "--noconfirm",
            *missing,
            who="aur",
        )
        # Taken now: what the user installs during a long build is not ours to remove.
        added = set(pm.lines("-Qq")) - before if missing else set()
        if not ok:
            log(f"aur: one from the AUR must be listed in aur before {names}", Color.YELLOW)
            return False
        log(f"aur: building {names} {version} ({source.label})", Color.BLUE)
        if user.run_as(lambda: _makepkg(source, user)) != 0:
            log(f"aur: building {source.label} failed", Color.RED)
            return False
        files, absent = _built(source, user.home)
        if absent:
            log(f"aur: {source.label} built no package {', '.join(absent)}", Color.RED)
            return False
        new = {n for n, v in have.items() if v is None}
        ok = pacman._ok(
            pm, f"installing {names}", "-U", "--needed", "--noconfirm", *files, who="aur"
        )
        _record(state, new if ok else new & set(pm.lines("-Qq")))
        return ok
    finally:
        _drop_build_deps(pm, added - set(pm.lines("-Qqe")), guard)


def _drop_build_deps(pm: pacman._Pacman, added: Set[str], guard) -> None:
    """Remove exactly what this build pulled in, minus what something else installed needs
    or `protected` names (all of it while that list is unknown); a failure only warns."""
    if guard is None or not added:
        return
    needed = pm.needed_by(sorted(added))
    unused = {n for n in added if not pacman.protected(n, guard)}
    changed = True
    while changed:
        changed = False
        for n in sorted(unused):
            if needed[n] - unused:
                unused.discard(n)
                changed = True
    unused = sorted(unused)
    if unused and not pacman._ok(
        pm,
        f"removing build dependencies {', '.join(unused)}",
        "-Rn",
        "--noconfirm",
        *unused,
        who="aur",
    ):
        log(f"aur: left {', '.join(unused)} installed as dependencies", Color.YELLOW)


def _install(
    sources: List[Source],
    pm: pacman._Pacman,
    update: bool,
    user: Optional[User],
    state: Dict,
    guard=(),
) -> bool:
    versions = _versions(pm)
    todo = [s for s in sources if update or any(n not in versions for n in s.names)]
    if not todo:
        debug("aur: nothing to build", Color.BLUE)
        return True
    pending = pm.pending_upgrades()
    if pending:
        shown = ", ".join(pending[:5]) + (", ..." if len(pending) > 5 else "")
        log(
            f"aur: not building: {len(pending)} package(s) have upgrades pending ({shown});"
            f" {pacman.UPDATE_HINT}",
            Color.RED,
        )
        return False
    user = user or _invoking_user()
    return all(_build(s, pm, update, user, state, guard) for s in todo)


def install_aur(
    raw,
    state: Optional[Dict],
    update: bool = False,
    root: Optional[bool] = None,
    run: Optional[Callable] = None,
    config_dir: Optional[str] = None,
    user: Optional[User] = None,
    lookup: Optional[Callable] = None,
    guard: Optional[Tuple[str, ...]] = (),
) -> bool:
    """``guard``: pacman's `protected` patterns, kept by the build dependency cleanup."""
    if raw is None or (root is False and privilege.UNDER_SUDO):
        return True
    host = pacman._host()
    if host != "arch":
        if host == "missing":
            log(f"aur: pacman not found at {pacman.PACMAN}, skipping", Color.YELLOW)
        return True
    sources, errors = parse(raw, config_dir)
    for e in errors:
        log(e, Color.RED)
    if errors:
        return False
    pm = pacman._Pacman(run or run_command)
    root = os.geteuid() == 0 if root is None else root
    if not root or state is None:
        _note_as_user(sources, pm, update, lookup or aur_versions)
        return True
    try:
        return _mark(sources, pm, state) and _install(sources, pm, update, user, state, guard)
    except (RuntimeError, OSError) as e:
        log(f"aur: {e}", Color.RED)
        return False
