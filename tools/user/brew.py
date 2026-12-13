import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from tools.log import Color, debug, log
from tools.system_paths import system_bin, system_bin_optional, system_path
from tools.user import secrets_flow
from tools.util import run_command, run_streaming

_BREW_INSTALL_URL = "https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh"
_BREW_PATH = "/opt/homebrew/bin/brew"
_NIX_MANAGED_MARKER = os.path.join("Library", ".homebrew-is-managed-by-nix")


def _normalize_tap(tap: str) -> str:
    """Normalize tap name: user/homebrew-foo -> user/foo."""
    parts = tap.split("/", 1)
    if len(parts) == 2 and parts[1].startswith("homebrew-"):
        return f"{parts[0]}/{parts[1][len('homebrew-') :]}"
    return tap


def _brew_bin() -> str | None:
    """Return the brew binary path, checking system_paths first then PATH."""
    path = system_bin_optional("brew")
    if path:
        return path
    return shutil.which("brew")


def _brew_prefixes() -> List[str]:
    """Homebrew prefixes to check: the known ones, plus the one the found brew
    lives under (`<prefix>/bin/brew`).

    Not resolved through symlinks: nix-homebrew's `bin/brew` points into /nix/store.
    """
    prefixes = []
    for path in (system_path("brew"), _BREW_PATH, _brew_bin()):
        prefix = os.path.dirname(os.path.dirname(path)) if path else None
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes


def _nix_managed_error() -> str | None:
    """Refusal message while nix-homebrew owns the Homebrew prefix.

    Its brew and taps are read-only store paths, and bootstrapping would run
    the Homebrew installer over them.
    """
    for prefix in _brew_prefixes():
        marker = os.path.join(prefix, _NIX_MANAGED_MARKER)
        if os.path.lexists(marker):
            return (
                f"Homebrew at {prefix} is managed by nix-homebrew ({marker} exists); "
                "refusing to manage it until it is moved to a regular Homebrew install"
            )
    return None


def _bootstrap_brew() -> str | None:
    """Install Homebrew non-interactively. Returns brew path or None on failure.

    WARNING: This runs a script from the internet with elevated privileges.
    The installer may prompt for sudo. Only runs on macOS and only when
    brew is completely absent from the system.
    """
    if sys.platform != "darwin":
        log("brew bootstrap is only supported on macOS", Color.RED)
        return None

    log("Installing Homebrew...", Color.GREEN)
    curl = system_bin("curl")
    bash = system_bin("bash")

    # Fetch the installer first, then hand its body to bash. Passing the
    # literal `$(curl ...)` as the -c script would make *bash* substitute
    # and word-split the downloaded script, then try to execute its first
    # token ("#!/bin/bash") as a command name — rc 127, every time.
    rc, script, stderr = run_command([curl, "-fsSL", _BREW_INSTALL_URL])
    if rc != 0 or not script.strip():
        log(f"Failed to download Homebrew installer: {stderr}", Color.RED)
        return None

    # Streamed: the clone takes minutes and a captured run shows nothing meanwhile.
    rc, stderr = run_streaming(
        [bash, "-c", script],
        {**os.environ.copy(), "NONINTERACTIVE": "1"},
    )
    if rc != 0:
        # The full stderr was just streamed (progress included); repeat only its end.
        reason = "\n".join([line for line in stderr.splitlines() if line.strip()][-10:])
        log(f"Failed to install Homebrew (exit {rc}): {reason}", Color.RED)
        return None

    log("Homebrew installed successfully", Color.GREEN)
    brew = _brew_bin() or (_BREW_PATH if os.access(_BREW_PATH, os.X_OK) else None)
    if brew:
        add_brew_to_path(brew)
    return brew


def add_brew_to_path(brew: str, environ=None) -> None:
    """Put brew's bin and sbin dirs in front of PATH (as `brew shellenv` does) when
    missing, so the rest of this run finds brew and what it installs."""
    environ = os.environ if environ is None else environ
    prefix = os.path.dirname(os.path.dirname(brew))
    have = [d for d in environ.get("PATH", "").split(os.pathsep) if d]
    front = [os.path.join(prefix, d) for d in ("bin", "sbin")]
    environ["PATH"] = os.pathsep.join([d for d in front if d not in have] + have)


def _mas_bin_from_env(env: dict) -> str | None:
    """Return the mas binary path, checking system_paths, then env PATH."""
    path = system_bin_optional("mas")
    if path:
        return path
    return shutil.which("mas", path=env.get("PATH", ""))


def _installed_subset(brew: str, env: dict, candidates: list[str], kind: str) -> set[str] | None:
    """Which of `candidates` brew currently reports as installed.

    Only used to repair bookkeeping after a batch command failed partway;
    the happy path never queries brew. Returns None when brew itself cannot
    be queried — "unknown" must not be conflated with "none installed", or
    a failed uninstall would silently drop ownership of packages that are
    still on disk.
    """
    # --full-name prints tap formulae qualified (`user/tap/tool`), so core
    # `tool` doesn't count as another tap's `tool`; a short name still matches
    # any of them. Casks are listed short.
    full = kind == "--formula"
    rc, stdout, _ = run_command([brew, "list", kind, *(["--full-name"] * full), "-1"], env)
    if rc != 0:
        return None
    present = {line.strip() for line in stdout.splitlines() if line.strip()}
    shorts = _short_names(present)
    # Config may spell a tap `user/homebrew-tap` or in another case.
    canonical = {_canonical(n) for n in present}

    def installed(c: str) -> bool:
        if full and "/" in _canonical(c):
            return _canonical(c) in canonical
        return bool(_short_names([c]) & shorts)

    return {c for c in candidates if installed(c)}


_KEYS = {"brews", "casks", "taps", "masApps", "environment", "caskArgs", "onActivation", "trust"}
_CASK_ARGS_KEYS = {"no_quarantine"}
_ON_ACTIVATION_KEYS = {"autoUpdate", "cleanup"}
_TRUST_KEYS = {"taps"}
CLEANUP_MODES = ("uninstall", "zap")

_FORMULA_NAME_KEYS = ("name", "full_name", "aliases", "oldnames")
_CASK_NAME_KEYS = ("token", "full_token", "old_tokens")
# brew bundle never untaps homebrew/core; cleanup also leaves the other built-in taps.
_CORE_TAP = "homebrew/core"
_PACKAGE_KEYS = {"name", "restartUnits"}
_CLEANUP_KEPT_TAPS = {_CORE_TAP, "homebrew/cask", "homebrew/bundle"}


@dataclass
class BrewSpec:
    brews: Set[str] = field(default_factory=set)
    casks: Set[str] = field(default_factory=set)
    taps: Set[str] = field(default_factory=set)
    mas: Dict[str, Any] = field(default_factory=dict)
    environment: Dict[str, Any] = field(default_factory=dict)
    no_quarantine: bool = False
    auto_update: Optional[bool] = None
    cleanup: Optional[str] = None
    trusted_taps: Set[str] = field(default_factory=set)
    # name -> restartUnits, only for entries that have any
    brew_units: Dict[str, List[str]] = field(default_factory=dict)
    cask_units: Dict[str, List[str]] = field(default_factory=dict)
    # formula -> link mode, for brews entries with `link`
    link: Dict[str, Any] = field(default_factory=dict)


def entry_name(item) -> Optional[str]:
    """Name of a `brews`/`casks` item: a plain name or a mapping's `name`."""
    if isinstance(item, dict):
        item = item.get("name")
    return item if isinstance(item, str) and item else None


def _packages(
    raw: Dict, key: str, errors: List[str], links: Optional[Dict[str, Any]] = None
) -> Tuple[Set[str], Dict[str, List[str]]]:
    """A `brews`/`casks` list: names, or `{name, restartUnits}` mappings (brews: also `link`,
    collected into ``links``)."""
    value = raw.get(key)
    if value is None:
        return set(), {}
    if not isinstance(value, list):
        errors.append(f"{key} must be a list, got {type(value).__name__}")
        return set(), {}
    allowed = _PACKAGE_KEYS | ({"link"} if links is not None else set())
    names: Set[str] = set()
    units: Dict[str, List[str]] = {}
    for item in value:
        name = entry_name(item)
        if name is None:
            errors.append(f"{key}: {item!r} must be a non-empty name or a mapping with one")
            continue
        names.add(name)
        if not isinstance(item, dict):
            continue
        unknown = set(item) - allowed
        if unknown:
            errors.append(f"{key}.{name}: unknown keys {sorted(unknown)}")
        if links is not None and "link" in item:
            mode = item["link"]
            # Like Brewfile `link:`, minus false (unlink).
            if mode is True or mode == "overwrite":
                links[name] = mode
            else:
                errors.append(f'{key}.{name}: link must be true or "overwrite", got {mode!r}')
        try:
            listed = secrets_flow.parse_restart_units(item.get("restartUnits"), f"{key}.{name}")
        except ValueError as e:
            errors.append(str(e))
            continue
        if listed:
            merged = units.setdefault(name, [])
            merged += [u for u in listed if u not in merged]
    return names, units


def _str_list(raw: Dict, key: str, where: str, errors: List[str]) -> List[str]:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        errors.append(f"{where} must be a list of non-empty strings")
        return []
    return value


def _sub_mapping(raw: Dict, key: str, allowed: Set[str], errors: List[str]) -> Dict:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(f"{key} must be a mapping, got {type(value).__name__}")
        return {}
    unknown = set(value) - allowed
    if unknown:
        errors.append(f"{key}: unknown keys {sorted(unknown)} (expected {sorted(allowed)})")
    return value


def _bool(raw: Dict, key: str, where: str, errors: List[str]) -> Optional[bool]:
    value = raw.get(key)
    if value is None or isinstance(value, bool):
        return value
    errors.append(f"{where} must be true or false, got {value!r}")
    return None


def parse_brew(raw) -> Tuple[BrewSpec, List[str]]:
    """Validate a raw `brew` mapping. Returns (spec, errors); any error empties the spec."""
    if raw is None:
        return BrewSpec(), []
    if not isinstance(raw, dict):
        return BrewSpec(), [f"brew must be a mapping, got {type(raw).__name__}"]
    errors: List[str] = []
    unknown = set(raw) - _KEYS
    if unknown:
        errors.append(f"unknown keys {sorted(unknown)} (expected {sorted(_KEYS)})")

    mas = raw.get("masApps") or {}
    if not isinstance(mas, dict) or not all(
        isinstance(k, str) and not isinstance(v, bool) and str(v).isdigit() for k, v in mas.items()
    ):
        errors.append("masApps must map app names to numeric App Store ids")
        mas = {}
    environment = raw.get("environment") or {}
    if not isinstance(environment, dict):
        errors.append(f"environment must be a mapping, got {type(environment).__name__}")
        environment = {}

    cask_args = _sub_mapping(raw, "caskArgs", _CASK_ARGS_KEYS, errors)
    on_activation = _sub_mapping(raw, "onActivation", _ON_ACTIVATION_KEYS, errors)
    trust = _sub_mapping(raw, "trust", _TRUST_KEYS, errors)
    cleanup = on_activation.get("cleanup")
    if cleanup is not None and cleanup not in CLEANUP_MODES:
        errors.append(f"onActivation.cleanup must be one of {list(CLEANUP_MODES)}, got {cleanup!r}")

    link: Dict[str, Any] = {}
    brews, brew_units = _packages(raw, "brews", errors, link)
    casks, cask_units = _packages(raw, "casks", errors)
    spec = BrewSpec(
        brews=brews,
        casks=casks,
        taps={_normalize_tap(t) for t in _str_list(raw, "taps", "taps", errors)},
        mas=dict(mas),
        environment=dict(environment),
        no_quarantine=bool(_bool(cask_args, "no_quarantine", "caskArgs.no_quarantine", errors)),
        auto_update=_bool(on_activation, "autoUpdate", "onActivation.autoUpdate", errors),
        cleanup=cleanup,
        trusted_taps={_normalize_tap(t) for t in _str_list(trust, "taps", "trust.taps", errors)},
        brew_units=brew_units,
        cask_units=cask_units,
        link=link,
    )
    if errors:
        return BrewSpec(), errors
    return spec, []


def _plan(spec: BrewSpec, prev: Dict) -> Dict[str, list]:
    """State-only diff: desired config against what tools recorded installing."""
    prev_brews = set(prev.get("brews", []))
    prev_casks = set(prev.get("casks", []))
    prev_taps = {_normalize_tap(t) for t in prev.get("taps", [])}
    prev_mas = dict(prev.get("masApps", {}))
    prev_trust = set(prev.get("trustedTaps", []))
    prev_ids = {str(v) for v in prev_mas.values()}
    desired_ids = {str(v) for v in spec.mas.values()}
    return {
        "taps_add": sorted(spec.taps - prev_taps),
        "taps_remove": sorted(t for t in prev_taps - spec.taps if t.lower() != _CORE_TAP),
        "trust_add": sorted(spec.trusted_taps - prev_trust),
        "trust_remove": sorted(prev_trust - spec.trusted_taps),
        "brews_install": sorted(spec.brews - prev_brews),
        "brews_remove": sorted(prev_brews - spec.brews),
        "casks_install": sorted(spec.casks - prev_casks),
        "casks_remove": sorted(prev_casks - spec.casks),
        "mas_install": sorted((n, i) for n, i in spec.mas.items() if str(i) not in prev_ids),
        "mas_remove": sorted((n, i) for n, i in prev_mas.items() if str(i) not in desired_ids),
    }


def _adopt_renames(
    spec: BrewSpec, prev: Dict, known: Optional[Dict[str, Dict[str, Set[str]]]] = None
) -> Dict:
    """`prev` with each recorded brew/cask that config now names differently
    (homebrew/core or homebrew/cask qualified vs short, or an alias, old name
    or old token in `known`) recorded under the config's name, so it is
    neither installed nor removed. Another tap's `user/tap/foo` is a different
    package from `foo` unless brew says so (`known`): see `_moves`.
    """
    known = known or {}
    out = dict(prev)
    for key in ("brews", "casks"):
        recorded = set(prev.get(key, []))
        desired = getattr(spec, key)
        added = sorted(desired - recorded)
        names = known.get(key, {})
        renamed, taken = set(recorded), set()
        for old in sorted(recorded - desired):
            hits = [
                n
                for n in added
                if n not in taken
                and (
                    _canonical(old) == _canonical(n) or names.get(n, set()) & _core_variants([old])
                )
            ]
            if len(hits) == 1:
                renamed = (renamed - {old}) | {hits[0]}
                taken.add(hits[0])
        if renamed != recorded:
            out[key] = sorted(renamed)
    return out


def _known_names(
    brew: str, env: Dict, spec: BrewSpec, prev: Dict
) -> Dict[str, Dict[str, Set[str]]]:
    """Every name brew knows for configured, unrecorded short names, when state
    also holds names config dropped. Tap-qualified names are left out: they only
    resolve once their tap is added."""
    known: Dict[str, Dict[str, Set[str]]] = {}
    for key, kind, section, keys in (
        ("brews", "--formula", "formulae", _FORMULA_NAME_KEYS),
        ("casks", "--cask", "casks", _CASK_NAME_KEYS),
    ):
        recorded = set(prev.get(key, []))
        desired = getattr(spec, key)
        added = sorted(n for n in desired - recorded if "/" not in n)
        if not added or not recorded - desired:
            continue
        rc, stdout, _ = run_command([brew, "info", "--json=v2", kind] + added, env)
        if rc != 0:
            continue
        try:
            entries = json.loads(stdout).get(section) or []
        except (ValueError, AttributeError):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            names = _entry_names(entry, keys)
            for n in added:
                if n in names:
                    known.setdefault(key, {}).setdefault(n, set()).update(names)
    return known


def _resolve_renames(spec: BrewSpec, prev: Dict) -> Dict:
    renamed = _adopt_renames(spec, prev)
    plan = _plan(spec, renamed)
    brew = _brew_bin()
    if not brew or not (
        (plan["brews_install"] and plan["brews_remove"])
        or (plan["casks_install"] and plan["casks_remove"])
    ):
        return renamed
    env = _brew_env(brew, spec)
    known = _known_names(brew, env, spec, renamed)
    renamed = _adopt_renames(spec, renamed, known) if known else renamed
    return _adopt_same_package_moves(brew, env, spec, renamed)


def _adopt_same_package_moves(brew: str, env: Dict, spec: BrewSpec, prev: Dict) -> Dict:
    """`prev` with a recorded short formula name that config now writes
    tap-qualified recorded under the config's name, when the installed formula
    is that tap's: `foo` installed from `u/t` is `u/t/foo`, core `foo` is not.
    Casks are listed short, so a cask move stays a move."""
    plan = _plan(spec, prev)
    moves = [
        (o, n)
        for o, n in _moves(plan["brews_remove"], plan["brews_install"])
        if "/" not in _canonical(o)
    ]
    if not moves:
        return prev
    # The keg's own tap: brew info would name what the short name resolves to now.
    rc, stdout, _ = run_command([brew, "list", "--formula", "--full-name", "-1"], env)
    if rc != 0:
        return prev
    installed = {_canonical(line.strip()) for line in stdout.splitlines() if line.strip()}
    out = dict(prev)
    for old, new in moves:
        if _canonical(new) in installed:
            out["brews"] = sorted((set(out.get("brews", [])) - {old}) | {new})
    return out


def _brew_env(brew: str, spec: BrewSpec, update: bool = False) -> Dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{os.path.dirname(brew)}:{env.get('PATH', '')}"
    if not update:
        # Leaves Homebrew's dependents check on: an outdated dependency a new
        # package pulls in would otherwise break installed dependents' linkage.
        env["HOMEBREW_NO_INSTALL_UPGRADE"] = "1"
    if spec.auto_update is False:
        env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    elif spec.auto_update:
        env.pop("HOMEBREW_NO_AUTO_UPDATE", None)
    for key, value in spec.environment.items():
        env[key] = str(value)
    return env


def _variants(names) -> Set[str]:
    """Each name plus its short form, so `user/tap/foo` and `foo` match each other."""
    return {v for n in names for v in (n, n.rsplit("/", 1)[-1])}


def _canonical(name: str) -> str:
    """One spelling per package: `User/homebrew-tap/foo` -> `user/tap/foo`,
    `homebrew/homebrew-core/foo` -> `foo`; other names lowercased."""
    tap, short = _tap_of(name), name.rsplit("/", 1)[-1].lower()
    if tap in ("homebrew/core", "homebrew/cask"):
        return short
    return f"{tap}/{short}" if tap else name.lower()


def _short_names(names) -> Set[str]:
    return {n.rsplit("/", 1)[-1] for n in names}


def _core_variants(names) -> Set[str]:
    """Each name, plus its short form when it is short or core-qualified:
    `homebrew/core/foo` is `foo`, `user/tap/foo` may not be."""
    return {
        v for n in names for v in (n, n.rsplit("/", 1)[-1]) if v == n or "/" not in _canonical(n)
    }


def _moves(removed, added) -> List[Tuple[str, str]]:
    """(old, new): a package that config now takes from another tap under the
    same short name. brew can't have both installed, so the old one goes first."""

    def by_short(names):
        out: Dict[str, List[str]] = {}
        for n in names:
            out.setdefault(n.rsplit("/", 1)[-1], []).append(n)
        return out

    olds, news = by_short(removed), by_short(added)
    return sorted(
        (olds[k][0], news[k][0])
        for k in olds.keys() & news.keys()
        if len(olds[k]) == 1 and len(news[k]) == 1
    )


def _moving(plan: Dict[str, list]) -> Set[str]:
    """New names of the packages `plan` moves to another tap."""
    return {
        new
        for key in ("brews", "casks")
        for _, new in _moves(plan[f"{key}_remove"], plan[f"{key}_install"])
    }


def _entry_names(entry: Dict, keys: Tuple[str, ...]) -> Set[str]:
    names = []
    for key in keys:
        value = entry.get(key)
        names += value if isinstance(value, list) else [value]
    return _variants(n for n in names if isinstance(n, str) and n)


def _lines(text: str) -> List[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _formula_deps(formula: Dict) -> List[str]:
    installed = formula.get("installed") or [{}]
    runtime = installed[0].get("runtime_dependencies")
    if runtime is not None:
        return [d["full_name"] for d in runtime if isinstance(d, dict) and d.get("full_name")]
    return list(formula.get("dependencies") or [])


def _cask_deps(cask: Dict) -> Tuple[List[str], List[str]]:
    depends_on = cask.get("depends_on") or {}
    return list(depends_on.get("formula") or []), list(depends_on.get("cask") or [])


def query_installed(
    brew: str, env: Dict, spec: BrewSpec, moving: Optional[Set[str]] = None
) -> Tuple[Optional[Dict], Optional[str]]:
    """Read-only snapshot of live brew for cleanup. (None, error) when brew can't be queried.

    `pending` holds the dependencies of configured packages not installed yet,
    so cleanup never removes something an install in the same run needs.
    `deferred` lists configured taps not tapped yet: their packages' deps can't
    be resolved, so cleanup waits for the deploy after they are added.
    """
    out = {}
    for key, args in (
        ("leaves", ["leaves"]),
        ("taps", ["tap"]),
        ("info", ["info", "--json=v2", "--installed"]),
    ):
        rc, stdout, stderr = run_command([brew] + args, env)
        if rc != 0:
            return None, f"`brew {' '.join(args)}` failed: {stderr.strip()}"
        out[key] = stdout
    try:
        info = json.loads(out["info"])
    except ValueError as exc:
        return None, f"cannot parse `brew info --json=v2 --installed`: {exc}"
    formulae = info.get("formulae") or []
    casks = info.get("casks") or []

    live_taps = _lines(out["taps"])
    snapshot = {
        "leaves": _lines(out["leaves"]),
        "taps": live_taps,
        "formulae": formulae,
        "casks": casks,
        "pending": [],
        "deferred": [],
    }

    have_brews = set().union(*(_entry_names(f, _FORMULA_NAME_KEYS) for f in formulae))
    have_casks = set().union(*(_entry_names(c, _CASK_NAME_KEYS) for c in casks))
    # A package moving to another tap counts as missing: the installed one with
    # its short name is the old package (`_moves`).
    moving = moving or set()
    missing_brews = sorted(n for n in spec.brews if n in moving or not _variants([n]) & have_brews)
    missing_casks = sorted(n for n in spec.casks if n in moving or not _variants([n]) & have_casks)

    tapped = {t.lower() for t in live_taps}
    wanted_taps = {t.lower() for t in spec.taps}
    wanted_taps |= {t for t in map(_tap_of, missing_brews + missing_casks) if t}
    if wanted_taps - tapped:
        snapshot["deferred"] = sorted(wanted_taps - tapped)
        return snapshot, None

    pending: Set[str] = set()
    formula_roots = set(missing_brews)
    to_resolve, seen = list(missing_casks), set()
    while to_resolve:
        args = ["info", "--json=v2", "--cask"] + to_resolve
        rc, stdout, stderr = run_command([brew] + args, env)
        if rc != 0:
            return None, f"`brew {' '.join(args)}` failed: {stderr.strip()}"
        try:
            entries = json.loads(stdout).get("casks") or []
        except ValueError as exc:
            return None, f"cannot parse `brew {' '.join(args[:3])}`: {exc}"
        seen |= set(to_resolve)
        to_resolve = []
        for entry in entries:
            formula_deps, cask_deps = _cask_deps(entry)
            formula_roots |= set(formula_deps)
            pending |= set(formula_deps) | set(cask_deps)
            to_resolve += [
                d for d in cask_deps if d not in seen and not _variants([d]) & have_casks
            ]
        to_resolve = sorted(set(to_resolve))
    if formula_roots:
        args = ["deps", "--formula", "--union", "--full-name"] + sorted(formula_roots)
        rc, stdout, stderr = run_command([brew] + args, env)
        if rc != 0:
            return None, f"`brew {' '.join(args)}` failed: {stderr.strip()}"
        pending |= set(_lines(stdout))
    snapshot["pending"] = sorted(pending)
    return snapshot, None


def _versions(brew: str, env: Dict, kind: str, names: List[str]) -> Optional[Dict[str, str]]:
    """Installed versions by short name (`brew list --versions`); None when unknown."""
    rc, stdout, _ = run_command([brew, "list", kind, "--versions"] + names, env)
    if rc != 0:
        return None
    return {
        name: versions for name, _, versions in (line.partition(" ") for line in _lines(stdout))
    }


def _version(versions: Dict[str, str], name: str) -> Optional[str]:
    return versions.get(name, versions.get(name.rsplit("/", 1)[-1]))


def _owe(state: Dict, units: Dict[str, List[str]], kind: str, names) -> None:
    for name in sorted(names):
        if units.get(name):
            secrets_flow.owe_restarts(state, units[name], f"brew/{kind}/{name}")


def _tap_of(name: str) -> Optional[str]:
    return _normalize_tap(name.rsplit("/", 1)[0]).lower() if name.count("/") == 2 else None


def cleanup_targets(spec: BrewSpec, prev: Dict, plan: Dict, live: Dict) -> Dict[str, List[str]]:
    """Installed items that are neither in config nor recorded in state.

    Owned items stay with the state plan, so nothing here duplicates it.
    Nothing a remaining package (or a pending install) depends on is targeted.
    `orphans` are dependency-only formulae nothing remaining needs, in
    removal order; they replace `brew autoremove` so diff can list them.
    A tap stays while it is configured, trusted, owned, or still provides a package.
    """
    if live.get("deferred"):
        return _no_cleanup()
    # nix-darwin installs `mas` alongside masApps; it is needed to manage them.
    implied = {"mas"} if spec.mas or plan["mas_remove"] else set()
    keep_brews = _variants(
        spec.brews | set(prev.get("brews", [])) | set(live.get("pending", [])) | implied
    )
    keep_casks = _variants(spec.casks | set(prev.get("casks", [])) | set(live.get("pending", [])))
    removed_brews = _variants(plan["brews_remove"])
    removed_casks = _variants(plan["casks_remove"])

    casks = {c.get("full_token") or c["token"]: c for c in live["casks"] if c.get("token")}
    cask_names = {name: _entry_names(c, _CASK_NAME_KEYS) for name, c in casks.items()}
    needed_casks: Set[str] = set()
    queue = [
        n for n, names in cask_names.items() if names & keep_casks and not names & removed_casks
    ]
    while queue:
        name = queue.pop()
        if name in needed_casks:
            continue
        needed_casks.add(name)
        for dep in _cask_deps(casks[name])[1]:
            queue += [n for n, names in cask_names.items() if _variants([dep]) & names]
    rm_casks = sorted(
        n for n, names in cask_names.items() if n not in needed_casks and not names & keep_casks
    )
    gone_casks = set(rm_casks) | {n for n, names in cask_names.items() if names & removed_casks}

    formulae = {f.get("full_name") or f["name"]: f for f in live["formulae"] if f.get("name")}
    names_of = {name: _entry_names(f, _FORMULA_NAME_KEYS) for name, f in formulae.items()}

    def lookup(dep: str) -> List[str]:
        return [n for n, names in names_of.items() if _variants([dep]) & names]

    candidates = set()
    for leaf in live["leaves"]:
        match = lookup(leaf) or [leaf]
        names = set().union(*(names_of.get(m, _variants([m])) for m in match))
        if not names & keep_brews:
            candidates |= set(match)

    def on_request(name: str) -> bool:
        installed = formulae[name].get("installed") or [{}]
        return installed[0].get("installed_on_request") is not False

    roots = [
        n
        for n in formulae
        if n not in candidates
        and not names_of[n] & removed_brews
        and (on_request(n) or names_of[n] & keep_brews)
    ]
    for name in casks:
        if name not in gone_casks:
            roots += [m for dep in _cask_deps(casks[name])[0] for m in lookup(dep)]
    needed: Set[str] = set()
    while roots:
        name = roots.pop()
        if name in needed:
            continue
        needed.add(name)
        roots += [m for dep in _formula_deps(formulae[name]) for m in lookup(dep)]
    rm_brews = sorted(candidates - needed)

    leftover = {
        n
        for n in formulae
        if n not in needed
        and n not in candidates
        and not names_of[n] & (keep_brews | removed_brews)
    }
    orphans: List[str] = []
    while leftover:
        users = {m for n in leftover for dep in _formula_deps(formulae[n]) for m in lookup(dep)}
        ready = sorted(leftover - users) or sorted(leftover)
        orphans += ready
        leftover -= set(ready)

    gone_brews = (
        set(rm_brews) | set(orphans) | {n for n, names in names_of.items() if names & removed_brews}
    )
    kept_taps = {t.lower() for t in spec.taps | spec.trusted_taps}
    kept_taps |= {
        _normalize_tap(t).lower() for t in prev.get("taps", []) + prev.get("trustedTaps", [])
    }
    kept_taps |= {
        t for t in map(_tap_of, spec.brews | spec.casks | set(live.get("pending", []))) if t
    }
    for entries, gone in ((formulae, gone_brews), (casks, gone_casks)):
        for name, entry in entries.items():
            if entry.get("tap") and name not in gone:
                kept_taps.add(entry["tap"].lower())
    kept_taps |= _CLEANUP_KEPT_TAPS
    taps = sorted(t for t in live["taps"] if t.lower() not in kept_taps)

    def cask_deps(name: str) -> Set[str]:
        entries = [casks[n] for n, names in cask_names.items() if _variants([name]) & names]
        return {d for e in entries for d in _cask_deps(e)[1]}

    def formula_deps(name: str) -> Set[str]:
        return {d for m in lookup(name) for d in _formula_deps(formulae[m])}

    return {
        "brews": rm_brews,
        "orphans": orphans,
        "casks": rm_casks,
        "taps": taps,
        "cask_order": _dependents_first(set(plan["casks_remove"]) | set(rm_casks), cask_deps),
        "brew_order": _dependents_first(
            set(plan["brews_remove"]) | set(rm_brews) | set(orphans), formula_deps
        ),
    }


def _dependents_first(names: Set[str], deps_of) -> List[str]:
    """Order removals so nothing is uninstalled while a remaining one still needs it."""
    remaining = set(names)
    order: List[str] = []
    while remaining:
        needed = {
            r
            for n in remaining
            for r in remaining
            if r != n and _variants(deps_of(n)) & _variants([r])
        }
        ready = sorted(remaining - needed) or sorted(remaining)
        order += ready
        remaining -= set(ready)
    return order


def _no_cleanup() -> Dict[str, List[str]]:
    return {"brews": [], "orphans": [], "casks": [], "taps": [], "cask_order": [], "brew_order": []}


def _remove(
    brew: str, env: Dict, cmd: List[str], names: List[str], owned: Set[str], kind: str
) -> bool:
    rc, _, stderr = run_command(cmd + names, env)
    if rc == 0:
        owned.difference_update(names)
        return True
    log(f"Failed to remove {', '.join(names)}: {stderr}", Color.RED)
    subset = _installed_subset(brew, env, names, kind)
    if subset is not None:
        # Unknown (None) keeps everything owned so removal is retried.
        owned.difference_update(set(names) - subset)
    return False


def _record(state: Dict, brews, casks, taps, mas, trusted) -> None:
    state["brew"] = {
        "brews": sorted(brews),
        "casks": sorted(casks),
        "taps": sorted(taps),
        "masApps": dict(mas),
        "trustedTaps": sorted(trusted),
    }


INSTALL = "install"
_AUTOREMOVE_OWED = "autoremoveOwed"
REMOVE = "remove"
_REMOVE_KEYS = ("taps_remove", "trust_remove", "brews_remove", "casks_remove")


def install_brew_packages(
    brew_config: dict, state: dict, update: bool = False, phase: str | None = None
) -> bool:
    """Declarative Homebrew package management.

    State is the source of truth: we reconcile the desired config against what
    we recorded installing last run (state["brew"]), never against live
    `brew list`/`leaves`/`tap`/`mas list` output. This keeps every deploy fast
    and only shells out to brew when there is an actual diff to apply. Manual
    drift (a hand `brew uninstall`) is not detected — remove the entry from
    state and re-deploy to force a reinstall.

    The exception is `onActivation.cleanup`, which queries live brew on every
    deploy and also removes installed items that tools never recorded.

    Installed packages are only upgraded with ``update``: `brew upgrade` on
    the tracked formulae and casks, `mas upgrade` on the tracked apps.

    ``phase`` splits one reconcile in two: INSTALL (taps, upgrades, installs, Mac App
    Store apps) and REMOVE (removals, cleanup, untaps), so a runtime brew removes is
    still there while other sections uninstall what they installed with it. None does
    both. Brews with `link` are linked after REMOVE (or the whole run), once an old
    version it drops no longer owns the links.
    """
    if sys.platform != "darwin":
        return True

    spec, errors = parse_brew(brew_config)
    if errors:
        for err in errors:
            log(f"brew: {err}", Color.RED)
        return False

    success = _reconcile(spec, state, update, phase)
    if phase != INSTALL and spec.link:
        success &= _keep_linked(spec, update)
    return success


def _unlinked(brew: str, env: Dict, names) -> Tuple[Dict[str, bool], Optional[str]]:
    """Names installed but not linked (-> keg-only), or an error; not installed ones are
    skipped."""
    out: Dict[str, bool] = {}
    for name in names:
        rc, stdout, stderr = run_command([brew, "info", "--json=v2", "--formula", name], env)
        if rc != 0:
            return {}, f"brew info {name}: {stderr.strip()}"
        try:
            formulae = json.loads(stdout).get("formulae") or [{}]
        except (ValueError, AttributeError):
            return {}, f"brew info {name}: unreadable output"
        if formulae[0].get("installed") and not formulae[0].get("linked_keg"):
            out[name] = bool(formulae[0].get("keg_only"))
    return out, None


def _keep_linked(spec: BrewSpec, update: bool) -> bool:
    """Link brews with `link` left unlinked, e.g. a new Python major that came in as a
    dependency while the old one still owned bin/python3."""
    brew = _brew_bin()
    if not brew:
        return True
    env = _brew_env(brew, spec, update)
    unlinked, err = _unlinked(brew, env, spec.link)
    if err:
        log(f"brew link skipped: {err}", Color.RED)
        return False
    if unlinked and (refusal := _nix_managed_error()):
        log(f"brew: {refusal}", Color.RED)
        return False
    success = True
    for name in unlinked:
        log(f"Linking {name}", Color.GREEN)
        # Like brew bundle: keg-only needs --force.
        flags = ["--force"] if unlinked[name] else []
        flags += ["--overwrite"] if spec.link[name] == "overwrite" else []
        rc, _, stderr = run_command([brew, "link", *flags, name], env)
        if rc != 0:
            log(f"Failed to link {name}: {stderr}", Color.RED)
            success = False
    # brew link skips some keg-only formulae with a warning and still exits 0.
    still, err = _unlinked(brew, env, unlinked) if unlinked else ({}, None)
    for name in still:
        log(f"Failed to link {name}: still not linked", Color.RED)
    if err:
        log(f"brew link check failed: {err}", Color.RED)
    return success and not still and not err


def _reconcile(spec: BrewSpec, state: dict, update: bool, phase: str | None) -> bool:
    prev = _resolve_renames(spec, state.get("brew", {}))
    if "brew" in state:
        for key in ("brews", "casks"):
            if prev.get(key, []) != state["brew"].get(key, []):
                state["brew"][key] = prev[key]
    whole = _plan(spec, prev)
    # The other phase's work is left out; cleanup still sees all of it (e.g. App Store
    # apps still to remove keep `mas`).
    plan = {
        k: [] if phase is not None and (k in _REMOVE_KEYS) != (phase == REMOVE) else v
        for k, v in whole.items()
    }
    cleanup = None if phase == INSTALL else spec.cleanup
    if phase == REMOVE:
        update = False

    # tracked sets mirror what we believe is installed; mutate on success only.
    inst_brews = set(prev.get("brews", []))
    inst_casks = set(prev.get("casks", []))
    inst_taps = {_normalize_tap(t) for t in prev.get("taps", [])}
    inst_mas = dict(prev.get("masApps", {}))
    inst_trust = set(prev.get("trustedTaps", []))
    # homebrew/core is never untapped, so a dropped entry is just forgotten.
    forgotten = {t for t in inst_taps - spec.taps if t.lower() == _CORE_TAP}
    if forgotten and "brew" in state:
        inst_taps -= forgotten
        state["brew"]["taps"] = sorted(inst_taps)

    def unchanged() -> bool:
        if "brew" not in state:
            _record(state, inst_brews, inst_casks, inst_taps, inst_mas, inst_trust)
        elif inst_mas != spec.mas and not whole["mas_install"] and not whole["mas_remove"]:
            # No install/remove work means the app-id sets already match, so
            # any dict difference is a pure rename ({"Old": 1} -> {"New": 1}).
            # Adopt the new names or state carries the stale key forever.
            state["brew"]["masApps"] = dict(spec.mas)
        return True

    # A move in an earlier INSTALL phase left the old package's deps for
    # REMOVE to autoremove.
    owed_before = bool(state.get("brew", {}).get(_AUTOREMOVE_OWED))
    owed = owed_before and phase != INSTALL

    upgrade = {
        "--formula": sorted(inst_brews & spec.brews),
        "--cask": sorted(inst_casks & spec.casks),
        "mas": sorted({str(i) for i in inst_mas.values()} & {str(i) for i in spec.mas.values()}),
    }
    upgrades = update and any(upgrade.values())
    planned = any(plan.values())
    if not planned and not upgrades and not cleanup and not owed:
        debug("All brew packages in sync", Color.BLUE)
        return unchanged()

    if refusal := _nix_managed_error():
        log(f"brew: {refusal}", Color.RED)
        return False

    brew = _brew_bin()
    if not brew and not planned:
        return unchanged()
    if not brew:
        brew = _bootstrap_brew()
    if not brew:
        log("brew not found and bootstrap failed, skipping", Color.RED)
        return False

    env = _brew_env(brew, spec, update)
    success = True

    clean = _no_cleanup()
    cleanup_planned = False
    if cleanup:
        live, err = query_installed(brew, env, spec, _moving(whole))
        if err:
            log(f"brew cleanup skipped: {err}", Color.RED)
            success = False
        elif live["deferred"]:
            log(f"brew cleanup deferred until tapped: {', '.join(live['deferred'])}", Color.YELLOW)
        else:
            clean = cleanup_targets(spec, prev, whole, live)
            cleanup_planned = True
    if not planned and not upgrades and not any(clean.values()) and not owed:
        debug("All brew packages in sync", Color.BLUE)
        return unchanged() and success

    # --- Taps and trust (before installs that load from them) ---
    failed_taps = set()
    for tap in plan["taps_add"]:
        log(f"Tapping {tap}", Color.GREEN)
        rc, _, stderr = run_command([brew, "tap", tap], env)
        if rc != 0:
            log(f"Failed to tap {tap}: {stderr}", Color.RED)
            success = False
            failed_taps.add(tap)
        else:
            inst_taps.add(tap)
    for tap in plan["trust_add"]:
        if tap in failed_taps:
            log(f"Not trusting {tap}: tapping it failed", Color.YELLOW)
            continue
        log(f"Trusting tap {tap}", Color.GREEN)
        rc, _, stderr = run_command([brew, "trust", "--tap", tap], env)
        if rc != 0:
            log(f"Failed to trust tap {tap}: {stderr}", Color.RED)
            success = False
        else:
            inst_trust.add(tap)

    # --- Upgrades of what was already installed, before installs and removals ---
    if upgrades and (upgrade["--formula"] or upgrade["--cask"]):
        # `brew upgrade` only sees new versions once the API cache or taps are
        # refreshed, which autoUpdate: false otherwise never does.
        log("Updating Homebrew", Color.BLUE)
        rc, _, stderr = run_command([brew, "update"], env)
        if rc != 0:
            log(f"Failed to update Homebrew: {stderr}", Color.RED)
            success = False
    if upgrades:
        for kind, units, label in (
            ("--formula", spec.brew_units, "brews"),
            ("--cask", spec.cask_units, "casks"),
        ):
            if upgrade[kind]:
                # Only packages whose installed version changed owe their restartUnits.
                watched = [n for n in upgrade[kind] if units.get(n)]
                before = _versions(brew, env, kind, watched) if watched else {}
                log(f"Upgrading {', '.join(upgrade[kind])}", Color.BLUE)
                rc, _, stderr = run_command([brew, "upgrade", kind] + upgrade[kind], env)
                if rc != 0:
                    log(f"Failed to upgrade {', '.join(upgrade[kind])}: {stderr}", Color.RED)
                    success = False
                after = _versions(brew, env, kind, watched) if watched else {}
                if before is None or after is None:
                    changed = watched
                else:
                    changed = [n for n in watched if _version(before, n) != _version(after, n)]
                _owe(state, units, label, changed)
        if upgrade["mas"] and (mas := _mas_bin_from_env(env)):
            log(f"Upgrading Mac App Store apps: {', '.join(upgrade['mas'])}", Color.BLUE)
            rc, _, stderr = run_command([mas, "upgrade"] + upgrade["mas"], env)
            if rc != 0:
                log(f"Failed to upgrade Mac App Store apps: {stderr}", Color.RED)
                success = False

    # --- Moves to another tap: uninstall the old package before installing ---
    # old packages the moves handled: removed, or kept until the move can run
    moved: Dict[str, Set[str]] = {"brews": set(), "casks": set()}
    replaced = False
    blocked: Dict[str, Set[str]] = {"brews": set(), "casks": set()}
    kept: Dict[str, Set[str]] = {"brews": set(), "casks": set()}
    for key, owned, kind in (("brews", inst_brews, "--formula"), ("casks", inst_casks, "--cask")):
        for old_name, new_name in _moves(whole[f"{key}_remove"], whole[f"{key}_install"]):
            if phase == REMOVE:
                # The INSTALL phase skipped or failed this move: keep the old one.
                moved[key].add(old_name)
                kept[key].add(old_name)
                continue
            if _tap_of(new_name) in {t.lower() for t in failed_taps}:
                log(f"Not replacing {old_name}: tapping for {new_name} failed", Color.YELLOW)
                blocked[key].add(new_name)
                moved[key].add(old_name)
                kept[key].add(old_name)
                continue
            log(f"Replacing {old_name} with {new_name}", Color.BLUE)
            cmd = [brew, "uninstall", kind]
            _remove(brew, {**env, "HOMEBREW_NO_AUTOREMOVE": "1"}, cmd, [old_name], owned, kind)
            # A failed uninstall of a package already gone (removed by hand)
            # leaves it unowned: the move goes on.
            if old_name in owned:
                log(f"Not installing {new_name}: {old_name} is still installed", Color.YELLOW)
                blocked[key].add(new_name)
                kept[key].add(old_name)
                success = False
            else:
                replaced = True
            moved[key].add(old_name)
    if cleanup_planned and any(kept.values()):
        # A kept old package still needs its deps and its tap.
        still = {**whole}
        for key in ("brews", "casks"):
            still[f"{key}_remove"] = [n for n in whole[f"{key}_remove"] if n not in kept[key]]
        clean = cleanup_targets(spec, prev, still, live)

    # --- Installs ---
    brews_to_install = [n for n in plan["brews_install"] if n not in blocked["brews"]]
    if brews_to_install:
        # Homebrew's dependents check can upgrade or reinstall tracked brews too.
        watched = sorted(n for n in inst_brews - set(brews_to_install) if spec.brew_units.get(n))
        before = _versions(brew, env, "--formula", watched) if watched else {}
        log(f"Installing formulae: {', '.join(brews_to_install)}", Color.GREEN)
        rc, _, stderr = run_command([brew, "install"] + brews_to_install, env)
        after = _versions(brew, env, "--formula", watched) if watched else {}
        if before is None or after is None:
            changed = watched
        else:
            changed = [n for n in watched if _version(before, n) != _version(after, n)]
        _owe(state, spec.brew_units, "brews", changed)
        if rc != 0:
            log(f"Failed to install formulae: {stderr}", Color.RED)
            success = False
            # brew installs targets in order, so an earlier one can land before
            # a later failure. Recording none of them would leave a package we
            # installed permanently unowned and never cleaned up.
            subset = _installed_subset(brew, env, brews_to_install, "--formula")
            if subset is not None:
                inst_brews |= subset
                _owe(state, spec.brew_units, "brews", subset)
        else:
            inst_brews |= set(brews_to_install)
            _owe(state, spec.brew_units, "brews", brews_to_install)
    casks_to_install = [n for n in plan["casks_install"] if n not in blocked["casks"]]
    if casks_to_install:
        log(f"Installing casks: {', '.join(casks_to_install)}", Color.GREEN)
        cmd = [brew, "install", "--cask"]
        if spec.no_quarantine:
            cmd.append("--no-quarantine")
        cmd += casks_to_install
        rc, _, stderr = run_command(cmd, env)
        if rc != 0:
            log(f"Failed to install casks: {stderr}", Color.RED)
            success = False
            subset = _installed_subset(brew, env, casks_to_install, "--cask")
            if subset is not None:
                inst_casks |= subset
                _owe(state, spec.cask_units, "casks", subset)
        else:
            inst_casks |= set(casks_to_install)
            _owe(state, spec.cask_units, "casks", casks_to_install)

    # --- Removals ---
    zap = spec.cleanup == "zap"
    cask_cmd = [brew, "uninstall", "--cask"] + (["--zap"] if zap else [])
    removals = []
    cleanup_failed = False
    if cleanup_planned:
        # One package per command, casks then formulae, dependents first, so a
        # refusal blocks only itself. Homebrew's own autoremove after each
        # uninstall would delete listed orphans and pending deps out of order.
        rm_env = {**env, "HOMEBREW_NO_AUTOREMOVE": "1"}
        removals += [
            (cask_cmd, c, inst_casks, "--cask")
            for c in clean["cask_order"]
            if c not in moved["casks"]
        ]
        removals += [
            ([brew, "uninstall"], f, inst_brews, "--formula")
            for f in clean["brew_order"]
            if f not in moved["brews"]
        ]
        for cmd, name, owned, kind in removals:
            log(f"{'Zapping' if kind == '--cask' and zap else 'Removing'} {name}", Color.RED)
            if not _remove(brew, rm_env, cmd, [name], owned, kind):
                success = False
                cleanup_failed = True
    else:
        for cmd, names, owned, kind in (
            (
                [brew, "uninstall"],
                [n for n in plan["brews_remove"] if n not in moved["brews"]],
                inst_brews,
                "--formula",
            ),
            (
                cask_cmd,
                [n for n in plan["casks_remove"] if n not in moved["casks"]],
                inst_casks,
                "--cask",
            ),
        ):
            if names:
                removals.append(names)
                verb = "Zapping" if cmd is cask_cmd and zap else "Removing"
                log(f"{verb} {', '.join(names)}", Color.RED)
                if not _remove(brew, env, cmd, names, owned, kind):
                    success = False

    # --- Mac App Store apps ---
    mas_to_install, mas_to_remove = plan["mas_install"], plan["mas_remove"]
    if (mas_to_install or mas_to_remove) and not (mas := _mas_bin_from_env(env)):
        log("mas not found, skipping Mac App Store apps", Color.RED)
        success = False
    elif mas_to_install or mas_to_remove:
        # Removals run first: a same-name app_id swap ({"App": 1} -> {"App": 2})
        # queues both a remove (old id) and an install (new id) under one name.
        # Installing first then popping the name would drop the fresh entry from
        # state, so reconcile removals before installs.
        blocked = set()
        for name, app_id in mas_to_remove:
            log(f"Removing Mac App Store app: {name} ({app_id})", Color.RED)
            rc, _, stderr = run_command([mas, "uninstall", str(app_id)], env)
            if rc != 0:
                log(f"Failed to remove {name}: {stderr}", Color.RED)
                success = False
                blocked.add(name)
            else:
                inst_mas.pop(name, None)
        for name, app_id in mas_to_install:
            if name in blocked:
                # Installing would overwrite the record of the old id still on disk.
                log(f"Not installing {name} ({app_id}): removing its old id failed", Color.YELLOW)
                continue
            log(f"Installing Mac App Store app: {name} ({app_id})", Color.GREEN)
            rc, _, stderr = run_command([mas, "install", str(app_id)], env)
            if rc != 0:
                log(f"Failed to install {name}: {stderr}", Color.RED)
                success = False
            else:
                inst_mas[name] = app_id

    # --- Autoremove orphaned deps; cleanup already removed the ones it listed ---
    # A move's uninstall ran without autoremove, so the new package's deps
    # were kept until it was installed.
    # Not in the INSTALL phase of a split run: a runtime another section still
    # needs must stay until REMOVE, so it is owed in state.
    moves_done = (phase is None and replaced) or owed
    autoremove_failed = False
    if (removals or moves_done) and not cleanup_planned:
        rc, stdout, stderr = run_command([brew, "autoremove"], env)
        if rc == 0 and stdout.strip():
            log("Autoremoved orphaned deps", Color.RED)
        elif rc != 0:
            log(f"Failed to autoremove: {stderr}", Color.RED)
            autoremove_failed = True

    # --- Untap and untrust last, once nothing installed still loads from them ---
    # A dropped package still installed (failed removal, or a move not yet run)
    # keeps its tap: brew refuses the untap. The next run retries it.
    leftover = (set(whole["brews_remove"]) & inst_brews) | (set(whole["casks_remove"]) & inst_casks)
    in_use = {_tap_of(n) for n in leftover}
    for tap in sorted(set(plan["taps_remove"]) | set(clean["taps"])):
        if _normalize_tap(tap).lower() in in_use:
            log(f"Keeping tap {tap}: a package from it is still installed", Color.YELLOW)
            continue
        log(f"Untapping {tap}", Color.RED)
        rc, _, stderr = run_command([brew, "untap", tap], env)
        if rc != 0:
            log(f"Failed to untap {tap}: {stderr}", Color.RED)
            success = False
        else:
            inst_taps.discard(tap)
    for tap in plan["trust_remove"]:
        log(f"Untrusting tap {tap}", Color.RED)
        rc, _, stderr = run_command([brew, "untrust", "--tap", tap], env)
        if rc != 0:
            log(f"Failed to untrust tap {tap}: {stderr}", Color.RED)
            success = False
        else:
            inst_trust.discard(tap)

    _record(state, inst_brews, inst_casks, inst_taps, inst_mas, inst_trust)
    # Still owed until an autoremove succeeds.
    # Cleanup stands in for autoremove only when all its removals worked.
    unpaid = autoremove_failed or (cleanup_planned and cleanup_failed)
    if (phase == INSTALL and (replaced or owed_before)) or (moves_done and unpaid):
        state["brew"][_AUTOREMOVE_OWED] = True
    return success


def diff_brew(brew_config, state: Dict, update: bool = False) -> List[Tuple[str, List[str]]]:
    """Dry-run rows for `tools diff`, as (subsection, rows) pairs."""
    if sys.platform != "darwin":
        return []
    spec, errors = parse_brew(brew_config)
    if errors:
        return [("errors", [f"    ! {err}" for err in errors])]

    prev = _resolve_renames(spec, state.get("brew", {}))
    plan = _plan(spec, prev)
    brew = _brew_bin()
    notes = []
    link_notes = []
    unlinked: Dict[str, bool] = {}
    if spec.link and brew:
        unlinked, err = _unlinked(brew, _brew_env(brew, spec, update), spec.link)
        if err:
            link_notes.append(f"    ? cannot check links: {err}")
    if (any(plan.values()) or spec.cleanup or unlinked) and (refusal := _nix_managed_error()):
        return [("errors", [f"    ! {refusal}"])]
    clean = _no_cleanup()
    cleanup_planned = False
    if spec.cleanup and brew:
        live, err = query_installed(brew, _brew_env(brew, spec), spec, _moving(plan))
        if err:
            notes.append(f"    ? cannot plan cleanup: {err}")
        elif live["deferred"]:
            notes.append(f"    ? cleanup deferred until tapped: {', '.join(live['deferred'])}")
        else:
            clean = cleanup_targets(spec, prev, plan, live)
            cleanup_planned = True
    # Without brew, deploy installs it only when there is install or removal work.
    bootstrap = []
    if not brew and any(plan.values()):
        bootstrap = ["    + install Homebrew (brew not found)"]
    upgrade = {"brews": [], "casks": [], "mas": []}
    if update and (brew or bootstrap):
        upgrade["brews"] = sorted(set(prev.get("brews", [])) & spec.brews)
        upgrade["casks"] = sorted(set(prev.get("casks", [])) & spec.casks)
        if upgrade["brews"] or upgrade["casks"]:
            bootstrap.append("    ~ update Homebrew (brew update)")
        if brew and _mas_bin_from_env(_brew_env(brew, spec, update)):
            prev_ids = {str(i) for i in dict(prev.get("masApps", {})).values()}
            upgrade["mas"] = sorted((n, i) for n, i in spec.mas.items() if str(i) in prev_ids)

    unowned = " (not installed by tools)"
    cask_verb = "zap" if spec.cleanup == "zap" else "remove"
    taps = [f"    + tap {t}" for t in plan["taps_add"]]
    taps += [f"    - untap {t}" for t in plan["taps_remove"]]
    taps += [f"    - untap {t}{unowned}" for t in clean["taps"]]
    trust = [f"    + trust tap {t}" for t in plan["trust_add"]]
    trust += [f"    - untrust tap {t}" for t in plan["trust_remove"]]
    brews = [
        row
        for f in plan["brews_install"]
        for row in [f"    + install {f}"]
        + [f"      notify: {u}" for u in spec.brew_units.get(f, [])]
    ]
    brews += [f"    - remove {f}" for f in plan["brews_remove"]]
    brews += [f"    - remove {f}{unowned}" for f in clean["brews"]]
    brews += [f"    - remove {f} (dependency nothing else needs)" for f in clean["orphans"]]
    if (plan["brews_remove"] or plan["casks_remove"]) and not cleanup_planned:
        brews.append("    - autoremove dependencies nothing else needs")
    brews += [f"    ~ upgrade {f}" for f in upgrade["brews"]]
    brews += [f"    ~ link {f} (installed, not linked)" for f in unlinked]
    brews += link_notes
    casks = [
        row
        for c in plan["casks_install"]
        for row in [f"    + install {c}"]
        + [f"      notify: {u}" for u in spec.cask_units.get(c, [])]
    ]
    casks += [f"    - {cask_verb} {c}" for c in plan["casks_remove"]]
    casks += [f"    - {cask_verb} {c}{unowned}" for c in clean["casks"]]
    casks += [f"    ~ upgrade {c}" for c in upgrade["casks"]]
    # Mac App Store apps are reconciled by deploy, so they have to appear here
    # too — otherwise a MAS-only difference short-circuits and its uninstalls
    # never show up in the approval preview.
    mas = [f"    + install {n} ({i})" for n, i in plan["mas_install"]]
    mas += [f"    - remove {n} ({i})" for n, i in plan["mas_remove"]]
    mas += [f"    ~ upgrade {n} ({i})" for n, i in upgrade["mas"]]

    rows = (
        ("homebrew", bootstrap),
        ("taps", taps),
        ("trust", trust),
        ("brews", brews),
        ("casks", casks),
        ("masApps", mas),
        ("cleanup", notes),
    )
    return [(title, items) for title, items in rows if items]
