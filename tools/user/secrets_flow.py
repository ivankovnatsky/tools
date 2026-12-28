"""Wire sops and templates to tools' state file, shared by deploy and diff.

The providers themselves take parsed resources and injected callables;
this module is the only place that knows their state keys and how the
two sections feed each other.
"""

import copy
import dataclasses
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Mapping, Optional, Set, Tuple

from tools import fsutil, util
from tools.log import Color, log
from tools.state import ROOT_KEY
from tools.user import git_repos, sops, templates


@dataclass
class RunReport:
    """What changed this deploy, for dependents (a future launchd section)."""

    changed: Dict[str, List[str]] = field(default_factory=dict)  # section -> names
    failed_secrets: Tuple[str, ...] = ()
    notify: List[Tuple[str, str]] = field(default_factory=list)  # (target, "section/name")
    # User templates pending on a secret root's phase writes: not rendered yet.
    awaiting_root: List[str] = field(default_factory=list)


def _installed(state: Dict, section: str) -> Dict[str, Dict]:
    return dict(state.get(section, {}).get("installed", {}) or {})


def _norm(path: str) -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


_link_key = fsutil.canonical_path
_tree_key = fsutil.canonical_real


class Ownership(dict):
    """Paths file-writing sections must refuse, mapped to the reason.

    The dict items are paths claimed by more than one of files, sops and
    templates. Lookups also refuse a path that is, or resolves through, a
    symlink managed by `links`/`skills`, or that lies inside a directory
    `skills` manages, or inside what a managed link points at; those are
    reported but not listed as items. Both sides compare in one canonical
    form (``fsutil.canonical_path``/``canonical_real``); items and messages
    keep the paths as spelled.
    """

    def __init__(
        self,
        exact=(),
        links: Optional[Dict[str, str]] = None,
        trees=None,
        repos=(),
        clone_pending: bool = False,
    ):
        super().__init__(exact)
        self._exact = {_link_key(p): reason for p, reason in dict(exact).items()}
        self.links = {_link_key(p): (p, owner) for p, owner in (links or {}).items()}
        self.trees = {_tree_key(p): (p, owner) for p, owner in (trees or {}).items()}
        self.repos = {_tree_key(p): p for p in repos}
        self.clone_pending = clone_pending
        # State-only `files:` directories holding another section's path (canonical keys).
        self.release_dirs: Set[str] = set()
        # Every file-writing section's declared or tracked paths (canonical key -> sections).
        self.claims: Dict[str, Set[str]] = {}
        # Root's run: also refuse paths root must not write or remove (`root_target_error`).
        self.root = False

    def __bool__(self) -> bool:
        return bool(len(self) or self.links or self.trees or self.repos or self.root)

    def for_files(self) -> "Ownership":
        """The same claims without the root-safety refusal: system `files` refuses
        unsafe paths itself, as errors."""
        other = copy.copy(self)
        other.root = False
        return other

    def refuse(self, path: str, reason: str) -> None:
        self._exact.setdefault(_link_key(_norm(path)), reason)

    def reason(self, path: str) -> Optional[str]:
        n = _norm(path)
        exact = self._exact.get(_link_key(n))
        if exact is not None:
            return exact
        return self.managed_reason(n) or self.repo_reason(n)

    def repo_reason(self, path: str) -> Optional[str]:
        """Why a write to ``path`` would pre-empt or break a gitRepos clone.

        Checked at write time; ``clone_pending`` means the clone is still to come.
        """
        if not self.repos:
            return None
        real = _tree_key(path)
        for root, dest in self.repos.items():
            if not fsutil.is_within(real, root):
                continue
            if real == root:
                return f"the gitRepos checkout {dest}"
            if git_repos.is_checkout(dest):
                continue
            if os.path.lexists(dest) and not git_repos._is_empty_dir(dest):
                return f"inside gitRepos checkout {dest}, which is not a git checkout"
            if not self.clone_pending:
                return f"inside gitRepos checkout {dest}, which is not cloned yet"
        return None

    def awaiting_clone(self, path: str) -> Optional[str]:
        """Why ``path`` may be missing now but present by the time it is
        read: it lies in a gitRepos destination that is still to be cloned."""
        if not self.clone_pending:
            return None
        real = _tree_key(path)
        for root, dest in self.repos.items():
            if fsutil.is_within(real, root) and (
                not os.path.lexists(dest) or git_repos._is_empty_dir(dest)
            ):
                return f"arrives with the gitRepos clone of {dest}"
        return None

    def managed_reason(self, path: str) -> Optional[str]:
        """Why ``path`` is under `links`/`skills` management, ignoring claims.

        Removals check only this: a state-only claim must still free itself.
        """
        n = _norm(path)
        if self.root:
            from tools.user.files import root_target_error

            unsafe = root_target_error(n)
            if unsafe:
                return f"unsafe for root to write or remove ({unsafe})"
        if not self.links and not self.trees:
            return None
        current = n
        while True:
            key = _link_key(current)
            if key in self.links:
                spelled, owner = self.links[key]
                if current == n:
                    return f"a symlink managed by {owner}"
                return f"under {spelled}, a symlink managed by {owner}"
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        real = _tree_key(n)
        for root, (spelled, owner) in self.trees.items():
            if fsutil.is_within(real, root):
                return f"inside {spelled}, {owner}"
        return None

    def claimed_by(self, path: str) -> Optional[str]:
        """Sections (files, sops, templates, env, fetch) declaring or tracking ``path``."""
        sections = self.claims.get(_link_key(_norm(path)))
        return " and ".join(sorted(sections)) if sections else None

    def __contains__(self, path) -> bool:
        return isinstance(path, str) and self.reason(path) is not None

    def __getitem__(self, path):
        reason = self.reason(path) if isinstance(path, str) else None
        if reason is None:
            raise KeyError(path)
        return reason

    def get(self, path, default=None):
        reason = self.reason(path) if isinstance(path, str) else None
        return default if reason is None else reason


def _link_owned_paths(links_raw, skills_raw, state: Dict, config_dir: str):
    from tools.user import links as links_section
    from tools.user import skills as skills_section

    link_paths: Dict[str, str] = {}
    trees: Dict[str, str] = {}
    pointee = "the target of a symlink managed by links"
    for path, record in (state.get("links") or {}).items():
        link_paths[_norm(path)] = "links"
        source = record.get("source") if isinstance(record, dict) else None
        if isinstance(source, str) and source:
            trees.setdefault(_norm(source), pointee)
    desired, _errors = links_section.resolve([] if links_raw is None else links_raw)
    for path, source in desired.items():
        link_paths[_norm(path)] = "links"
        trees.setdefault(_norm(source), pointee)

    managed = "a directory managed by skills"
    for path in state.get("skills", {}).get("installed", {}) or {}:
        trees[_norm(path)] = managed
    if isinstance(skills_raw, Mapping) and skills_raw:
        try:
            desired, _errors, pending = skills_section.resolve(skills_raw, config_dir)
            trees[_norm(skills_section.cache_dir_for(skills_raw))] = managed
            copies = skills_section.pending_paths(skills_raw, pending)
        except (AttributeError, TypeError, ValueError, OSError):
            # The skills section reports its own config errors; state still guards.
            desired, copies = {}, []
        for path in [*desired, *copies]:
            trees[_norm(path)] = managed
    return link_paths, trees


# The sections _movable moves records between.
MOVE_SECTIONS = frozenset({"files", "fetch", "sops", "templates"})


def _movable():
    """Sections a path can move between: name -> (state store, module).

    Each module defines record_unmodified, record_for and record_secret.
    """
    from tools.user import fetch, files

    return {
        "files": (lambda st: st.setdefault("files", {}), files),
        "fetch": (lambda st: st.setdefault("fetch", {}), fetch),
        "sops": (lambda st: st.setdefault("sops", {}).setdefault("installed", {}), sops),
        "templates": (
            lambda st: st.setdefault("templates", {}).setdefault("installed", {}),
            templates,
        ),
    }


def _declared(files_entries, sops_raw, templates_raw, config_dir, fetch_raw=None, system=False):
    """section -> [(path, name)] declared now, or None on any config error."""
    from tools.user import fetch
    from tools.user.files import _resolve_entries

    entries, files_errors = _resolve_entries(files_entries or [], config_dir, system)
    parsed_sops = sops.parse_sops(sops_raw)
    tmpls, tmpl_errors = templates.parse_templates(templates_raw, *parsed_sops.secrets_dir())
    fetched, fetch_errors = fetch.parse(fetch_raw)
    if files_errors or parsed_sops.errors or tmpl_errors or fetch_errors:
        return None
    return {
        "files": [(e.target, "") for e in entries if not e.directory],
        "fetch": [(e.target, "") for e in fetched],
        "sops": [(x.path, x.name) for x in parsed_sops.secrets],
        "templates": [(t.target, t.name) for t in tmpls],
    }


def move_between_sections(
    state: Dict,
    *,
    files_entries=None,
    sops_raw=None,
    templates_raw=None,
    config_dir: str = ".",
    fetch_raw=None,
    system: bool = False,
) -> List[str]:
    """Move state records of paths whose owner changed in config.

    When exactly one movable section declares a path that another only tracks
    in state, the record moves to the declaring section so it adopts the file
    instead of both refusing it. Only a file still as tools wrote it moves (a
    missing one just drops the record); an edited one keeps its record and
    stays refused. Skipped while any of them has config errors. Mutates
    ``state`` and returns ``"<path> (<from> -> <to>)"`` per move.
    """
    # ``system``: root's records, against system `files` entries.
    declared_by = _declared(files_entries, sops_raw, templates_raw, config_dir, fetch_raw, system)
    if declared_by is None:
        return []
    declared: Dict[str, Tuple[str, str, str]] = {}  # key -> (section, path, name)
    counts: Dict[str, int] = {}
    for section, items in declared_by.items():
        for path, name in items:
            if isinstance(path, str) and path:
                key = _link_key(path)
                counts[key] = counts.get(key, 0) + 1
                declared[key] = (section, path, name)

    sections = _movable()
    stores = {name: store(state) for name, (store, _) in sections.items()}
    moved: List[str] = []
    for old, (_, old_mod) in sections.items():
        for path, record in list(stores[old].items()):
            key = _link_key(path) if isinstance(path, str) and path else None
            if key not in declared or counts[key] > 1:
                continue
            new, new_path, name = declared[key]
            if new == old or not isinstance(record, dict) or record.get("dir"):
                continue
            if os.path.lexists(path):
                if not old_mod.record_unmodified(path, record):
                    continue
                new_mod = sections[new][1]
                stores[new][new_path] = new_mod.record_for(
                    path, name, old_mod.record_secret(record)
                )
            del stores[old][path]
            moved.append(f"{new_path} ({old} -> {new})")
    return moved


def ownership_conflicts(
    *,
    files_entries=None,
    sops_raw=None,
    templates_raw=None,
    links_raw=None,
    skills_raw=None,
    state: Optional[Dict] = None,
    config_dir: str = ".",
    git_repos_raw=None,
    clone_pending: bool = False,
    env_raw=None,
    fetch_raw=None,
    system: bool = False,
    nix_raw=None,
) -> Ownership:
    """Paths every file-writing section (files, sops, templates, env, fetch, nix) refuses.

    A path claimed by more than one of them, declared now or tracked in
    state, is refused by all, so two owners never overwrite each other. A
    claim that exists only in state frees itself: its owner removes or
    forgets it on that deploy. Symlinks and directories that `links` and
    `skills` manage are refused too, including writes through them, as
    are paths inside a ``gitRepos`` destination that is not a checkout
    (``clone_pending``: the clone happens before the write).

    ``system``: `files` claims come from its system entries (root's run).
    """
    state = state or {}
    claims: Dict[str, Set[str]] = {}
    spelled: Dict[str, str] = {}

    def claim(path, section: str) -> None:
        if isinstance(path, str) and path:
            key = _link_key(path)
            claims.setdefault(key, set()).add(section)
            spelled.setdefault(key, _norm(path))

    from tools.user.files import _resolve_entries

    parsed_sops = sops.parse_sops(sops_raw)
    secrets_root = parsed_sops.secrets_dir()[0]
    private_mode: Dict[str, str] = {}
    directories: Set[str] = set()
    tracked_dirs: Set[str] = set()
    for entry in _resolve_entries(files_entries or [], config_dir, system)[0]:
        claim(entry.target, "files")
        if not entry.directory:
            continue
        directories.add(_link_key(entry.target))
        if (
            secrets_root
            and entry.mode not in (None, fsutil.SECRETS_DIR_MODE)
            and fsutil.is_within(
                fsutil.canonical_real(entry.target), fsutil.canonical_real(secrets_root)
            )
        ):
            private_mode[_norm(entry.target)] = (
                f"inside secretsDir, whose directories stay "
                f"{oct(fsutil.SECRETS_DIR_MODE)}; drop mode or move it"
            )
    for path, record in (state.get("files", {}) or {}).items():
        claim(path, "files")
        if isinstance(record, dict) and record.get("dir") and isinstance(path, str) and path:
            tracked_dirs.add(_link_key(path))
    for secret in sops.parse_sops(sops_raw).secrets:
        claim(secret.path, "sops")
    for path in state.get("sops", {}).get("installed", {}) or {}:
        claim(path, "sops")
    for tmpl in templates.parse_templates(templates_raw, *sops.parse_sops(sops_raw).secrets_dir())[
        0
    ]:
        claim(tmpl.target, "templates")
    for path in state.get("templates", {}).get("installed", {}) or {}:
        claim(path, "templates")
    if env_raw is not None:
        from tools.user import env as env_section

        spec, _errors = env_section.parse(env_raw)
        for path in spec.files() if spec else ():
            claim(path, "env")
    for path in state.get("env", {}).get("files", {}) or {}:
        claim(path, "env")
    from tools.user import fetch

    for path in fetch.targets(fetch_raw):
        claim(path, "fetch")
    for path in state.get("fetch") or {}:
        claim(path, "fetch")
    from tools.user import nix

    if nix.owns_settings(nix_raw, state):
        claim(nix.CUSTOM_CONF, "nix")
    exact = {
        spelled[path]: "claimed by " + " and ".join(sorted(sections))
        for path, sections in claims.items()
        if len(sections) > 1
    }
    # A managed file may not be a directory on another managed file's path,
    # unless it is a `files:` directory entry, declared or known only from state.
    # A state-only one holding another section's path is released, not removed.
    tracked_dirs -= directories
    release_dirs: Set[str] = set()
    for key in claims:
        child, anc = key, os.path.dirname(key)
        while anc != child:
            if anc in tracked_dirs and claims[key] - {"files"}:
                release_dirs.add(anc)
            if anc in claims and anc not in directories and anc not in tracked_dirs:
                exact.setdefault(
                    spelled[key],
                    f"inside {spelled[anc]}, which {' and '.join(sorted(claims[anc]))} manages",
                )
                exact.setdefault(
                    spelled[anc],
                    f"a parent of {spelled[key]}, which "
                    f"{' and '.join(sorted(claims[key]))} manages",
                )
                break
            child, anc = anc, os.path.dirname(anc)
    for path, reason in private_mode.items():
        exact.setdefault(path, reason)
    link_paths, trees = _link_owned_paths(links_raw, skills_raw, state, config_dir)
    repos = [_norm(d) for d in _mapping(git_repos_raw) if isinstance(d, str) and d]
    ownership = Ownership(exact, link_paths, trees, repos, clone_pending)
    ownership.release_dirs = release_dirs
    ownership.claims = claims
    return ownership


def _mapping(raw) -> Mapping:
    return raw if isinstance(raw, Mapping) else {}


def _private_dirs(state: Dict, system: bool = False) -> list:
    """Directories tools created inside secretsDir; their mode is re-asserted each run.

    Not as root (``system``): the records live in the user-writable state file."""
    if system:
        return []
    dirs = state.setdefault("sops", {}).setdefault("createdDirs", [])
    dirs[:] = [d for d in dirs if isinstance(d, str) and os.path.isdir(d)]
    fsutil.fix_private_dirs(dirs)
    return dirs


EARLY, LATE = "early", "late"


def paths_in_repos(git_repos_raw, sops_raw, templates_raw) -> Set[str]:
    """Declared sops/templates paths inside a ``gitRepos`` destination, plus
    secrets decrypted from a ``sopsFile`` inside one, and templates using
    such a secret, so each runs after what it needs exists.

    Taken before any clone: a checkout may bring in symlinks that move them.
    """
    roots = [_tree_key(_norm(d)) for d in _mapping(git_repos_raw) if isinstance(d, str) and d]
    if not roots:
        return set()
    parsed = sops.parse_sops(sops_raw)
    tmpls, _errors = templates.parse_templates(templates_raw, *parsed.secrets_dir())
    paths = [s.path for s in parsed.secrets] + [t.target for t in tmpls]

    def in_repo(path: str) -> bool:
        return any(fsutil.is_within(_tree_key(path), r) for r in roots)

    inside = {p for p in paths if in_repo(p)}
    inside |= {s.path for s in parsed.secrets if s.sops_file and in_repo(s.sops_file)}
    late_secrets = {s.name for s in parsed.secrets if s.path in inside}
    if late_secrets:
        inside |= {t.target for t in tmpls if templates.secret_refs(t) & late_secrets}
    return inside


def _lookup_records(state: Dict, system: bool, user_state: Optional[Dict]) -> Dict:
    """sops records that vouch for a generated secret a template reads from disk: this
    run's, plus the other run's (root's live under `system` in the user's state)."""
    if system:
        other = user_state or {}
    else:
        other = state.get(ROOT_KEY) if isinstance(state.get(ROOT_KEY), dict) else {}
    return {**_installed(other, "sops"), **_installed(state, "sops")}


def is_system_path(path: str) -> bool:
    """A secret or template path the invoking user cannot write (the `files` rule):
    root writes it under `sudo tools deploy`, the user run leaves it alone."""
    from tools.user.files import is_system_entry

    return is_system_entry({"target": path})


def _split(phase: Optional[str], inside, system: bool = False) -> dict:
    """plan() arguments: EARLY runs before gitRepos (paths outside every
    destination), LATE after it (paths inside, plus errors and removals).

    Only paths of one kind are selected: system ones as root (``system``), the rest
    as the user. Removals are still judged against every declared path, so neither
    run removes what the other deploys."""
    kinds: Dict[str, bool] = {}

    def kind(p: str) -> bool:
        if p not in kinds:
            kinds[p] = is_system_path(p) == system
        return kinds[p]

    # Root replaces a file another uid owns, as system `files` does.
    extra = {"replace_foreign": True} if system else {}
    # The other run's templates are neither rendered nor judged here.
    extra["ignore"] = lambda p: not kind(p)
    if phase is None:
        return {"select": kind, "tail": True, **extra}
    if phase == EARLY:
        return {"select": lambda p: p not in inside and kind(p), "tail": False, **extra}
    return {"select": lambda p: p in inside and kind(p), "tail": True, **extra}


def _merge(report: RunReport, section: str, names: List[str], phase) -> None:
    if phase == LATE:
        report.changed[section] = report.changed.get(section, []) + names
    else:
        report.changed[section] = names


def deploy_sops(
    raw,
    state: Dict,
    report: RunReport,
    decryptor: Optional[sops.Decryptor] = None,
    conflicts: Optional[Mapping[str, str]] = None,
    *,
    phase: Optional[str] = None,
    inside=frozenset(),
    system: bool = False,
    restarts_state: Optional[Dict] = None,
):
    """``system``: root's run of the system paths (see `deploy_system`); restartUnits
    owed go to ``restarts_state`` (default ``state``)."""
    parsed = sops.parse_sops(raw)
    installed = _installed(state, "sops")
    p = sops.plan(
        parsed,
        installed,
        decryptor or sops.Decryptor(parsed.settings),
        conflicts=conflicts,
        **_split(phase, inside, system),
    )
    if not system and phase != EARLY:
        _note_system("sops", [s.path for s in parsed.secrets])
    res = sops.apply(p, parsed.settings, installed, _private_dirs(state, system))
    state.setdefault("sops", {})["installed"] = installed
    _merge(report, "sops", [s.name for s in res.changed], phase)
    failed = tuple(res.failed)
    report.failed_secrets = report.failed_secrets + failed if phase == LATE else failed
    notify = [(n, f"sops/{s.name}") for s in res.rewritten for n in s.notify]
    report.notify += notify
    add_pending_restarts(state if restarts_state is None else restarts_state, notify)
    return res.success


def deploy_templates(
    raw,
    sops_raw,
    state: Dict,
    report: RunReport,
    conflicts: Optional[Mapping[str, str]] = None,
    decryptor: Optional[sops.Decryptor] = None,
    *,
    phase: Optional[str] = None,
    inside=frozenset(),
    system: bool = False,
    restarts_state: Optional[Dict] = None,
) -> bool:
    parsed_sops = sops.parse_sops(sops_raw)
    tmpls, errors = templates.parse_templates(raw, *parsed_sops.secrets_dir())
    installed = _installed(state, "templates")
    lookup = sops.make_lookup(
        parsed_sops,
        decryptor=decryptor or sops.Decryptor(parsed_sops.settings),
        failed=report.failed_secrets,
        installed=_lookup_records(state, system, restarts_state),
        awaits_root=None if system else is_system_path,
    )
    p = templates.plan(
        tmpls,
        errors,
        installed,
        lookup,
        conflicts=conflicts,
        pending_errors=(sops.SecretUnavailable,),
        **_split(phase, inside, system),
    )
    if not system and phase != EARLY:
        _note_system("templates", [t.target for t in tmpls if not t.skip])
    res = templates.apply(p, installed, parsed_sops.secrets_dir()[0], _private_dirs(state, system))
    state.setdefault("templates", {})["installed"] = installed
    _merge(report, "templates", [t.name for t in res.changed], phase)
    report.awaiting_root += res.awaiting_root
    _record_awaiting(state, {ch.template.name for ch in p.changes}, res.awaiting_root)
    notify = [(n, f"templates/{t.name}") for t in res.rewritten for n in t.notify]
    report.notify += notify
    # In state at once, so a later failure or an interrupt still restarts them next run.
    add_pending_restarts(state if restarts_state is None else restarts_state, notify)
    # In state at once, so a later phase failing or an interrupt still retries them.
    util.add_pending_hooks(
        state, "templates", {t.on_change: [t.target] for t in res.changed if t.on_change}
    )
    return res.success


def template_hooks(raw, skipped: bool = False, system: Optional[bool] = None, sops_raw=None) -> set:
    """Every onChange in the raw templates config, parseable or not.

    Templates with ``skip: true`` or a path on an unmounted volume count only with
    ``skipped`` (and then only they do). With ``system``, only one run's templates count:
    root's (system paths) or the user's, so neither retries the other's commands; a
    template without ``path`` is judged by its default in ``sops_raw``'s secretsDir.
    """
    if not isinstance(raw, Mapping):
        return set()
    secrets_dir = sops.parse_sops(sops_raw).secrets_dir()[0] if system is not None else None
    return {
        s["onChange"]
        for name, s in raw.items()
        if isinstance(s, Mapping)
        and isinstance(s.get("onChange"), str)
        and (
            _template_skipped(s)
            or (system is not None and _template_path(name, s, secrets_dir) is None)
        )
        == skipped
        and (system is None or _template_owned(name, s, system, secrets_dir))
    }


def _template_path(name, spec: Mapping, secrets_dir: Optional[str]) -> Optional[str]:
    """The template's path, its default in ``secrets_dir`` when it has none, or None."""
    path = spec.get("path")
    if path is None and secrets_dir and isinstance(name, str):
        path = os.path.join(secrets_dir, "rendered", name)
    return path if isinstance(path, str) and path else None


def _template_owned(name, spec: Mapping, system: bool, secrets_dir: Optional[str]) -> bool:
    """Whether root's run (``system``) or the user's owns this template. One that can't
    be classified (no usable path, or on an unmounted volume): both keep it, so its
    pending hook stays held."""
    path = _template_path(name, spec, secrets_dir)
    if path is None or fsutil.unmounted_volume(path):
        return True
    return is_system_path(path) == system


def _template_skipped(spec: Mapping) -> bool:
    if spec.get("skip") is True:
        return True
    path = spec.get("path")
    return isinstance(path, str) and bool(path and fsutil.unmounted_volume(path))


def run_template_hooks(raw, state: Dict, system: bool = False, sops_raw=None) -> bool:
    """Templates' onChange commands, once after every phase has written: the user's, or
    root's (``system``, against root's records)."""
    return settle_template_hooks(state, *_own_template_hooks(raw, system, sops_raw))


def _own_template_hooks(raw, system: bool, sops_raw=None) -> Tuple[set, set]:
    return (
        template_hooks(raw, system=system, sops_raw=sops_raw),
        template_hooks(raw, skipped=True, system=system, sops_raw=sops_raw),
    )


def settle_template_hooks(state: Dict, declared: set, held: set) -> bool:
    return util.settle_hooks(state, "templates", {}, declared, held)


def plan_sops(
    raw,
    state: Dict,
    decryptor: Optional[sops.Decryptor] = None,
    conflicts: Optional[Mapping[str, str]] = None,
    *,
    phase: Optional[str] = None,
    inside=frozenset(),
    system: bool = False,
) -> sops.Plan:
    parsed = sops.parse_sops(raw)
    return sops.plan(
        parsed,
        _installed(state, "sops"),
        decryptor or sops.Decryptor(parsed.settings),
        conflicts=conflicts,
        **_split(phase, inside, system),
    )


def failed_secrets(p: sops.Plan) -> Tuple[str, ...]:
    """Secrets deploy would report failed for this plan (before any write)."""
    return tuple(ch.secret.name for ch in p.changes if ch.action == "error")


def diff_sops(
    raw,
    state: Dict,
    decryptor: Optional[sops.Decryptor] = None,
    conflicts: Optional[Mapping[str, str]] = None,
) -> List[str]:
    return sops.describe(plan_sops(raw, state, decryptor, conflicts))


def diff_templates(
    raw,
    sops_raw,
    state: Dict,
    decryptor: Optional[sops.Decryptor] = None,
    conflicts: Optional[Mapping[str, str]] = None,
    failed: Tuple[str, ...] = (),
    *,
    phase: Optional[str] = None,
    inside=frozenset(),
    system: bool = False,
    user_state: Optional[Dict] = None,
) -> List[str]:
    """``failed``: the sops plan's failed secrets when sops runs too, as in deploy.
    ``user_state``: the user's whole state, for root's run (``system``)."""
    parsed_sops = sops.parse_sops(sops_raw)
    tmpls, errors = templates.parse_templates(raw, *parsed_sops.secrets_dir())
    lookup = sops.make_lookup(
        parsed_sops,
        decryptor=decryptor or sops.Decryptor(parsed_sops.settings),
        failed=failed,
        installed=_lookup_records(state, system, user_state),
        awaits_root=None if system else is_system_path,
    )
    p = templates.plan(
        tmpls,
        errors,
        _installed(state, "templates"),
        lookup,
        conflicts=conflicts,
        pending_errors=(sops.SecretUnavailable,),
        **_split(phase, inside, system),
    )
    rows = templates.describe(p)
    if phase != EARLY:
        declared = template_hooks(raw, system=system, sops_raw=sops_raw)
        listed = {
            ch.template.on_change for ch in p.changes if ch.action in ("create", "update", "chmod")
        }
        rows += [
            f"  ~ run onChange: {cmd} (failed last deploy)"
            for cmd in util.pending_hooks(state, "templates", declared)
            if cmd not in listed
        ]
    return rows


SYSTEM_HINT = "run sudo tools deploy --scope sops --scope templates"


def _note_system(section: str, paths) -> None:
    """As the user without sudo: one note for missing system paths left to root."""
    from tools import privilege

    if privilege.UNDER_SUDO:
        return
    missing = []
    for path in paths:
        if not is_system_path(path):
            continue
        try:
            os.lstat(path)
        except FileNotFoundError:
            missing.append(path)
        except OSError:
            pass  # root-only directory: the user cannot tell
    if missing:
        log(
            f"{section}: {len(missing)} system path(s) missing ({', '.join(missing)}); "
            f"{SYSTEM_HINT}",
            Color.YELLOW,
        )


def _system_declared(sops_raw, templates_raw) -> List[str]:
    parsed = sops.parse_sops(sops_raw)
    tmpls, _errors = templates.parse_templates(templates_raw, *parsed.secrets_dir())
    return [s.path for s in parsed.secrets] + [t.target for t in tmpls]


def has_system_work(sops_raw, templates_raw, state: Dict) -> bool:
    """Root's sops/templates run: a declared path is a system path, or root tracks one."""
    if _installed(state, "sops") or _installed(state, "templates"):
        return True
    return any(is_system_path(p) for p in _system_declared(sops_raw, templates_raw))


def root_conflicts(config: Mapping, config_dir: str, state: Dict) -> Ownership:
    """Paths root's `files`, `sops` and `templates` refuse: claimed twice (system `files`
    entries, every secret and template, root's records), unsafe for root
    (`root_target_error`)."""
    sops_raw, templates_raw = config.get("sops"), config.get("templates")
    own = ownership_conflicts(
        files_entries=config.get("files"),
        sops_raw=sops_raw,
        templates_raw=templates_raw,
        state=state,
        config_dir=config_dir,
        system=True,
        nix_raw=config.get("nix"),
    )
    own.root = True
    return own


def _root_defaults(sops_raw, templates_raw):
    """Copies of both sections where system secrets and templates without ``owner`` or
    ``group`` get root (0), so root reconciles ownership as sops-nix's root:root default."""

    def fill(raw, key, names):
        if not isinstance(raw, Mapping):
            return raw
        entries = raw if key is None else raw.get(key)
        if not isinstance(entries, Mapping):
            return raw
        entries = dict(entries)
        for name in names:
            spec = entries.get(name)
            spec = {} if spec is None else spec
            if isinstance(spec, Mapping):
                entries[name] = {"owner": 0, "group": 0, **spec}
                for k in ("owner", "group"):
                    if entries[name][k] is None:
                        entries[name][k] = 0
        return entries if key is None else {**raw, key: entries}

    parsed = sops.parse_sops(sops_raw)
    tmpls, _errors = templates.parse_templates(templates_raw, *parsed.secrets_dir())
    sops_raw = fill(sops_raw, "secrets", [s.name for s in parsed.secrets if is_system_path(s.path)])
    templates_raw = fill(templates_raw, None, [t.name for t in tmpls if is_system_path(t.target)])
    return sops_raw, templates_raw


def _unsafe_binary(
    path: str,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    readlink: Callable[[str], str] = os.readlink,
    uid: Optional[int] = None,
    acl: Optional[Callable[[list], Optional[str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """(why root must not run ``path``, the resolved file it checked) even with
    allowUserOwnedBinary, which waives only root ownership; root runs that resolved
    file, so a symlink swapped after the check is not followed. Resolving symlinks
    hop by hop, every component (links, dirs and the file) must be owned by root or
    the invoking user (``uid``); dirs must not be world-writable (except root-owned
    sticky ones such as /tmp) or group-writable by a group other than wheel/admin
    (Homebrew's prefix is admin group-writable; admins can sudo anyway); the file
    must be regular and writable only by its owner; no ACL may grant more (``acl``,
    default `privilege.acl_error` for the real filesystem)."""
    import grp
    import stat as stat_mod

    from tools import privilege

    if not os.path.isabs(path):
        return "is not an absolute path", None
    if uid is None:
        try:
            uid = privilege.invoker().uid
        except privilege.SudoUserError as e:
            return f"cannot be checked ({e})", None
    if acl is None and lstat is os.lstat:
        acl = privilege.acl_error
    owners = {0, uid}
    groups = {0}
    try:
        groups.add(grp.getgrnam("admin").gr_gid)
    except KeyError:
        pass

    def dir_error(current: str, st) -> Optional[str]:
        if not stat_mod.S_ISDIR(st.st_mode):
            return f"is below {current}, which is not a directory"
        if st.st_uid == 0 and st.st_mode & stat_mod.S_ISVTX:
            return None
        if st.st_mode & 0o002 or (st.st_mode & 0o020 and st.st_gid not in groups):
            return f"is in {current}, which others can write"
        return None

    checked = ["/"]

    def result(error: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        return error, None

    try:
        current = "/"
        st = lstat(current)
        error = dir_error(current, st) or (
            None if st.st_uid in owners else f"is in {current}, owned by uid {st.st_uid}"
        )
        if error:
            return result(error)
        parts = [c for c in path.split(os.sep) if c]
        hops = 0
        while parts:
            name = parts.pop(0)
            if name == ".":
                continue
            if name == "..":
                current = os.path.dirname(current)
                continue
            entry = os.path.join(current, name)
            st = lstat(entry)
            if st.st_uid not in owners:
                return result(f"has {entry} owned by uid {st.st_uid}")
            if stat_mod.S_ISLNK(st.st_mode):
                hops += 1
                if hops > 40:
                    return result("has too many symlinks")
                target = readlink(entry)
                if os.path.isabs(target):
                    current = "/"
                parts = [c for c in target.split(os.sep) if c] + parts
                continue
            if parts:
                error = dir_error(entry, st)
                if error:
                    return result(error)
                checked.append(entry)
                current = entry
                continue
            if not stat_mod.S_ISREG(st.st_mode):
                return result("is not a regular file")
            if st.st_mode & 0o022:
                return result("is group/world-writable")
            checked.append(entry)
            error = acl(list(dict.fromkeys(checked))) if acl else None
            return (error, None) if error else (None, entry)
        return result("is not a regular file")
    except OSError as e:
        return result(f"cannot be checked ({e})")


def _root_decryptor(sops_raw) -> sops.Decryptor:
    """The decryptor root uses. A configured ``binary`` must be root-only, or every
    secret root would decrypt fails (others still deploy), unless
    ``allowUserOwnedBinary`` accepts it with a warning. As root, HOME is root's, so
    sops (and gpg) never write in the user's home; keys come from ``age.keyFile`` and
    ``age.sshKeyPaths``."""
    import pwd

    from tools import privilege

    settings = sops.parse_sops(sops_raw).settings
    refused = None
    if settings.binary and not privilege.root_only(settings.binary):
        unsafe = resolved = None
        if settings.allow_user_owned_binary:
            unsafe, resolved = _unsafe_binary(settings.binary)
        if unsafe:
            refused = f"sops.binary {settings.binary} {unsafe}; root will not run it"
        elif settings.allow_user_owned_binary:
            log(
                f"sops: root runs {resolved}, which is not root-only (sops.allowUserOwnedBinary)",
                Color.YELLOW,
            )
            settings = dataclasses.replace(settings, binary=resolved)
        else:
            refused = (
                f"sops.binary {settings.binary} is not root-only (root-owned, not "
                f"group/world-writable); root will not run it (sops.allowUserOwnedBinary "
                f"accepts it)"
            )
    env = dict(os.environ)
    if os.geteuid() == 0:
        env["HOME"] = pwd.getpwuid(0).pw_dir
    return sops.Decryptor(settings, env=env, refused=refused)


def move_root_records(config: Mapping, config_dir: str, state: Dict) -> List[str]:
    """`move_between_sections` on root's records (system `files`, sops, templates), only
    while sops or templates have system work; leaves no empty stores behind."""
    if not has_system_work(config.get("sops"), config.get("templates"), state):
        return []
    before = set(state)
    moves = move_between_sections(
        state,
        files_entries=config.get("files"),
        sops_raw=config.get("sops"),
        templates_raw=config.get("templates"),
        config_dir=config_dir,
        system=True,
    )
    for key in set(state) - before:
        value = state[key]
        if isinstance(value, dict) and not any(value.values()):
            del state[key]
    return moves


def deploy_system(
    config: Mapping,
    config_dir: str,
    state: Dict,
    active,
    restarts_state: Optional[Dict] = None,
    conflicts: Optional[Ownership] = None,
    mark: bool = True,
    defer: Optional[list] = None,
) -> bool:
    """As root: write the system secrets and templates with their owner, group and mode,
    and remove those dropped, against root's records ``state``. Decrypts with the same
    `sops.age` keys as the user run. restartUnits owed are recorded in
    ``restarts_state`` (the user's state, where the restart sections read them).
    ``mark``: a full run (no --only) that may write a system secretsDir's marker.
    System templates' onChange hooks run after the templates are written, or with
    ``defer``, a callable that runs them (returning success) is appended there."""
    conflicts = root_conflicts(config, config_dir, state) if conflicts is None else conflicts
    # Classified before writing, as root's `files` does.
    hooks = _own_template_hooks(config.get("templates"), True, config.get("sops"))
    sops_raw, templates_raw = _root_defaults(config.get("sops"), config.get("templates"))
    decryptor = _root_decryptor(sops_raw)
    report = RunReport()
    ok = True
    if "sops" in active:
        ok &= deploy_sops(
            sops_raw,
            state,
            report,
            decryptor,
            conflicts,
            system=True,
            restarts_state=restarts_state,
        )
    if "templates" in active:
        ok &= deploy_templates(
            templates_raw,
            sops_raw,
            state,
            report,
            conflicts,
            decryptor,
            system=True,
            restarts_state=restarts_state,
        )
    if (
        ok
        and mark
        and "sops" in active
        and ("templates" in active or not templates_raw)
        and (restarts_state is None or rendered_in_state(sops_raw, templates_raw, restarts_state))
    ):
        ok &= mark_rendered(sops_raw, system=True)
    for line in format_notify(report):
        log(line, Color.YELLOW)
    if "templates" in active:
        settle = lambda: settle_template_hooks(state, *hooks)  # noqa: E731
        if defer is None:
            ok &= settle()
        else:
            defer.append(settle)
    return ok


def diff_system(
    config: Mapping,
    config_dir: str,
    state: Dict,
    active,
    conflicts: Optional[Ownership] = None,
    user_state: Optional[Dict] = None,
) -> List[Tuple[str, List[str]]]:
    """As root: `deploy_system`'s diff rows per section (``user_state``: the user's whole
    state)."""
    conflicts = root_conflicts(config, config_dir, state) if conflicts is None else conflicts
    sops_raw, templates_raw = _root_defaults(config.get("sops"), config.get("templates"))
    decryptor = _root_decryptor(sops_raw)
    sections: List[Tuple[str, List[str]]] = []
    failed: Tuple[str, ...] = ()
    if "sops" in active:
        p = plan_sops(sops_raw, state, decryptor, conflicts, system=True)
        failed = failed_secrets(p)
        sections.append(("sops", sops.describe(p)))
    if "templates" in active:
        rows = diff_templates(
            templates_raw,
            sops_raw,
            state,
            decryptor,
            conflicts,
            failed,
            system=True,
            user_state=user_state,
        )
        sections.append(("templates", rows))
    return [(name, rows) for name, rows in sections if rows]


def files_targets(entries, config_dir: str) -> List[str]:
    """Targets the current `files:` config declares (valid entries only)."""
    from tools.user.files import _resolve_entries

    resolved, _errors = _resolve_entries(entries or [], config_dir)
    return [e.target for e in resolved]


def rendered_in_state(sops_raw, templates_raw, state: Dict) -> bool:
    """Every configured secret and template is recorded as written and still exists;
    system paths are judged by root's records (under `system` in the user's state), as
    the user may not be able to see them."""
    parsed = sops.parse_sops(sops_raw)
    tmpls, errors = templates.parse_templates(templates_raw or {}, *parsed.secrets_dir())
    if parsed.errors or errors:
        return False
    root = state.get(ROOT_KEY) if isinstance(state.get(ROOT_KEY), dict) else {}
    for section, paths in (
        ("sops", [s.path for s in parsed.secrets]),
        ("templates", [t.target for t in tmpls if not t.skip]),
    ):
        for p in paths:
            if is_system_path(p):
                if p not in _installed(root, section):
                    return False
            elif not (p in _installed(state, section) and os.path.exists(p)):
                return False
    return True


def system_rendered(sops_raw, templates_raw, state: Dict) -> bool:
    """Root's records (in the user's ``state``) hold every declared system path."""
    parsed = sops.parse_sops(sops_raw)
    tmpls, _errors = templates.parse_templates(templates_raw or {}, *parsed.secrets_dir())
    root = state.get(ROOT_KEY) if isinstance(state.get(ROOT_KEY), dict) else {}
    return all(
        p in _installed(root, section)
        for section, paths in (
            ("sops", [s.path for s in parsed.secrets]),
            ("templates", [t.target for t in tmpls if not t.skip]),
        )
        for p in paths
        if is_system_path(p)
    )


AWAITING_KEY = "awaitingRoot"


def _record_awaiting(state: Dict, planned: Set[str], awaiting: List[str]) -> None:
    """Templates this run left to root's phase, kept in the user's state for
    `late_user_pass`; templates this run did not plan keep their entry."""
    store = state.setdefault("templates", {})
    old = store.get(AWAITING_KEY)
    names = {n for n in old if isinstance(n, str)} if isinstance(old, list) else set()
    names = (names - planned) | set(awaiting)
    if names:
        store[AWAITING_KEY] = sorted(names)
    else:
        store.pop(AWAITING_KEY, None)


def late_user_pass(config: Mapping, state: Dict) -> Tuple[str, ...]:
    """As root, after root's phase: the sections the user must run again, because the
    user pass before it could not finish without root's system secrets: a user template
    reads one (`SecretAwaitsRoot`), or the marker in a user-owned secretsDir waits for
    them. ``state`` is the user's whole state."""
    sops_raw, templates_raw = config.get("sops"), config.get("templates")
    parsed = sops.parse_sops(sops_raw)
    tmpls, errors = templates.parse_templates(templates_raw or {}, *parsed.secrets_dir())
    if parsed.errors or errors:
        return ()
    system = [s for s in parsed.secrets if is_system_path(s.path)]
    awaiting = (state.get("templates") or {}).get(AWAITING_KEY)
    if isinstance(awaiting, list) and {t.name for t in tmpls if not t.skip} & set(awaiting):
        return ("sops", "templates")
    if not (system or any(is_system_path(t.target) for t in tmpls if not t.skip)):
        return ()
    secrets_dir = sops.secrets_dir_kwargs(sops_raw)["secrets_dir"]
    if not secrets_dir:
        return ()
    marker = os.path.join(secrets_dir, sops.RENDERED_MARKER)
    if is_system_path(marker) or os.path.exists(marker):
        return ()
    return ("sops", "templates")


def mark_after_late_pass(config: Mapping, state: Dict) -> bool:
    """As root, after the user's late pass: mark a system secretsDir that root's phase
    could not mark while user templates still waited on it (``state``: the user's)."""
    sops_raw, templates_raw = config.get("sops"), config.get("templates")
    if not rendered_in_state(sops_raw, templates_raw, state):
        return True
    return mark_rendered(sops_raw, system=True)


def mark_rendered(sops_raw, system: bool = False) -> bool:
    """Create sops.RENDERED_MARKER in secretsDir (when a secret lives there) after sops and
    templates rendered completely; launchd's waitForSecrets waits on it. The marker
    persists across reboots like the secrets, so it gates only the first render.
    A secretsDir the user cannot write is marked by root (``system``) only."""
    secrets_dir = sops.secrets_dir_kwargs(sops_raw)["secrets_dir"]
    if not secrets_dir:
        return True
    marker = os.path.join(secrets_dir, sops.RENDERED_MARKER)
    if is_system_path(marker) != system:
        return True
    if system:
        from tools.user.files import root_target_error

        unsafe = root_target_error(marker)
        if unsafe:
            log(
                f"sops: not marking secrets rendered: {marker} is unsafe for root ({unsafe})",
                Color.RED,
            )
            return False
    if not os.path.isdir(secrets_dir):
        log(f"sops: not marking secrets rendered: {secrets_dir} is missing", Color.RED)
        return False
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
    except OSError as e:
        log(f"sops: cannot write {marker}: {e}", Color.RED)
        return False
    return True


LAUNCHD_UNIT = "launchd:"
SYSTEMD_UNIT = "systemd:"
SYSTEMD_USER_UNIT = "systemd-user:"
# restartUnits kinds a section restarts; others only get a notice.
HANDLED_UNITS = (LAUNCHD_UNIT, SYSTEMD_UNIT, SYSTEMD_USER_UNIT)
RESTARTS_KEY = "restartUnits"


def add_pending_restarts(state: Dict, notify: List[Tuple[str, str]]) -> None:
    """Record restartUnits targets (`launchd:`, `systemd:`, `systemd-user:`) as owed until
    their section restarts them. Each record bumps the target's `seq`, so a settle for an
    older request leaves it owed."""
    for target, source in notify:
        if not target.startswith(HANDLED_UNITS):
            continue
        pending = state.get(RESTARTS_KEY)
        if not isinstance(pending, dict):
            pending = state[RESTARTS_KEY] = {}
        entry = pending.get(target)
        if not _valid_entry(entry):
            entry = pending[target] = {"sources": [], "seq": 0}
        if source not in entry["sources"]:
            entry["sources"].append(source)
        entry["seq"] += 1


def move_restarts(src: Dict, dst: Dict, prefix: str) -> None:
    """Hand `src`'s owed restarts of one kind to `dst`, whose run restarts them."""
    pending = src.get(RESTARTS_KEY)
    if not isinstance(pending, dict):
        return
    for target in [t for t in pending if t.startswith(prefix)]:
        entry = pending.pop(target)
        if _valid_entry(entry):
            add_pending_restarts(dst, [(target, s) for s in entry["sources"]])
    if not pending:
        src.pop(RESTARTS_KEY, None)


def owe_restarts(state: Dict, units, source: str) -> None:
    """Record handled restartUnits as owed for `source`; other kinds only get a notice."""
    add_pending_restarts(state, [(u, source) for u in units])
    for unit in units:
        if not unit.startswith(HANDLED_UNITS):
            log(f"notify {unit} (changed: {source}); no handler yet", Color.YELLOW)


def parse_restart_units(value, where: str) -> List[str]:
    """A `restartUnits` value: absent, or a list of strings."""
    units = [] if value is None else value
    if not isinstance(units, list) or not all(isinstance(u, str) for u in units):
        raise ValueError(f"{where}: restartUnits must be a list of strings")
    return list(units)


def parse_package_units(section: str, packages: Dict) -> Tuple[Dict[str, list], Dict[str, str]]:
    """`<section>.packages.*.restartUnits`: parsed units, and errors by package."""
    units: Dict[str, list] = {}
    errors: Dict[str, str] = {}
    for pkg, pkg_info in packages.items():
        try:
            units[pkg] = parse_restart_units(
                pkg_info.get("restartUnits"), f"{section}.packages.{pkg}"
            )
        except ValueError as e:
            errors[pkg] = str(e)
    return units, errors


def _valid_entry(entry) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("sources"), list)
        and type(entry.get("seq")) is int
    )


def _pending_entries(state: Dict, prefix: str = LAUNCHD_UNIT) -> Dict[str, Dict]:
    pending = state.get(RESTARTS_KEY)
    if not isinstance(pending, dict):
        return {}
    return {
        target[len(prefix) :]: entry
        for target, entry in pending.items()
        if isinstance(target, str) and target.startswith(prefix) and _valid_entry(entry)
    }


def pending_restarts(state: Dict, prefix: str = LAUNCHD_UNIT) -> Dict[str, List[str]]:
    """Owed restarts of one kind (`prefix`): label -> sources whose change triggered them."""
    return {
        label: [s for s in entry["sources"] if isinstance(s, str)]
        for label, entry in _pending_entries(state, prefix).items()
    }


def pending_seqs(state: Dict, prefix: str = LAUNCHD_UNIT) -> Dict[str, int]:
    """label -> seq of its owed restart, to settle exactly that request later."""
    return {label: entry["seq"] for label, entry in _pending_entries(state, prefix).items()}


def owed_seqs(state) -> Dict[str, int]:
    """Every owed restart of one state (the user's or root's records): target -> seq."""
    state = state if isinstance(state, dict) else {}
    return {p + n: seq for p in HANDLED_UNITS for n, seq in pending_seqs(state, p).items()}


def settle_restarts(state: Dict, done, prefix: str = LAUNCHD_UNIT) -> None:
    """Drop restarts carried out (or with nothing to restart). `done` is a set of labels,
    or a mapping label -> seq that drops a label only while its seq is unchanged."""
    pending = state.get(RESTARTS_KEY)
    if not isinstance(pending, dict):
        state.pop(RESTARTS_KEY, None)
        return
    seqs = pending_seqs(state, prefix)
    for label in done:
        if isinstance(done, dict) and seqs.get(label) != done[label]:
            continue
        pending.pop(prefix + label, None)
    if not pending:
        state.pop(RESTARTS_KEY, None)


def format_notify(report: RunReport) -> List[str]:
    return [
        f"notify {target} (changed: {source}); no handler yet"
        for target, source in report.notify
        if not target.startswith(HANDLED_UNITS)
    ]
