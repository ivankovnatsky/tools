import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from tools import privilege
from tools.fsutil import (
    FORCE_REMOVED,
    RestoreSkipped,
    aside_refused,
    atomic_write,
    backup_path,
    canonical_path,
    earlier_backup,
    fingerprint,
    makedirs_secret,
    matches_fingerprint,
    parse_mode,
    removal_blocked,
    remove_managed,
    resolve_path,
    respell,
    restore_aside,
    same_file_as,
    same_identity,
    unmounted_volume,
    untracked_reason,
)
from tools.log import Color, debug, log
from tools.user import secrets_flow
from tools.util import (
    add_pending_hooks,
    format_diff_bytes,
    looks_like_secret,
    parse_on_change,
    pending_hooks,
    run_hooks,
    settle_hooks,
    sh_quote,
)


def _file_hash(path: str) -> Optional[str]:
    """sha256 of a regular file on disk, or None if it cannot be read. Anything
    else (a FIFO, a device) is never opened: reading it could block."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _tracked(target: str, record) -> bool:
    """Whether ``target`` is still the file ``record`` describes.

    Records without an inode predate identity tracking; for those the
    content hash stands in.
    """
    if not isinstance(record, dict):
        return False
    if "ino" in record:
        return same_identity(target, record)
    return bool(record.get("hash")) and _file_hash(target) == record["hash"]


def _record(target: str, file_hash: str) -> Dict:
    fp = fingerprint(target) or {}
    return {"hash": file_hash, **{k: fp[k] for k in ("dev", "ino") if k in fp}}


# Section move (secrets_flow.move_between_sections): every file-writing
# section defines these three.
def record_unmodified(target: str, record) -> bool:
    if not isinstance(record, dict):
        return False
    if record_secret(record):
        return matches_fingerprint(target, record)
    return bool(record.get("hash")) and _file_hash(target) == record["hash"]


def record_for(target: str, name: str, secret: bool) -> Dict:
    if secret:
        # No hash of a secret in state. Identity alone keeps the target
        # tracked; the missing hash makes the next deploy replace it, so
        # the old secret is moved aside and never shown in a diff. mtime
        # stands in for the hash when deciding whether it was edited.
        fp = fingerprint(target) or {}
        return {k: fp[k] for k in ("dev", "ino", "mtime_ns") if k in fp}
    return _record(target, _file_hash(target))


def record_secret(record) -> bool:
    # record_for leaves the hash out of secret records.
    return isinstance(record, dict) and not record.get("hash") and "mtime_ns" in record


def _removable(target: str, record) -> bool:
    """Only delete what still matches what we wrote."""
    record = record or {}
    if "ino" in record and not same_identity(target, record):
        return False
    stored_hash = record.get("hash")
    if not stored_hash and "mtime_ns" in record:
        return matches_fingerprint(target, record)
    return not stored_hash or _file_hash(target) == stored_hash


def _is_real_dir(path: str) -> bool:
    # normpath: with a trailing slash, islink follows the link.
    path = os.path.normpath(path)
    return os.path.isdir(path) and not os.path.islink(path)


def _dir_record(target: str) -> Dict:
    fp = fingerprint(target) or {}
    return {"dir": True, **{k: fp[k] for k in ("dev", "ino") if k in fp}}


def _released_dir(target: str, conflicts) -> bool:
    keys = getattr(conflicts, "release_dirs", None)
    return bool(keys) and canonical_path(os.path.abspath(os.path.expanduser(target))) in keys


def _same_dir(target: str, record) -> bool:
    """Whether ``target`` is the directory ``record`` was taken from.

    A directory's mtime moves with its entries, so unlike files a changed
    device number (APFS remount) is accepted on the inode alone.
    """
    if not isinstance(record, dict) or not record.get("dir") or "ino" not in record:
        return False
    fp = fingerprint(os.path.normpath(target))
    return _is_real_dir(target) and fp is not None and fp["ino"] == record["ino"]


def _dir_kept(target: str, record) -> Optional[str]:
    """Why a tracked directory no longer declared stays; None to remove it."""
    if not _same_dir(target, record):
        return "not the directory tools created"
    try:
        if os.listdir(target):
            return "not empty"
    except OSError as e:
        return f"unreadable ({e})"
    return None


def _ensure_dir(
    target: str,
    mode: Optional[int],
    record,
    private_root: Optional[str] = None,
    created_dirs: Optional[list] = None,
) -> Tuple[Optional[bool], Optional[Dict]]:
    """Create ``target`` (and parents) if missing, then apply ``mode``.

    Returns (result, record): result as in `_copy_file`; record is set only
    for a directory tools created, so removal never touches one it did not.
    Directories under ``private_root`` (the secretsDir) are made like sops'
    and appended to ``created_dirs``.
    """
    if os.path.lexists(target) and not _is_real_dir(target):
        log(f"files: {target} exists and is not a directory", Color.RED)
        return False, None
    tracked = _same_dir(target, record)
    result = None
    try:
        if not os.path.lexists(target):
            makedirs_secret(target, private_root, created_dirs)
            if mode is not None:
                os.chmod(target, mode)
            log(f"Created directory: {target}", Color.GREEN)
            return True, _dir_record(target)
        if mode is not None and stat.S_IMODE(os.lstat(target).st_mode) != mode:
            os.chmod(target, mode, follow_symlinks=False)
            log(f"Chmod: {target} -> {oct(mode)}", Color.GREEN)
            result = True
    except OSError as e:
        log(f"Failed to create {target}: {e}", Color.RED)
        return False, record if tracked else None
    return result, _dir_record(target) if tracked else None


SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__"}
SKIP_FILES = {".DS_Store", ".gitignore", ".gitkeep"}


class FilePlan(NamedTuple):
    # create | unchanged | chmod | update | replace | error
    action: str
    reason: str = ""  # replace: why tools did not write what is there; error: what failed
    existing: Optional[bytes] = None


def _replace(
    target: str, reason: str, existing: Optional[bytes] = None, backup: bool = False
) -> FilePlan:
    refused = aside_refused(target) if backup else None
    if refused:
        return FilePlan("error", refused)
    return FilePlan("replace", reason, existing)


def _uid(path: str) -> int:
    return os.lstat(path).st_uid


def plan_file(
    target: str,
    desired: bytes,
    desired_mode: int,
    record,
    owner: Optional[int] = None,
    backup: bool = False,
    once: bool = False,
) -> FilePlan:
    """What deploying ``desired`` to ``target`` does; shared by deploy and diff.

    With ``owner`` (0 for system entries), a file owned by anyone else is replaced
    whatever it holds: its owner could change it after any check.

    A file tools did not write, or that changed since, is overwritten; with
    ``backup`` it is moved aside first. With ``once``, an existing symlink or
    regular file is left alone (see `_once_adoptable`)."""
    if not os.path.lexists(target):
        return FilePlan("create")
    if os.path.islink(target):
        if once:
            return FilePlan("unchanged")
        return _replace(target, "a symlink", backup=backup)
    if not os.path.isfile(target):
        return FilePlan("error", f"{target} exists and is not a regular file")
    if once:
        return FilePlan("unchanged")
    try:
        with open(target, "rb") as f:
            existing = f.read()
    except OSError as e:
        return FilePlan("error", f"cannot read {target}: {e}")
    if owner is not None and _uid(target) != owner:
        return _replace(target, f"not owned by uid {owner}", existing, backup)
    if existing == desired:
        if stat.S_IMODE(os.lstat(target).st_mode) == desired_mode:
            return FilePlan("unchanged", existing=existing)
        return FilePlan("chmod", existing=existing)
    if not _tracked(target, record):
        return _replace(target, untracked_reason(target, record), existing, backup)
    if hashlib.sha256(existing).hexdigest() != record.get("hash"):
        return _replace(target, "modified since tools wrote it", existing, backup)
    return FilePlan("update", existing=existing)


def _once_adoptable(target: str, source_hash: str, owner: Optional[int]) -> bool:
    """Whether an existing ``once`` target counts as written by tools: a regular
    file (never a symlink), owned by ``owner`` when given, holding the source."""
    try:
        st = os.lstat(target)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or (owner is not None and st.st_uid != owner):
        return False
    return _file_hash(target) == source_hash


def _shows_diff(fp: FilePlan, record, backup: bool, target: str) -> bool:
    """Whether a write may show what it replaces: an update, or an overwrite of the
    file tools wrote (same identity, when recorded) that changed since. Content
    tools never wrote, and content moved aside, is never shown: it may hold
    hand-written secrets."""
    if fp.existing is None:
        return False
    if fp.action == "update":
        return True
    if fp.action != "replace" or backup or not isinstance(record, dict) or record.get("dir"):
        return False
    return "ino" not in record or same_identity(target, record)


def _secret_content(secrets: bool, record, desired: bytes, existing: Optional[bytes]) -> bool:
    """Whether a diff of ``existing`` against ``desired`` must stay hidden."""
    return (
        secrets
        or record_secret(record)
        or looks_like_secret(desired)
        or looks_like_secret(existing or b"")
    )


def _passes_check(check: str, target: str, desired: bytes) -> bool:
    """Run ``check`` via ``/bin/sh -c`` with every ``%s`` set to a private temp copy of
    the new content (same basename as target); True when it exits 0."""
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="tools-check-")
        path = os.path.join(tmpdir, os.path.basename(target))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(desired)
        command = check.replace("%s", sh_quote(path))
        log(f"files: check ({target}): {check}", Color.BLUE)
        code = subprocess.run(["/bin/sh", "-c", command]).returncode
    except OSError as e:
        log(f"files: check failed ({e}); not writing {target}: {check}", Color.RED)
        return False
    finally:
        # tools' own private temp dir (the copy and anything the check left), not a
        # managed file: deleted, not trashed.
        if tmpdir:
            try:
                shutil.rmtree(tmpdir)
            except OSError as e:
                log(f"files: could not remove {tmpdir}: {e}", Color.YELLOW)
    if code != 0:
        log(f"files: check failed (exit {code}); {target} left as is: {check}", Color.RED)
        return False
    return True


def _copy_file(
    source: str,
    target: str,
    mode: Optional[int],
    *,
    secrets: bool = False,
    record=None,
    owner: Optional[int] = None,
    backup: bool = False,
    once: bool = False,
    check: Optional[str] = None,
) -> Tuple[Optional[bool], str]:
    """Copy source to target atomically, applying mode if provided.

    ``owner``, ``backup`` and ``once``: see `plan_file`. ``check``: new content is written only
    when it passes (`_passes_check`); a failed check is an error and leaves the target.

    Returns (result, source_hash) where result is:
    True if written, False on error, None if up to date.

    A target tools did not write, or that changed since, is overwritten with
    its diff shown (moved aside first with ``backup``, never shown then).

    When ``secrets`` is true — or either side (incoming or existing)
    trips the ``looks_like_secret`` heuristic — the inline diff body is
    suppressed so credentials do not bleed into deploy/activation logs.
    Both sides are checked because a rotation that *removes* a secret
    from the file would otherwise leak the old value.
    """
    try:
        with open(source, "rb") as f:
            desired = f.read()
    except OSError as e:
        log(f"Failed to read source {source}: {e}", Color.RED)
        return False, ""

    source_hash = hashlib.sha256(desired).hexdigest()
    desired_mode = mode if mode is not None else stat.S_IMODE(os.stat(source).st_mode)
    fp = plan_file(target, desired, desired_mode, record, owner, backup, once)
    if check and fp.action in ("create", "update", "replace"):
        if not _passes_check(check, target, desired):
            return False, source_hash
    try:
        dirname = os.path.dirname(target)
        if fp.action == "create" and dirname:
            os.makedirs(dirname, exist_ok=True)
        if fp.action == "create":
            atomic_write(target, desired, desired_mode, exclusive=True)
            log(f"Created: {target}", Color.GREEN)
            return True, source_hash
    except FileExistsError:
        # Appeared since planning: judge it like any existing file.
        fp = plan_file(target, desired, desired_mode, record, owner, backup, once)
    except OSError as e:
        log(f"Failed to write {target}: {e}", Color.RED)
        return False, source_hash

    if fp.action == "unchanged":
        return None, source_hash
    if fp.action == "error":
        log(f"files: {fp.reason}", Color.RED)
        return False, source_hash
    if fp.action == "chmod":
        try:
            os.chmod(target, desired_mode)
        except OSError as e:
            log(f"Failed to chmod {target}: {e}", Color.RED)
            return False, source_hash
        log(f"Chmod: {target} -> {oct(desired_mode)}", Color.GREEN)
        return True, source_hash
    if fp.action == "create":
        log(f"files: {target} keeps changing; not writing it", Color.RED)
        return False, source_hash

    diff_body = None
    if _shows_diff(fp, record, backup, target):
        if not _secret_content(secrets, record, desired, fp.existing):
            diff_body = format_diff_bytes(desired, fp.existing, target)

    try:
        moved = atomic_write(
            target, desired, desired_mode, backup=backup and fp.action == "replace"
        )
    except OSError as e:
        log(f"Failed to write {target}: {e}", Color.RED)
        return False, source_hash

    if moved:
        log(f"Moved aside ({fp.reason}): {target} -> {moved}", Color.YELLOW)
    elif fp.action == "replace":
        log(f"Overwritten ({fp.reason}): {target}", Color.YELLOW)
    log(f"{'Updated' if fp.action == 'update' else 'Replaced'}: {target}", Color.GREEN)
    if diff_body:
        print(diff_body)
    return True, source_hash


SYSTEM_HINT = "run sudo tools deploy --scope files"
SYSTEM_KEYS = {"source", "target", "mode", "secrets", "onChange", "check", "backup", "once"}
SYSTEM_KEY_ERROR = "`system` is not needed: targets the user cannot write are system files"
_KEYS = {
    "dir",
    "source",
    "target",
    "directory",
    "mode",
    "secrets",
    "onChange",
    "onUpdate",
    "check",
    "skip",
    "backup",
    "once",
    "restartUnits",
}


def _system_entry_error(entry: Dict) -> Optional[str]:
    """Why a system entry (target the user cannot write) is invalid: root writes
    only plain source/target files, optionally with an onChange it runs as root."""
    extra = sorted(set(entry) - SYSTEM_KEYS)
    if extra:
        return f"a system entry takes only {sorted(SYSTEM_KEYS)}, not {extra}: {entry!r}"
    if "source" not in entry:
        return f"a system entry needs `source` and `target`: {entry!r}"
    return None


def _user_mode(path: str, st: os.stat_result, inv) -> int:
    return privilege.user_mode(st, inv)


def _decision_dir(target: str, directory: bool, inv, lstat_fn=os.lstat, readlink_fn=os.readlink):
    """Walk down from `/` towards target (its parent, for a file), following symlinks
    by reading them, and stop at a missing component or a directory the invoking user
    cannot search. Root and the user stop at the same place. Returns the last directory
    reached, its lstat, and whether that is the target itself."""
    parts = [p for p in os.path.normpath(target).split(os.sep) if p]
    if not directory:
        parts = parts[:-1]
    current, st = "/", lstat_fn("/")
    links = 0
    while parts:
        if not _user_mode(current, st, inv) & 1:
            break
        part = parts.pop(0)
        if part == "..":
            current = os.path.dirname(current)
            st = lstat_fn(current)
            continue
        nxt = os.path.join(current, part)
        try:
            nst = lstat_fn(nxt)
        except OSError:
            parts.insert(0, part)
            break
        if stat.S_ISLNK(nst.st_mode):
            links += 1
            if links > 40:
                parts.insert(0, part)
                break
            link = readlink_fn(nxt)
            if os.path.isabs(link):
                current, st = "/", lstat_fn("/")
            parts[:0] = [p for p in link.split(os.sep) if p and p != "."]
            continue
        if not stat.S_ISDIR(nst.st_mode):
            parts.insert(0, part)
            break
        current, st = nxt, nst
    return current, st, directory and not parts


def is_system_entry(entry) -> bool:
    """A root-owned file: its target is an absolute path the invoking user cannot
    manage. See `_decision_dir`: an existing `directory` target reached by the walk is
    the user's when they own it; otherwise the user must be able to write the
    directory the walk stopped at."""
    if not isinstance(entry, dict) or "dir" in entry or "target" not in entry:
        return False
    target = os.path.normpath(os.path.expanduser(str(entry["target"])))
    if not os.path.isabs(target) or unmounted_volume(target):
        return False
    inv = privilege.invoker()
    path, st, reached = _decision_dir(target, entry.get("directory") is True, inv)
    if reached:
        return not privilege.owned_by_invoker(st, inv)
    return not _user_mode(path, st, inv) & 2


def has_system_work(entries, state: Dict) -> bool:
    """Root's `files` run: system entries declared, or files tracked in root's state."""
    declared = isinstance(entries, list) and any(is_system_entry(e) for e in entries)
    return declared or bool(state.get("files"))


def other_run_targets(entries, config_dir: str, system: bool) -> List[str]:
    """Declared targets the other run (root or user) deploys; never removed by this one."""
    resolved, _errors = _resolve_entries(entries, config_dir, not system)
    return [e.target for e in resolved]


def system_pending(entries, config_dir: str) -> Tuple[List[str], List[str]]:
    """As the user: system targets whose content or mode differ, and those the user
    cannot read to check (read-only)."""
    resolved, _errors = _resolve_entries(entries, config_dir, system=True)
    pending, unchecked = [], []
    for e in resolved:
        try:
            os.lstat(e.target)
        except PermissionError:
            unchecked.append(e.target)
            continue
        except OSError:
            pass
        if os.path.isfile(e.target) and not os.access(e.target, os.R_OK):
            unchecked.append(e.target)
            continue
        try:
            with open(e.source, "rb") as f:
                desired = f.read()
            mode = e.mode if e.mode is not None else stat.S_IMODE(os.stat(e.source).st_mode)
        except OSError:
            pending.append(e.target)
            continue
        if plan_file(e.target, desired, mode, None, 0, once=e.once).action != "unchanged":
            pending.append(e.target)
    return pending, unchecked


def note_system(entries, config_dir: str) -> None:
    """As the user (not under sudo): one note for system files deploy leaves to root."""
    if privilege.UNDER_SUDO:
        return
    pending, unchecked = system_pending(entries, config_dir)
    if pending:
        log(
            f"files: {len(pending)} system file(s) differ ({', '.join(pending)}); {SYSTEM_HINT}",
            Color.YELLOW,
        )
    if unchecked:
        log(
            f"files: cannot check {len(unchecked)} system file(s) ({', '.join(unchecked)})",
            Color.YELLOW,
        )


def root_target_error(target: str) -> Optional[str]:
    """As root, why `target` must not be written: it is the user's home or above it,
    its directory is under the home, or a non-root user can change that directory. A
    symlink at target is replaced, not followed."""
    parent = os.path.dirname(os.path.normpath(target))
    home = os.path.expanduser("~")
    if privilege.under_home(home, target):
        return "the user's home or a directory above it"
    if privilege.under_home(parent, home):
        return "under the user's home; root never writes in user space"
    return privilege.root_dir_error(parent)


class Entry(NamedTuple):
    target: str
    source: Optional[str]  # None for a directory entry
    mode: Optional[int]
    secrets: bool
    on_change: Optional[str] = None
    directory: bool = False
    on_update: Optional[str] = None
    skip: bool = False
    backup: bool = False
    restart_units: Tuple[str, ...] = ()
    unmounted: Optional[str] = None
    check: Optional[str] = None
    once: bool = False


def declared_hooks(entries, skipped: bool = False) -> set:
    """Every onChange in the raw config, including entries that fail to resolve.

    Entries with ``skip: true`` or a target on an unmounted volume count only with
    ``skipped`` (and then only they do).
    """
    if not isinstance(entries, list):
        return set()
    return {
        e["onChange"]
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("onChange"), str) and _skipped(e) == skipped
    }


def _own_entries(entries, system: bool) -> list:
    """The raw entries of this run (root's system entries, or the user's), so root never
    retries a user's command nor owes its restarts, and the other way round. Classify
    before writing: a chmod can change the answer. A target on an unmounted volume
    can't be classified; both runs keep it, so its pending hook stays held."""
    if not isinstance(entries, list):
        return []
    return [
        e
        for e in entries
        if not isinstance(e, dict)
        or is_system_entry(e) == system
        or (
            isinstance(e.get("target"), str) and bool(e["target"] and unmounted_volume(e["target"]))
        )
    ]


def _skipped(entry: Dict) -> bool:
    if entry.get("skip") is True:
        return True
    target = entry.get("target")
    return isinstance(target, str) and bool(target and unmounted_volume(target))


def _ordered(resolved: List[Entry]) -> List[Entry]:
    """Directory entries first, parents before children, so a directory exists
    (and is tracked as created) before anything is written inside it."""
    return sorted(
        resolved,
        key=lambda e: (not e.directory, e.target.count(os.sep) if e.directory else 0),
    )


def _removal_order(targets, records: Dict) -> List[str]:
    """Files before directories, deepest directory first."""

    def is_dir(t):
        return isinstance(records.get(t), dict) and bool(records[t].get("dir"))

    return sorted(targets, key=lambda t: (is_dir(t), -t.count(os.sep) if is_dir(t) else 0))


def _entry_source(entry: Dict[str, object], config_dir: str) -> str:
    """The path a `dir` or `source` entry reads, relative to the config dir."""
    return resolve_path(str(entry["dir"] if "dir" in entry else entry["source"]), config_dir)


def source_paths(entries, config_dir: str) -> List[str]:
    """Every `dir` tree and `source` file the `files:` entries read, existing or not."""
    if not isinstance(entries, list):
        return []
    return [
        _entry_source(e, config_dir)
        for e in entries
        if isinstance(e, dict) and not e.get("directory") and ("dir" in e or "source" in e)
    ]


def _resolve_entries(
    entries: List[Dict[str, object]],
    config_dir: str,
    system: bool = False,
    missing_ok: Callable[[str], bool] = lambda path: False,
) -> Tuple[List[Entry], List[str]]:
    """Expand a `files:` config into a flat list of `Entry`.

    Three entry shapes are supported and may be mixed in the same list:
      - dir entry:       {dir: <path>, target?, mode?, secrets?, onChange?, onUpdate?}
                         (target: where the tree lands, default ~)
      - file entry:      {source, target, mode?, secrets?, onChange?, onUpdate?}
      - directory entry: {target, directory: true, mode?, onChange?, onUpdate?}

    ``skip: true`` keeps an entry declared but unwritten (see `install_files`);
    it is rejected on a dir entry. ``backup: true`` (move a file tools did not
    write aside before overwriting it) and ``once: true`` (write only while the
    target is missing) pick the write mode of a file or dir entry; the default
    overwrites. A directory entry takes neither.

    The ``secrets`` flag, when true, suppresses inline content diffs in
    both ``tools deploy`` and ``tools diff`` for that entry. On a dir
    entry it propagates to every file walked under that tree.

    File and directory entries take precedence over dir entries on the same target.

    An entry whose target is an absolute path in a directory the invoking user
    cannot write (nearest existing ancestor) is a root-owned system file
    (``source``, ``target``, ``mode?``, ``secrets?``, ``onChange?`` run as root),
    deployed only by root (`sudo tools deploy`). ``system`` selects which kind is
    resolved; the other kind is still validated.

    A missing source whose configured spelling ``missing_ok`` accepts is dropped
    without an error.

    Returns (resolved, errors). `resolved` is deduped by target, last-write-wins.
    `errors` contains human-readable messages about malformed entries.
    """
    dir_pairs: List[Entry] = []
    file_pairs: List[Entry] = []
    errors: List[str] = []
    home = os.path.expanduser("~")
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        return [], [f"files must be a list of entries, got {type(entries).__name__}"]

    for entry in entries:
        if not isinstance(entry, dict):
            errors.append(f"entry must be a mapping: {entry!r}")
            continue
        if "force" in entry:
            errors.append(f"{FORCE_REMOVED}: {entry!r}")
            continue
        if "system" in entry:
            errors.append(f"{SYSTEM_KEY_ERROR}: {entry!r}")
            continue
        unknown = set(entry) - _KEYS
        if unknown:
            errors.append(f"unknown keys {sorted(unknown)} in entry {entry!r}")
            continue
        entry_system = is_system_entry(entry)
        if entry_system:
            err = _system_entry_error(entry)
            if err:
                errors.append(err)
                continue
        try:
            entry_mode = parse_mode(entry.get("mode"), "files")
        except (TypeError, ValueError) as e:
            errors.append(f"invalid mode in entry {entry!r}: {e}")
            continue
        try:
            on_change = parse_on_change(entry.get("onChange"), f"entry {entry!r}")
            on_update = parse_on_change(entry.get("onUpdate"), f"entry {entry!r}", "onUpdate")
            check = parse_on_change(entry.get("check"), f"entry {entry!r}", "check")
        except ValueError as e:
            errors.append(str(e))
            continue
        if check is not None and ("%s" not in check or "source" not in entry or "dir" in entry):
            errors.append(
                f"`check` needs `%s` (the new content's path) and a `source`/`target` entry: "
                f"{entry!r}"
            )
            continue
        try:
            units = tuple(secrets_flow.parse_restart_units(entry.get("restartUnits"), "files"))
        except ValueError as e:
            errors.append(f"{e} in {entry!r}")
            continue

        secrets_raw = entry.get("secrets", False)
        if not isinstance(secrets_raw, bool):
            errors.append(
                f"`secrets` must be a bool, got {type(secrets_raw).__name__} in {entry!r}"
            )
            continue
        entry_secrets = secrets_raw
        skip = entry.get("skip", False)
        if not isinstance(skip, bool):
            errors.append(f"`skip` must be a bool, got {type(skip).__name__} in {entry!r}")
            continue
        if skip and "dir" in entry:
            errors.append(
                f"skip is supported on single files and templates, not dir: trees: {entry!r}"
            )
            continue
        backup = entry.get("backup", False)
        if not isinstance(backup, bool):
            errors.append(f"`backup` must be a bool, got {type(backup).__name__} in {entry!r}")
            continue
        once = entry.get("once", False)
        if not isinstance(once, bool):
            errors.append(f"`once` must be a bool, got {type(once).__name__} in {entry!r}")
            continue
        if entry.get("directory") is True and ("backup" in entry or "once" in entry):
            errors.append(f"`backup` and `once` do not apply to a directory entry: {entry!r}")
            continue
        if backup and once:
            errors.append(f"`backup` and `once` exclude each other: {entry!r}")
            continue
        if entry_system != system:
            continue

        directory = entry.get("directory", False)
        if not isinstance(directory, bool):
            errors.append(f"`directory` must be a bool in {entry!r}")
            continue
        if directory:
            if "target" not in entry or "source" in entry or "dir" in entry:
                errors.append(f"a directory entry takes `target` and no `source`/`dir`: {entry!r}")
                continue
            target = os.path.normpath(os.path.expanduser(str(entry["target"])))
            file_pairs.append(
                Entry(
                    target,
                    None,
                    entry_mode,
                    False,
                    on_change,
                    True,
                    on_update,
                    skip,
                    restart_units=units,
                )
            )
            continue

        if "dir" in entry:
            source_dir = _entry_source(entry, config_dir)
            base = home
            if "target" in entry:
                base = os.path.normpath(os.path.expanduser(str(entry["target"])))
                if not os.path.isabs(base):
                    errors.append(f"a dir entry's target must be absolute or ~/: {entry!r}")
                    continue
            if not os.path.isdir(source_dir):
                if not missing_ok(str(entry["dir"])):
                    errors.append(f"source directory not found: {entry['dir']}")
                continue
            tree: List[Entry] = []
            for root, dirs, names in os.walk(source_dir):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for name in sorted(names):
                    if name in SKIP_FILES:
                        continue
                    source = os.path.join(root, name)
                    rel = os.path.relpath(source, source_dir)
                    target = os.path.join(base, rel)
                    tree.append(
                        Entry(
                            target,
                            source,
                            entry_mode,
                            entry_secrets,
                            on_change,
                            False,
                            on_update,
                            skip,
                            backup,
                            units,
                            once=once,
                        )
                    )
            if "target" in entry and any(is_system_entry({"target": e.target}) for e in tree):
                errors.append(f"dir trees are user files, not a system path: {entry!r}")
                continue
            dir_pairs.extend(tree)
            continue

        if "source" in entry and "target" in entry:
            source = _entry_source(entry, config_dir)
            target = os.path.normpath(os.path.expanduser(str(entry["target"])))
            if not os.path.isfile(source):
                if not missing_ok(str(entry["source"])):
                    errors.append(f"source not found: {entry['source']}")
                continue
            file_pairs.append(
                Entry(
                    target,
                    source,
                    entry_mode,
                    entry_secrets,
                    on_change,
                    False,
                    on_update,
                    skip,
                    backup,
                    units,
                    check=check,
                    once=once,
                )
            )
            continue

        errors.append(f"entry must have either `dir` or both `source` and `target`: {entry!r}")

    dir_pairs = [_unmounted_skip(e) for e in dir_pairs]
    file_pairs = [_unmounted_skip(e) for e in file_pairs]

    # Dedupe by target, later entries win — but `secrets` is sticky across
    # every collision (dir/dir, dir/file, file/file): once any entry marks a
    # target as secret, the resolved entry stays secret. Otherwise a later
    # entry added just to override the mode (or two overlapping `dir:` walks)
    # would silently downgrade the suppression flag and re-expose content
    # from a secret source.
    resolved_map: Dict[str, Entry] = {}
    for e in dir_pairs + file_pairs:
        prev = resolved_map.get(e.target)
        resolved_map[e.target] = e._replace(secrets=e.secrets or bool(prev and prev.secrets))
    return list(resolved_map.values()), errors


def _unmounted_skip(e: Entry) -> Entry:
    """A target on an unmounted volume is left alone, like ``skip: true``."""
    volume = unmounted_volume(e.target)
    return e._replace(skip=True, unmounted=volume) if volume else e


def _owe_restarts(
    entries, resolved: List[Entry], rewritten: set, retried: set, state: Dict
) -> None:
    """restartUnits of entries rewritten this run, or whose earlier failed onChange was
    retried (also when the entry no longer resolves), once their onChange succeeded.
    ``entries`` are this run's raw entries only (see `_own_entries`)."""
    failed = set(((state.get("onChange") or {}).get("files")) or {})
    owed: Dict[str, List[str]] = {}
    for e in resolved:
        if e.restart_units and not e.skip and e.target in rewritten:
            if not (e.on_change and e.on_change in failed):
                owed.setdefault(f"files/{e.target}", []).extend(e.restart_units)
    for raw in entries if isinstance(entries, list) else []:
        if not isinstance(raw, dict) or raw.get("skip") is True:
            continue
        hook = raw.get("onChange")
        if not isinstance(hook, str) or hook not in retried or hook in failed:
            continue
        try:
            units = secrets_flow.parse_restart_units(raw.get("restartUnits"), "files")
        except ValueError:
            continue
        where = raw.get("target") or raw.get("dir")
        source = f"files/{os.path.expanduser(str(where))}"
        owed.setdefault(source, []).extend(units)
    for source, units in owed.items():
        secrets_flow.owe_restarts(state, list(dict.fromkeys(units)), source)


def restorable_backup(target: str, managed, conflicts=None) -> Optional[str]:
    """``<target>.tools`` when it exists and no section declares, tracks or links it."""
    backup = earlier_backup(target)
    if backup is None or same_file_as(backup, managed):
        return None
    claimed_by = getattr(conflicts, "claimed_by", None)
    if (claimed_by is not None and claimed_by(backup)) or removal_blocked(conflicts, backup):
        return None
    return backup


def _restore(target: str, managed, conflicts=None) -> Optional[bool]:
    """Rename ``<target>.tools`` back to a removed ``target``.

    True when done (or nothing to restore), None when skipped (still tracked,
    a warning), False on failure."""
    if restorable_backup(target, managed, conflicts) is None:
        return True
    try:
        restored = restore_aside(target)
    except RestoreSkipped as e:
        log(
            f"files: not restoring {backup_path(target)}: {e.strerror}; still tracked", Color.YELLOW
        )
        return None
    except OSError as e:
        log(f"files: failed to restore {backup_path(target)}: {e}", Color.RED)
        return False
    if restored:
        log(f"Restored: {restored} -> {target}", Color.YELLOW)
    return True


class Declared(NamedTuple):
    """What the files section's removal loop checks before it removes a tracked file."""

    targets: List[str]
    others: List[str]
    conflicts: object = None


def declared_targets(entries, config_dir: str, conflicts=None) -> Optional[Declared]:
    """Targets the `files:` config declares (and ``conflicts``, the ownership
    registry); None when the config does not resolve."""
    resolved, errors = _resolve_entries(entries or [], config_dir)
    if errors:
        return None
    others = other_run_targets(entries or [], config_dir, False)
    return Declared([e.target for e in resolved], others, conflicts)


def stale_copy(target: str, state: Dict, declared: Declared) -> Optional[str]:
    """State key of an undeclared copy at ``target`` this section wrote and would
    remove anyway, so another section may take the path over; else None."""
    if (
        same_file_as(target, declared.targets)
        or same_file_as(target, declared.others)
        or removal_blocked(declared.conflicts, target)
    ):
        return None
    want = canonical_path(target)
    records = state.get("files") or {}
    key = next((k for k in records if isinstance(k, str) and canonical_path(k) == want), None)
    if key is None:
        return None
    record = records[key]
    if (
        not isinstance(record, dict)
        or record.get("dir")
        or not _removable(target, record)
        or restorable_backup(target, records, declared.conflicts)
    ):
        return None
    return key


def release_to(target: str, state: Dict, declared: Declared) -> Optional[bool]:
    """Delete a `stale_copy` at ``target`` and drop its record.

    True when done, None when the copy is not ours to give up, False on failure."""
    key = stale_copy(target, state, declared)
    if key is None:
        return None
    try:
        remove_managed(target)
    except OSError as e:
        log(f"Failed to remove {target}: {e}", Color.RED)
        return False
    state["files"].pop(key, None)
    return True


def _conflict(target: str, conflicts: Optional[Dict[str, str]]) -> Optional[str]:
    if not conflicts:
        return None
    return conflicts.get(os.path.normpath(os.path.abspath(target)))


def install_files(
    entries: List[Dict[str, object]],
    config_dir: str,
    state: Dict,
    conflicts: Optional[Dict[str, str]] = None,
    private_root: Optional[str] = None,
    update: bool = False,
    system: bool = False,
    defer: Optional[list] = None,
) -> bool:
    """Deploy files declared in the `files:` config section.

    With ``defer`` (root's run), onChange hooks don't run here: they are recorded as
    owed and a callable that runs them (returning success) is appended to ``defer``.

    ``system`` (root under `sudo tools deploy`, with root's state) deploys only
    entries whose target directory the user cannot write; otherwise those are left alone
    with a note.

    With ``update``, each distinct ``onUpdate`` command runs once afterwards,
    changed or not, provided all its entries converged and onChange succeeded.
    Failures are not kept pending: the next update reruns them.

    ``private_root`` is the sops secretsDir: directory entries inside it are
    created with its mode and registered with the sops section's created dirs.

    See `_resolve_entries` for the supported entry shapes. A ``skip`` entry is
    neither written nor removed, and its state record is kept as is.

    Any legacy ``configFiles`` state from an earlier `tools` version is
    left untouched; nothing is auto-migrated, so previously deployed
    files are never deleted on upgrade. Users who want to retire an old
    target should re-declare it under ``files:`` then remove it.
    """
    success = True
    changed = False
    managed: Dict[str, Dict] = {}
    hooks: Dict[str, List[str]] = {}

    resolved, errors = _resolve_entries(entries, config_dir, system)
    # Classified before anything is written: a chmod below can change the answer.
    others = other_run_targets(entries, config_dir, system)
    own = _own_entries(entries, system)
    declared_cmds = declared_hooks(own)
    held_cmds = declared_hooks(own, skipped=True)
    for err in errors:
        log(f"files: {err}", Color.RED)
        success = False
    if not system:
        note_system(entries, config_dir)
    declared = [e.target for e in resolved]
    # State keys match declared targets by file identity, not spelling.
    state_files = respell(dict(state.get("files", {}) or {}), declared)

    held: Dict[str, Dict] = {}
    released = set()
    updates: Dict[str, List[str]] = {}
    unsettled = set()
    rewritten = set()
    for e in _ordered(resolved):
        target = e.target
        reason = _conflict(target, conflicts) or (root_target_error(target) if system else None)
        if reason:
            log(f"files: refusing {target}: {reason}", Color.RED)
            success = False
            if target in state_files:
                held[target] = state_files[target]
            if e.on_update:
                unsettled.add(e.on_update)
            continue
        if e.unmounted:
            log(f"files: skipped {target}: volume not mounted ({e.unmounted})", Color.YELLOW)
            if target in state_files:
                held[target] = state_files[target]
            continue
        if e.skip:
            log(f"files: skipped {target} (skip: true)", Color.YELLOW)
            if target in state_files:
                held[target] = state_files[target]
            continue
        if e.directory:
            created = state.setdefault("sops", {}).setdefault("createdDirs", [])
            result, record = _ensure_dir(
                target, e.mode, state_files.get(target), private_root, created
            )
            if record is not None:
                managed[target] = record
            elif result is not False:
                released.add(target)
        else:
            record = state_files.get(target)
            result, source_hash = _copy_file(
                e.source,
                target,
                e.mode,
                secrets=e.secrets,
                record=record,
                owner=0 if system else None,
                backup=e.backup,
                once=e.once,
                check=e.check,
            )
            if source_hash and result is not False:
                if (
                    e.once
                    and result is None
                    and not _once_adoptable(target, source_hash, 0 if system else None)
                ):
                    # Left to the app: still ours to remove only if tools wrote it.
                    if record is not None:
                        managed[target] = record
                else:
                    managed[target] = _record(target, source_hash)
        if e.on_update:
            if result is False:
                unsettled.add(e.on_update)
            else:
                updates.setdefault(e.on_update, []).append(target)
        if result is False:
            success = False
            if target in state_files:
                held[target] = state_files[target]
        elif result is True:
            changed = True
            rewritten.add(target)
            if e.on_change:
                hooks.setdefault(e.on_change, []).append(target)

    # Only config errors hold removals: an unparsed entry looks undesired.
    if not errors:
        kept = dict(held)
        tracked = declared + list(state_files)
        for target in _removal_order(state_files, state_files):
            if target not in managed and target not in held and target not in released:
                record = state_files.get(target)
                if same_file_as(target, others):
                    kept[target] = record
                    continue
                blocked = removal_blocked(conflicts, target)
                twin = same_file_as(target, declared)
                if twin:
                    blocked = f"the same file as declared {twin}"
                if blocked:
                    log(
                        f"files: not removing {target}: it is {blocked}; still tracked",
                        Color.YELLOW,
                    )
                    kept[target] = record
                    continue
                volume = unmounted_volume(target)
                if volume:
                    log(
                        f"files: not removing {target}: volume not mounted ({volume}); "
                        "still tracked",
                        Color.YELLOW,
                    )
                    kept[target] = record
                    continue
                if (
                    not os.path.lexists(target)
                    and isinstance(record, dict)
                    and record.get("restore")
                ):
                    unsafe = root_target_error(target) if system else None
                    if unsafe and restorable_backup(target, tracked, conflicts):
                        log(f"files: not restoring {target}: {unsafe}; still tracked", Color.RED)
                        kept[target] = record
                        success = False
                        continue
                    restored = _restore(target, tracked, conflicts)
                    if restored is not True:
                        kept[target] = record
                        success &= restored is None
                    continue
                if not os.path.exists(target):
                    continue
                unsafe = root_target_error(target) if system else None
                if unsafe:
                    log(f"files: not removing {target}: {unsafe}; still tracked", Color.RED)
                    kept[target] = record
                    success = False
                    continue
                is_dir = isinstance(record, dict) and record.get("dir")
                if is_dir and _released_dir(target, conflicts):
                    log(
                        f"files: releasing {target}: another section manages a path inside",
                        Color.YELLOW,
                    )
                    continue
                if is_dir:
                    why = _dir_kept(target, record)
                    if why:
                        log(f"Keeping {target}: {why}.", Color.YELLOW)
                        kept[target] = record
                        continue
                # state.json is user-writable: root deletes only a file whose hash it recorded.
                elif system and not (isinstance(record, dict) and record.get("hash")):
                    log(f"files: releasing {target}: no recorded hash", Color.YELLOW)
                    continue
                # A file edited since then holds work this tool never authored.
                elif not _removable(target, record):
                    log(
                        f"Keeping {target}: modified since we wrote it. "
                        "Delete it by hand if it is no longer wanted.",
                        Color.YELLOW,
                    )
                    kept[target] = record
                    continue
                try:
                    if is_dir:
                        os.rmdir(os.path.normpath(target))
                    else:
                        remove_managed(target)
                    log(f"Removed: {target}", Color.RED)
                    changed = True
                except OSError as e:
                    log(f"Failed to remove {target}: {e}", Color.RED)
                    success = False
                    # Keep tracking it so the next run retries the cleanup.
                    kept[target] = record
                    continue
                restored = True if is_dir else _restore(target, tracked, conflicts)
                if restored is not True:
                    # Retried next run, while the target is still missing.
                    kept[target] = {**(record or {}), "restore": True}
                    success &= restored is None

        state["files"] = dict(managed)
        state["files"].update(kept)
    else:
        merged = dict(state_files)
        merged.update(managed)
        state["files"] = merged

    retried = set(pending_hooks(state, "files", declared_cmds))

    def settle() -> bool:
        ok = settle_hooks(state, "files", hooks, declared_cmds, held_cmds)
        _owe_restarts(own, resolved, rewritten, retried, state)
        return ok

    if defer is not None:
        add_pending_hooks(state, "files", hooks)
        defer.append(settle)
        settled = True
    else:
        settled = settle()
        success &= settled

    if update:
        # An entry that failed to resolve may declare the same command.
        skipped = unsettled if settled and not errors else unsettled | set(updates)
        for command in sorted(skipped):
            log(
                f"files: onUpdate skipped (files, config or onChange failed): {command}",
                Color.YELLOW,
            )
        runnable = {c: t for c, t in updates.items() if c not in skipped}
        if run_hooks("files", runnable, "onUpdate", "rerun on the next deploy --update"):
            success = False

    if not changed and entries:
        debug("All files up to date", Color.BLUE)

    return success
