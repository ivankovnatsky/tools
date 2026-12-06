"""Single keys in INI-style files, through a per-file backend.

Config shape::

    ini:
      kwinrc:                        # relative: under $XDG_CONFIG_HOME (~/.config)
        _backend: kconfig            # optional; default: the first available backend
        Windows:
          FocusPolicy: FocusFollowsMouse
        org.kde.kdecoration2:
          BorderSize: None
          BorderSizeAuto: false      # bool -> true/false, numbers as written
      plasma-org.kde.plasma.desktop-appletsrc:
        Containments:                # a mapping value is a nested group:
          "1":                       # [Containments][1][General]
            General:
              wallpaperplugin: org.kde.image
      ~/.config/kxkbrc:              # absolute and ~ paths work too
        Layout:
          LayoutList: us,ua
        TopLevelKey: x               # a scalar here is a key of the root group

Backends (`BACKENDS`) read, write and delete one key at a time; `kconfig`
(kreadconfig6/kwriteconfig6) is the only one. A file with no backend
available fails. Only the declared keys change; values are strings and
compared as such.

Ownership, as in `plist`: the first write of a key records its prior value
and backend in state. A key that leaves config while it still holds the value
tools wrote gets its prior value back, or is deleted if it did not exist
before tools; a key changed by hand, or whose file is gone, is left as is and
forgotten.
"""

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from tools.log import Color, debug, log
from tools.user.defaults import _removal, fmt_value
from tools.user.ini import kconfig as kconfig_backend
from tools.user.ini.base import (
    MISSING,
    Backend,
    Groups,
    IniError,
    ReadBackError,
    declared_path,
    group_label,
    label,
    parse_label,
    resolve_path,
)

SECTION = "ini"
BACKEND_KEY = "_backend"


@dataclass(frozen=True)
class BackendSpec:
    name: str
    name_error: Callable[[str, str], Optional[str]]
    value_error: Callable[[str], Optional[str]]
    for_host: Callable[[], Optional[Backend]]
    missing: str  # why for_host found nothing


BACKENDS: Dict[str, BackendSpec] = {
    kconfig_backend.NAME: BackendSpec(
        kconfig_backend.NAME,
        kconfig_backend.name_error,
        kconfig_backend.value_error,
        kconfig_backend.KConfigBackend.for_host,
        kconfig_backend.MISSING_TOOLS,
    ),
}
# Tried in order for a file without `_backend`.
AUTO = (kconfig_backend.NAME,)


@dataclass(frozen=True)
class Entry:
    path: str  # symlinks resolved: keys state and dedup
    groups: Groups  # () is the root group
    key: str
    value: str
    declared: str = field(default="", compare=False)  # as written in config, for display
    backend: Optional[str] = None  # None: the first available of AUTO

    @property
    def shown(self) -> str:
        return self.declared or self.path


# --------------------------------------------------------------------------
# Parse
# --------------------------------------------------------------------------


def to_string(value) -> Optional[str]:
    """The string stored for a YAML scalar, or None if it has none."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def _name(raw) -> Optional[str]:
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None
    return str(raw)


def parse(raw) -> Tuple[List[Entry], List[str]]:
    """Validate `ini`. Returns (entries, errors); any error holds the whole section."""
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], [f"{SECTION} must be a mapping, got {type(raw).__name__}"]
    entries: List[Entry] = []
    errors: List[str] = []
    seen_paths: Dict[str, str] = {}

    def walk(file: Dict, where: str, groups: Groups, body: Dict, spec: BackendSpec) -> None:
        # YAML keeps 1 and "1" apart; a file has one name.
        seen: Dict[Tuple[str, str], object] = {}
        for raw_name, value in body.items():
            if not groups and raw_name == BACKEND_KEY:
                continue
            name = _name(raw_name)
            kind = "group" if isinstance(value, dict) else "key"
            at = f"{where} {group_label(groups)}" if groups else where
            if name is not None and (kind, name) in seen:
                errors.append(f"{at}: {kind} {raw_name!r} and {seen[(kind, name)]!r} are the same")
                continue
            seen[(kind, name)] = raw_name
            err = (
                f"{kind} name must be a non-empty string or number"
                if not name
                else spec.name_error(kind, name)
            )
            if err:
                errors.append(f"{at}: {err}")
                continue
            if kind == "group":
                sub = groups + (name,)
                if not value:
                    errors.append(f"{where} {group_label(sub)}: must map key -> value")
                    continue
                walk(file, where, sub, value, spec)
                continue
            where_key = f"{at} {raw_name}"
            text = to_string(value)
            if text is None:
                got = "null" if value is None else type(value).__name__
                errors.append(f"{where_key}: value must be a string, number or bool, got {got}")
                continue
            err = spec.value_error(text)
            if err:
                errors.append(f"{where_key}: {err}")
                continue
            entries.append(Entry(file["path"], groups, name, text, file["shown"], file["backend"]))

    for raw_path, body in raw.items():
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append(f"file must be a non-empty string, got {raw_path!r}")
            continue
        path = resolve_path(raw_path.strip())
        if path is None:
            errors.append(f"{raw_path}: relative path must stay under the config dir")
            continue
        if path in seen_paths:
            errors.append(f"{raw_path}: same file as {seen_paths[path]}; declared more than once")
            continue
        seen_paths[path] = raw_path
        if not isinstance(body, dict) or not [k for k in body if k != BACKEND_KEY]:
            errors.append(f"{raw_path}: must map group -> {{key: value}}")
            continue
        backend = body.get(BACKEND_KEY)
        if backend is not None and (not isinstance(backend, str) or backend not in BACKENDS):
            errors.append(
                f"{raw_path}: {BACKEND_KEY} must be one of {sorted(BACKENDS)}, got {backend!r}"
            )
            continue
        # Without `_backend`, names are checked by the rules of the first auto backend.
        spec = BACKENDS[backend or AUTO[0]]
        file = {"path": path, "shown": declared_path(raw_path.strip()) or "", "backend": backend}
        walk(file, raw_path, (), body, spec)
    return ([] if errors else entries), errors


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------


def available_backends() -> Dict[str, Backend]:
    found = {}
    for name, spec in BACKENDS.items():
        backend = spec.for_host()
        if backend is not None:
            found[name] = backend
    return found


def _resolve(name: Optional[str], backends: Dict[str, Backend]):
    """(backend name, backend) for a file, or (None, why not)."""
    if name is not None:
        if name in backends:
            return name, backends[name]
        return None, f"backend {name} not available: {BACKENDS[name].missing}"
    for candidate in AUTO:
        if candidate in backends:
            return candidate, backends[candidate]
    why = "; ".join(BACKENDS[n].missing for n in AUTO)
    return None, f"no backend for this file ({why})"


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------


def _managed(state: Dict) -> Dict:
    return (state.get(SECTION) or {}).get("managed") or {}


def _tracked(managed: Dict):
    for path, groups in sorted(managed.items()):
        for glabel, keys in sorted((groups or {}).items()):
            for key, entry in sorted((keys or {}).items()):
                yield (path, glabel, key), entry or {}


def _prior(entry: Dict):
    prior = entry.get("prior")
    return MISSING if prior is None else prior


def _sid_label(sid) -> str:
    path, glabel, key = sid
    return label(path, parse_label(glabel), key)


def plan(entries: List[Entry], state: Dict, backends: Dict[str, Backend]) -> Dict[str, list]:
    """Read-only. "set": [(Entry, backend name, current)]; "refresh": [Entry]
    (equal, state stale); "restore": [(sid, backend name, prior)] for owned
    keys that left config (prior MISSING deletes); "forget": [(sid, reason)];
    "errors": unavailable backends and read failures. A sid is (path, group
    label, key)."""
    managed = _managed(state)
    result: Dict = {"set": [], "refresh": [], "restore": [], "forget": [], "errors": []}
    unavailable = set()

    def backend_for(path: str, shown: str, name: Optional[str]):
        resolved, found = _resolve(name, backends)
        if resolved is None:
            if path not in unavailable:
                unavailable.add(path)
                result["errors"].append(f"{shown}: {found}")
            return None, None
        return resolved, found

    def read(backend: Backend, path: str, groups: Groups, key: str):
        try:
            return backend.read(path, groups, key)
        except IniError as e:
            result["errors"].append(str(e))
            return None

    for e in entries:
        name, backend = backend_for(e.path, e.shown, e.backend)
        if backend is None:
            continue
        cur = read(backend, e.path, e.groups, e.key)
        if cur is None:
            continue
        if cur is MISSING:
            # A missing key the format's defaults already give this value: writing
            # it would be a no-op, so nothing to write and nothing owned.
            try:
                if backend.inherited(e.path, e.groups, e.key) == e.value:
                    continue
            except IniError as err:
                result["errors"].append(str(err))
                continue
        if cur is MISSING or cur != e.value:
            result["set"].append((e, name, cur))
            continue
        entry = ((managed.get(e.path) or {}).get(group_label(e.groups)) or {}).get(e.key)
        if entry is not None and (
            entry.get("written") != e.value or entry.get("confirmed", e.value) != e.value
        ):
            result["refresh"].append(e)

    desired = {(e.path, group_label(e.groups), e.key) for e in entries}
    for sid, entry in _tracked(managed):
        if sid in desired:
            continue
        path, glabel, key = sid
        name, backend = backend_for(path, path, entry.get("backend") or AUTO[0])
        if backend is None:
            continue
        if not backend.exists(path):
            result["forget"].append((sid, "file is gone; left as is"))
            continue
        cur = read(backend, path, parse_label(glabel), key)
        if cur is None:
            continue
        prior = _prior(entry)
        ours = [MISSING if entry.get(k) is None else entry[k] for k in ("written", "confirmed")]
        reason = _removal(cur, prior, ours)
        if reason:
            result["forget"].append((sid, reason))
        else:
            result["restore"].append((sid, name, prior))
    return result


def preview(entries: List[Entry], state: Dict, backends: Dict[str, Backend]) -> List[str]:
    p = plan(entries, state, backends)
    rows = [f"  ? {err}" for err in p["errors"]]
    for e, _, cur in p["set"]:
        where = label(e.shown, e.groups, e.key)
        if cur is MISSING:
            rows.append(f"  + write {where} = {fmt_value(e.value)}")
        else:
            rows.append(f"  ~ write {where}: {fmt_value(cur)} -> {fmt_value(e.value)}")
    for sid, _, prior in p["restore"]:
        if prior is MISSING:
            rows.append(f"  - delete {_sid_label(sid)}")
        else:
            rows.append(f"  - restore {_sid_label(sid)} -> {fmt_value(prior)}")
    rows += [
        f"  ~ forget {_sid_label(sid)} ({reason})"
        for sid, reason in p["forget"]
        if reason != "already gone"
    ]
    return rows


# --------------------------------------------------------------------------
# Deploy
# --------------------------------------------------------------------------


def _drop(managed: Dict, sid) -> None:
    path, glabel, key = sid
    groups = managed.get(path) or {}
    keys = groups.get(glabel) or {}
    keys.pop(key, None)
    if not keys:
        groups.pop(glabel, None)
    if not groups:
        managed.pop(path, None)


def apply(
    entries: List[Entry],
    state: Dict,
    backends: Dict[str, Backend],
    persist: Callable[[], None] = lambda: None,
) -> bool:
    """`persist` saves state; it runs before each write so `written` is on disk first."""
    p = plan(entries, state, backends)
    success = not p["errors"]
    for err in p["errors"]:
        log(f"{SECTION}: {err}", Color.RED)
    managed = state.setdefault(SECTION, {}).setdefault("managed", {})
    changed = False

    for e, name, cur in p["set"]:
        sid = (e.path, group_label(e.groups), e.key)
        keys = managed.setdefault(e.path, {}).setdefault(sid[1], {})
        fresh = e.key not in keys
        if fresh:
            keys[e.key] = {"prior": None if cur is MISSING else cur, "written": None}
        slot = keys[e.key]
        slot["backend"] = name
        before = slot["written"]
        # `confirmed` is the last value known to have landed.
        if before is not None and cur == before:
            slot["confirmed"] = before
        slot.setdefault("confirmed", before)
        slot["written"] = e.value
        persist()
        try:
            backends[name].write(e.path, e.groups, e.key, e.value)
        except IniError as err:
            log(f"{SECTION}: {err}", Color.RED)
            success = False
            if isinstance(err, ReadBackError):
                # May have landed: keep `prior` and `written` so a later run can tell.
                continue
            if fresh:
                _drop(managed, sid)
            else:
                slot["written"] = before
            continue
        slot["confirmed"] = e.value
        changed = True
        log(f"Wrote: {label(e.shown, e.groups, e.key)} = {fmt_value(e.value)}", Color.GREEN)

    for e in p["refresh"]:
        slot = managed[e.path][group_label(e.groups)][e.key]
        slot["written"] = slot["confirmed"] = e.value

    for sid, name, prior in p["restore"]:
        path, glabel, key = sid
        try:
            if prior is MISSING:
                backends[name].delete(path, parse_label(glabel), key)
            else:
                backends[name].write(path, parse_label(glabel), key, prior)
        except IniError as err:
            log(f"{SECTION}: {err}", Color.RED)
            success = False
            continue
        _drop(managed, sid)
        changed = True
        if prior is MISSING:
            log(f"Deleted: {_sid_label(sid)}", Color.YELLOW)
        else:
            log(f"Restored: {_sid_label(sid)} = {fmt_value(prior)}", Color.YELLOW)

    for sid, reason in p["forget"]:
        if reason != "already gone":
            log(f"{SECTION}: releasing {_sid_label(sid)}: {reason}", Color.YELLOW)
        _drop(managed, sid)

    if not managed:
        state.pop(SECTION, None)
    if not changed:
        debug(f"All {SECTION} keys up to date", Color.BLUE)
    return success


# --------------------------------------------------------------------------
# Config-dict adapters used by cli/diff
# --------------------------------------------------------------------------


def has_work(raw, state: Optional[Dict] = None) -> bool:
    return raw is not None or bool(_managed(state or {}))


def install_ini(
    raw,
    state: Optional[Dict] = None,
    persist: Callable[[], None] = lambda: None,
    backends: Optional[Dict[str, Backend]] = None,
) -> bool:
    entries, errors = parse(raw)
    for err in errors:
        log(f"{SECTION}: {err}", Color.RED)
    if errors:
        return False
    backends = available_backends() if backends is None else backends
    return apply(entries, {} if state is None else state, backends, persist)


def diff_ini(
    raw, state: Optional[Dict] = None, backends: Optional[Dict[str, Backend]] = None
) -> List[str]:
    entries, errors = parse(raw)
    if errors:
        return [f"  ! {err}" for err in errors]
    backends = available_backends() if backends is None else backends
    return preview(entries, state or {}, backends)
