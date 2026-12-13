import contextlib
import fcntl
import json
import os
import stat
import tempfile
from typing import Dict, Iterator, Optional

from tools.log import Color, log

STATE_VERSION = 3

# Sections whose entries are deletion authority under the ownership model.
# Before v2 they recorded the *desired config* (brew, flatpak) or adopted
# preinstalled items (ollamaModels), so a legacy entry says nothing about
# who installed the package. Carrying it forward would let the first deploy
# after the upgrade uninstall something installed by hand.
_OWNERSHIP_SECTIONS = {
    "brew": ("brews", "casks", "taps", "masApps"),
    "flatpak": ("packages", "remotes"),
    "ollamaModels": ("installed",),
}

# Sections whose only key wrapped their records; from v3 the section is the
# records themselves (a list for gitRepos, a mapping for the rest).
_FLATTENED_SECTIONS = {
    "fetch": "installed",
    "gitRepos": "installed",
    "ini": "managed",
    "launchd": "services",
    "links": "installed",
    "pi": "packages",
    "plist": "managed",
}


def _remove_if_dir(path: str):
    """Remove path if it is an empty directory (created by mistake)."""
    if os.path.isdir(path):
        log(f"Removing empty directory at {path} (should be a file)", Color.YELLOW)
        os.rmdir(path)


class StateFileError(RuntimeError):
    """The state file exists but this tools cannot use it."""


def _state_file_error(path: str, why: str, fix: str = "") -> StateFileError:
    backup = backup_path(path)
    if os.path.isfile(backup):
        hint = f"restore {backup} (the state before the last run) or move {path} aside"
    else:
        hint = f"move it aside to start fresh (there is no {backup})"
    return StateFileError(
        f"Cannot use state file {path}: {why}. Nothing was changed. {fix or 'Fix it, '}{hint}."
    )


def load_json(path: str) -> Dict:
    # Read-only: a directory squatting where the file should be is repaired
    # by save_json/migrate_state_file, never by a read (diff must not write).
    if os.path.isdir(path):
        return {}
    if not os.path.exists(path):
        return {}
    with open(path, "rb") as f:
        raw = f.read()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise _state_file_error(path, f"not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise _state_file_error(path, f"it holds a JSON {type(data).__name__}, not an object")
    version = data.get("version", 1)
    if type(version) is not int:
        raise _state_file_error(path, f"its version {version!r} is not an integer")
    if version > STATE_VERSION:
        raise _state_file_error(
            path,
            f"it is version {version} but this tools understands {STATE_VERSION}",
            "Upgrade tools, or ",
        )
    return data


def save_json(path: str, data: Dict):
    _write_atomic(path, json.dumps(data, indent=2).encode())


def _write_atomic(path: str, payload: bytes):
    # Written atomically: this file is the only record of what we installed, and
    # a crash mid-dump would truncate it into a partial ownership set.
    _remove_if_dir(path)
    dirname = os.path.dirname(path)
    if dirname:
        # A bare relative filename has no parent to create.
        os.makedirs(dirname, exist_ok=True)
    # Unique per writer so concurrent saves never share a temp file; mkstemp
    # creates it 0600, and the state holds fingerprints of service secrets.
    fd, tmp_path = tempfile.mkstemp(
        dir=dirname or ".", prefix=f"{os.path.basename(path)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


def _read_bytes(path: str) -> Optional[bytes]:
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


# State file contents at the start of the current run, keyed by absolute path.
# Forked phases of `sudo tools deploy` inherit the root parent's snapshot.
_snapshots: Dict[str, Optional[bytes]] = {}
_backup_warned: set = set()


def backup_path(state_file: str) -> str:
    return f"{state_file}.backup"


def _read_snapshot(state_file: str, owner_uid: int) -> Optional[bytes]:
    # Root snapshots a path in the user's directory, and the bytes land in a
    # user-readable backup: accept only the user's own single-link regular file.
    try:
        fd = os.open(state_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        log(f"Not backing up {state_file}: {exc}", Color.YELLOW)
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or st.st_nlink != 1:
            log(
                f"Not backing up {state_file}: not a single-link file owned by uid {owner_uid}",
                Color.YELLOW,
            )
            return None
        data = f.read()
    try:
        if not isinstance(json.loads(data), dict):
            return None
    except ValueError:
        return None
    return data


def snapshot_state(state_file: str, owner_uid: Optional[int] = None):
    """Remember state_file as it is now as this run's rollback point; the first
    snapshot of a run wins. Call with the state lock held."""
    key = os.path.abspath(state_file)
    if key not in _snapshots:
        uid = os.geteuid() if owner_uid is None else owner_uid
        _snapshots[key] = _read_snapshot(state_file, uid)


def reset_snapshots():
    """Start a new run, for processes that deploy more than once (watch)."""
    _snapshots.clear()
    _backup_warned.clear()


def save_state(state_file: str, data: Dict):
    """save_json, first copying the run's snapshot to backup_path when this
    write changes the state, so the backup is the state before the run."""
    payload = json.dumps(data, indent=2).encode()
    previous = _snapshots.get(os.path.abspath(state_file))
    if previous is not None and payload != previous:
        backup = backup_path(state_file)
        try:
            if _read_bytes(backup) != previous:
                _write_atomic(backup, previous)
        except Exception as exc:
            # Best effort: a failed backup must never cost the ownership records.
            if backup not in _backup_warned:
                _backup_warned.add(backup)
                log(f"Could not write {backup}: {exc}", Color.YELLOW)
    _write_atomic(state_file, payload)


DEFAULT_STATE_FILE = "~/.local/state/tools/state.json"

# Under sudo, root's records (system files, daemons, system defaults) live under this key
# of the user's state file.
ROOT_KEY = "system"
# Before v3 root's records lived under this key.
_LEGACY_ROOT_KEY = "root"


def state_file_path(config: Dict) -> str:
    # `or`, not a default arg: an explicit `stateFile:` (YAML null) must not crash expanduser.
    return os.path.expanduser(config.get("stateFile") or DEFAULT_STATE_FILE)


def root_records(state: Dict) -> Dict:
    """Root's records in a loaded user state, created empty when missing."""
    records = state.get(ROOT_KEY)
    if not isinstance(records, dict):
        records = state[ROOT_KEY] = {}
    return records


def lock_path(state_file: str) -> str:
    return f"{state_file}.lock"


@contextlib.contextmanager
def state_lock(state_file: str) -> Iterator[None]:
    """Hold an exclusive lock on state_file for a whole read-modify-write.

    Waits for another holder rather than failing; the kernel drops the lock
    when the process dies, so a crashed run never leaves it stuck.
    """
    path = lock_path(state_file)
    dirname = os.path.dirname(path)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"Waiting for another tools run to finish (lock {path})", Color.YELLOW)
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def migrate_state_schema(state: Dict) -> Dict:
    """Bring an on-disk state dict up to STATE_VERSION.

    v1 -> v2: ownership sections are cleared rather than reinterpreted.
    Packages stay installed; they are simply no longer removal candidates
    until this tool installs them itself.
    v2 -> v3: root's records move from "root" to ROOT_KEY, and single-wrapper
    sections are flattened (_FLATTENED_SECTIONS), root's included.
    """
    found = state.get("version", 1)
    if found > STATE_VERSION:
        # Written by a newer tools; its sections may mean something else.
        # Silently downgrading would hand stale semantics deletion authority.
        raise StateFileError(
            f"State file is version {found} but this tools understands {STATE_VERSION}. "
            "Upgrade tools, or remove the state file to start fresh."
        )
    if found == STATE_VERSION:
        return state
    if _LEGACY_ROOT_KEY in state and ROOT_KEY in state:
        raise StateFileError(
            f"State file holds both {_LEGACY_ROOT_KEY!r} and {ROOT_KEY!r}; merge or delete "
            "one of them in the state file, then run again."
        )
    root_key = _LEGACY_ROOT_KEY if _LEGACY_ROOT_KEY in state else ROOT_KEY
    levels = [state] + [r for r in (state.get(root_key),) if isinstance(r, dict)]
    # All checked before anything is changed, so a refused state is left as it was.
    unwrapped = [(r, _unwrapped_sections(r)) for r in levels]
    for section_name, flag in (("npm", "npmrc_created"), ("bun", "bunfig_created")):
        section = state.get(section_name)
        if isinstance(section, dict):
            section.pop(flag, None)
    if found < 2:
        _release_legacy_ownership(state)
    for records, sections in unwrapped:
        records.update(sections)
    if root_key != ROOT_KEY:
        state[ROOT_KEY] = state.pop(root_key)
    state["version"] = STATE_VERSION
    return state


def _unwrapped_sections(records: Dict) -> Dict:
    """v2 -> v3: `{"links": {"installed": X}}` becomes `{"links": X}`."""
    unwrapped = {}
    for name, wrapper in _FLATTENED_SECTIONS.items():
        section = records.get(name)
        if not isinstance(section, dict) or wrapper not in section:
            continue  # already flat (or malformed, which the section reports)
        extra = sorted(set(section) - {wrapper})
        if extra:
            raise StateFileError(
                f"State section {name} holds {', '.join(map(repr, extra))} beside "
                f"{wrapper!r}; fix or delete it in the state file, then run again."
            )
        value = section[wrapper]
        if value is None:
            value = [] if name == "gitRepos" else {}
        unwrapped[name] = value
    return unwrapped


def _release_legacy_ownership(state: Dict) -> None:
    dropped = []
    for section_name, keys in _OWNERSHIP_SECTIONS.items():
        section = state.get(section_name)
        if not isinstance(section, dict):
            continue
        for key in keys:
            value = section.get(key)
            if not value:
                continue
            dropped.append(f"{section_name}.{key}")
            section[key] = {} if isinstance(value, dict) else []

    if dropped:
        log(
            "State upgraded to ownership tracking; releasing prior entries so "
            f"nothing is removed on the strength of legacy data: {', '.join(sorted(dropped))}",
            Color.YELLOW,
        )


def migrate_state_file(state_file: str):
    """Repair an empty directory squatting where the state file belongs."""
    _remove_if_dir(state_file)
