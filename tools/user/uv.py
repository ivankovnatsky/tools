import glob
import json
import os
import posixpath
import re
import subprocess
import tomllib
from typing import Dict, List, Optional
from urllib.parse import unquote, urlsplit

from tools.log import Color, debug, log
from tools.user import files as files_section
from tools.user import secrets_flow
from tools.util import (
    binary_missing,
    checked_packages,
    for_each_ordered,
    get_pkg_commit,
    get_pkg_source,
    get_pkg_version,
    install_jobs,
    pkg_install_spec,
    pkg_state_entry,
    pkg_unpinned,
    run_command,
    version_changed,
)


def _uv_commit_spec(source: str, commit: str) -> str:
    """Pin `source` to `commit`: the ref goes before any `#fragment`."""
    base, sep, fragment = source.partition("#")
    return f"{base}@{commit}{sep}{fragment}"


def _git(args: List[str], cwd: Optional[str] = None) -> tuple[int, str]:
    """(returncode, stdout) of a non-interactive git command; 127 if it cannot run."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ssh = env.get("GIT_SSH_COMMAND")
    if not ssh and not env.get("GIT_SSH"):
        # GIT_SSH_COMMAND overrides core.sshCommand, so carry that over.
        ssh = _git_output(["config", "--get", "core.sshCommand"], env, cwd) or "ssh"
    if ssh:
        env["GIT_SSH_COMMAND"] = f"{ssh} -o BatchMode=yes"
    return _git_run(args, env, cwd)


def _git_output(args: List[str], env: Dict, cwd: Optional[str]) -> str:
    code, out = _git_run(args, env, cwd)
    return out.strip() if code == 0 else ""


def _local_git(args: List[str], repo: str) -> tuple[int, str]:
    """(returncode, stdout) of a git command that must not reach the network."""
    return _git_run(args, {**os.environ, "GIT_NO_LAZY_FETCH": "1"}, repo)


def _git_run(args: List[str], env: Dict, cwd: Optional[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            env=env,
            cwd=cwd,
            timeout=60,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 127, ""
    return result.returncode, result.stdout


def _split_git_source(source: str):
    """``git+<url>[@ref][#subdirectory=dir]`` -> (url, ref, subdirectory), or None."""
    if not isinstance(source, str) or not source.startswith("git+"):
        return None
    base, _, fragment = source[4:].partition("#")
    subdirectory = ""
    for part in fragment.split("&") if fragment else []:
        key, _, value = part.partition("=")
        if key == "subdirectory":
            subdirectory = value.strip("/")
    ref = ""
    head, sep, tail = base.rpartition("@")
    if sep and "://" in head and "/" in head.split("://", 1)[1]:
        base, ref = head, tail
    return base, ref, subdirectory


def _same_url(a: str, b: str) -> bool:
    def norm(url):
        url = url.rstrip("/")
        return url[:-4] if url.endswith(".git") else url

    return norm(a) == norm(b)


def _installed_commit(pkg: str, tool_dir: str, url: str, subdirectory: str) -> str:
    """Commit uv installed ``pkg`` from, per the tool venv's direct_url.json."""
    name = re.sub(r"[-_.]+", "-", pkg).lower()
    pattern = os.path.join(
        os.path.expanduser(tool_dir), name, "lib", "python*", "site-packages", "*.dist-info"
    )
    commits = set()
    for dist_info in glob.glob(pattern):
        try:
            with open(os.path.join(dist_info, "direct_url.json")) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("vcs_info"), dict):
            continue
        if not _same_url(str(data.get("url", "")), url):
            continue
        if str(data.get("subdirectory", "")).strip("/") != subdirectory:
            continue
        commits.add(str(data["vcs_info"].get("commit_id", "")))
    return commits.pop() if len(commits) == 1 else ""


def _remote_commit(url: str, ref: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref
    ref = ref or "HEAD"
    code, out = _git(["ls-remote", url, ref, f"{ref}^{{}}"])
    if code != 0:
        return ""
    refs = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        refs[name] = sha
    shas = {refs.get(f"{n}^{{}}", sha) for n, sha in refs.items() if not n.endswith("^{}")}
    return shas.pop() if len(shas) == 1 else ""


def _uv_table(pyproject: Dict):
    tool = pyproject.get("tool", {})
    return tool.get("uv", {}) if isinstance(tool, dict) else None


def _uses_workspace(pyproject: Dict) -> bool:
    uv = _uv_table(pyproject)
    if not isinstance(uv, dict):
        return True
    sources = uv.get("sources", {})
    if not isinstance(sources, dict):
        return True
    for spec in sources.values():
        for entry in spec if isinstance(spec, list) else [spec]:
            if isinstance(entry, dict) and entry.get("workspace"):
                return True
    return False


def _declares_workspace(repo: str, commit: str, path: str) -> bool:
    code, out = _local_git(["show", f"{commit}:{path}"], repo)
    if code != 0:
        return False
    try:
        uv = _uv_table(tomllib.loads(out))
    except tomllib.TOMLDecodeError:
        return True
    return not isinstance(uv, dict) or "workspace" in uv or "sources" in uv


def _ancestor_workspace(repo: str, commit: str, subdirectory: str, cache: Dict) -> bool:
    """A pyproject.toml above the package, up to the repo root, declares a uv
    workspace or sources (members can then build from anywhere in it)."""
    parent = subdirectory
    while parent:
        parent = posixpath.dirname(parent)
        path = f"{parent}/pyproject.toml" if parent else "pyproject.toml"
        key = ("workspace", repo, commit, path)
        if key not in cache:
            cache[key] = _declares_workspace(repo, commit, path)
        if cache[key]:
            return True
    return False


def _build_paths(repo: str, commit: str, subdirectory: str, cache: Dict) -> Optional[List[str]]:
    """Repo paths a subdirectory package builds from: itself plus the ``../`` paths
    its pyproject.toml names (hatch force-include, path sources); None when one
    leaves the repo or the file cannot be read."""
    code, out = _local_git(["show", f"{commit}:{subdirectory}/pyproject.toml"], repo)
    if code != 0:
        return None
    try:
        data = tomllib.loads(out)
    except tomllib.TOMLDecodeError:
        return None
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(k)
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str) and (
            value == ".." or value.startswith("../") or "/../" in value or value.endswith("/..")
        ):
            found.add(value)

    if _uses_workspace(data) or _ancestor_workspace(repo, commit, subdirectory, cache):
        return None
    walk(data)
    paths = [subdirectory]
    for rel in sorted(found):
        path = posixpath.normpath(posixpath.join(subdirectory, rel))
        if path == ".." or path.startswith("../") or posixpath.isabs(path):
            return None
        paths.append(path)
    return paths


CURRENT, BEHIND, UNKNOWN = "current", "behind", "unknown"


def _local_status(pkg: str, parsed: tuple, tool_dir: str, cache: Dict) -> tuple[str, str]:
    """(status, detail) of an installed ``git+file://`` package against its checkout.

    BEHIND: files it builds from differ between the two commits, or that cannot be
    narrowed down; an upgrade then makes the commits equal. UNKNOWN: the install
    or the checkout cannot be read, or the checkout lacks the installed commit."""
    key = ("status", pkg)
    if key not in cache:
        cache[key] = _compare_local(pkg, parsed, tool_dir, cache)
    return cache[key]


def _compare_local(pkg: str, parsed: tuple, tool_dir: str, cache: Dict) -> tuple[str, str]:
    url, ref, subdirectory = parsed
    installed = _installed_commit(pkg, tool_dir, url, subdirectory)
    if not installed:
        return UNKNOWN, "no installed commit recorded for this source"
    repo = _local_repo(url)
    key = ("file", repo, ref)
    if key not in cache:
        code, out = _local_git(["rev-parse", "--verify", f"{ref or 'HEAD'}^{{commit}}"], repo)
        cache[key] = out.strip() if code == 0 else ""
    target = cache[key]
    if not target:
        return UNKNOWN, f"cannot read {ref or 'HEAD'} in {repo}"
    if installed == target:
        return CURRENT, ""
    paths = _build_paths(repo, target, subdirectory, cache) if subdirectory else None
    if paths is None:
        # An empty subdirectory names the commit's root tree.
        for name, what in (
            (f"{installed}^{{commit}}", f"commit {installed[:7]}"),
            (f"{target}:{subdirectory}", f"{subdirectory} at {target[:7]}"),
        ):
            if _local_git(["cat-file", "-e", name], repo)[0] != 0:
                return UNKNOWN, f"no {what} in {repo}"
    else:
        code, _ = _local_git(["diff", "--quiet", installed, target, "--", *paths], repo)
        if code == 0:
            return CURRENT, ""
        if code != 1:
            return UNKNOWN, f"cannot compare {installed[:7]} with {target[:7]} in {repo}"
    return BEHIND, f"{installed[:7]} -> {target[:7]}"


def _local_repo(url: str) -> str:
    return unquote(urlsplit(url).path)


def _pinned_ref(repo: str, ref: str, cache: Dict) -> bool:
    """``ref`` is a tag or a commit, not a branch."""
    key = ("pinned", repo, ref)
    if key not in cache:
        code, out = _local_git(["rev-parse", "--symbolic-full-name", ref], repo)
        cache[key] = code == 0 and (not out.strip() or out.startswith("refs/tags/"))
    return cache[key]


def follow_status(
    pkg: str, pkg_info: Dict, tool_dir: Optional[str], cache: Dict
) -> Optional[tuple[str, str]]:
    """`_local_status` of a package `updates: follow` covers, else None: other
    sources need the network, and a pinned one stays where it is."""
    parsed = _split_git_source(get_pkg_source(pkg_info))
    if not parsed or not tool_dir or not pkg_unpinned(pkg_info):
        return None
    url, ref, _ = parsed
    if not url.startswith("file://") or (ref and _pinned_ref(_local_repo(url), ref, cache)):
        return None
    return _local_status(pkg, parsed, tool_dir, cache)


def follows(uv_config) -> bool:
    return isinstance(uv_config, dict) and uv_config.get("updates") == "follow"


def _git_source_unchanged(pkg: str, pkg_info: Dict, tool_dir: str, cache: Dict) -> bool:
    """The git source's commit (for a local checkout, the files its subdirectory
    builds from) matches what uv installed; False whenever that is unknown.
    uv builds git sources from a commit, so a dirty working tree does not count."""
    parsed = _split_git_source(get_pkg_source(pkg_info))
    if not parsed or not tool_dir:
        return False
    url, ref, subdirectory = parsed
    if url.startswith("file://"):
        return _local_status(pkg, parsed, tool_dir, cache)[0] == CURRENT
    installed = _installed_commit(pkg, tool_dir, url, subdirectory)
    if not installed:
        return False
    key = ("remote", url, ref)
    if key not in cache:
        cache[key] = _remote_commit(url, ref)
    return cache[key] == installed


def _context(paths: Dict, state: Dict):
    """(context, (old context, packages tracked there) when it moved, live tracked names)."""
    state_packages = set(state.get("uv", {}).get("packages", {}).keys())
    if not (paths.get("uvBin") and paths.get("uvToolDir")):
        return None, None, state_packages
    context = f"{paths['uvBin']}|{paths['uvToolDir']}"
    old = state.get("uv", {}).get("context", context)
    if old != context:
        return context, (old, state_packages), set()
    return context, None, state_packages


def plan_removals(packages: Dict, paths: Dict, state: Dict) -> Dict:
    context, released, state_packages = _context(paths, state)
    return {
        "context": context,
        "released": released,
        "remove": sorted(state_packages - set(packages)),
    }


def _links_into(path: str, tool_dir: str) -> bool:
    if not os.path.islink(path):
        return False
    root = os.path.join(os.path.realpath(os.path.expanduser(tool_dir)), "")
    return os.path.realpath(path).startswith(root)


def _venv_python_stale(pkg: str, tool_dir: str) -> bool:
    """The tool venv's base interpreter is gone or in /nix/store (nix-gc deletes it)."""
    name = re.sub(r"[-_.]+", "-", pkg).lower()
    cfg = os.path.join(os.path.expanduser(tool_dir), name, "pyvenv.cfg")
    try:
        with open(cfg) as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() == "home":
            home = value.strip()
            return home.startswith("/nix/store/") or not os.path.isdir(home)
    return False


def _real_dir(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def _old_dirs(paths: Dict, dirs) -> set:
    """``dirs`` minus empty ones and the current uvToolDir (a uvBin-only move)."""
    current = paths.get("uvToolDir")
    current = _real_dir(current) if current else None
    return {d for d in dirs if d and _real_dir(d) != current}


def _old_tool_dirs(paths: Dict, state: Dict, released) -> list:
    """Released tool dirs some entry point in uvBin still links into."""
    old_dirs = _old_dirs(paths, set(state.get("uv", {}).get("oldToolDirs") or []) | set(released))
    bin_dir = os.path.expanduser(paths["uvBin"])
    try:
        names = os.listdir(bin_dir)
    except OSError:
        return sorted(old_dirs)
    paths_in_bin = [os.path.join(bin_dir, n) for n in names]
    return sorted(d for d in old_dirs if any(_links_into(x, d) for x in paths_in_bin))


def _blocked(packages: Dict, paths: Dict, state: Dict, files_declared) -> Dict[str, Dict]:
    """Binaries in the way of a fresh install that are ours to replace.

    ``force``: package to the old tool dir its entry point links into, left by a
    released context (uv refuses to overwrite them); kept in state as
    ``oldToolDirs`` until those packages install. ``takeover``: an undeclared
    `files` copy, deleted first; None for ``files_declared`` (--only)
    skips it."""
    _, released, state_packages = _context(paths, state)
    old_dirs = list(state.get("uv", {}).get("oldToolDirs") or [])
    if released and isinstance(released[0], str):
        old_dirs.append(released[0].partition("|")[2])
    old_dirs = sorted(_old_dirs(paths, old_dirs))
    force, takeover = {}, {}
    for pkg, pkg_info in packages.items():
        binary = pkg_info.get("binary")
        if pkg in state_packages or not binary or not paths.get("uvBin"):
            continue
        path = os.path.join(os.path.expanduser(paths["uvBin"]), binary)
        old = next((d for d in old_dirs if _links_into(path, d)), None)
        if old:
            force[pkg] = old
        elif (
            files_declared is not None
            and os.path.lexists(path)
            and files_section.stale_copy(path, state, files_declared)
        ):
            takeover[pkg] = path
    return {"force": force, "takeover": takeover}


def plan_installs(
    packages: Dict,
    paths: Dict,
    state: Dict,
    update: bool = False,
    files_declared: Optional[files_section.Declared] = None,
    follow: bool = False,
    git_cache: Optional[Dict] = None,
) -> Dict:
    """Run after removals: a removal can take a binary another package declares."""
    _, _, state_packages = _context(paths, state)
    actions = []
    git_cache = {} if git_cache is None else git_cache
    tool_dir = paths.get("uvToolDir")
    for pkg, pkg_info in packages.items():
        if pkg not in state_packages:
            actions.append((pkg, "install"))
        elif version_changed(pkg, pkg_info, state.get("uv", {}).get("packages", {})):
            actions.append((pkg, "update"))
        elif paths.get("uvBin") and binary_missing(pkg_info, paths["uvBin"]):
            actions.append((pkg, "reinstall"))
        elif paths.get("uvToolDir") and _venv_python_stale(pkg, paths["uvToolDir"]):
            actions.append((pkg, "python"))
        elif (
            update
            and pkg_unpinned(pkg_info)
            and not _git_source_unchanged(pkg, pkg_info, tool_dir, git_cache)
        ):
            actions.append((pkg, "upgrade"))
        elif (
            follow
            and not update
            and (follow_status(pkg, pkg_info, tool_dir, git_cache) or ("",))[0] == BEHIND
        ):
            actions.append((pkg, "upgrade"))
    units, unit_errors = secrets_flow.parse_package_units("uv", packages)
    blocked = _blocked(packages, paths, state, files_declared)
    # Deploy skips a package with a restartUnits error, so its files copy stays.
    blocked["takeover"] = {k: v for k, v in blocked["takeover"].items() if k in units}
    return {"actions": actions, "units": units, "unit_errors": unit_errors, **blocked}


def plan(
    packages: Dict,
    paths: Dict,
    state: Dict,
    update: bool = False,
    files_declared: Optional[files_section.Declared] = None,
    follow: bool = False,
    git_cache: Optional[Dict] = None,
) -> Dict:
    """What deploy does with uv packages; the preview renders the same plan."""
    return {
        **plan_removals(packages, paths, state),
        **plan_installs(packages, paths, state, update, files_declared, follow, git_cache),
    }


def local_statuses(packages: Dict, paths: Dict, actions, git_cache: Dict) -> Dict:
    """`follow_status` of each installed package that ``actions`` upgrades or leaves alone."""
    kinds = dict(actions)
    found = {
        pkg: follow_status(pkg, pkg_info, paths.get("uvToolDir"), git_cache)
        for pkg, pkg_info in packages.items()
        if kinds.get(pkg, "upgrade") == "upgrade"
    }
    return {pkg: status for pkg, status in found.items() if status}


def install_uv_packages(
    packages: Dict,
    paths: Dict,
    state: Dict,
    update: bool = False,
    files_declared: Optional[files_section.Declared] = None,
    follow: bool = False,
):
    """``files_declared``: `files.declared_targets` of the full config, or None
    (--only) to leave stale `files` copies alone. ``follow``: upgrade the packages
    `follow_status` finds behind, without ``update``."""
    packages, ok = checked_packages("uv", packages)
    if not ok:
        return False

    # Fail with a clear message instead of a KeyError traceback when the
    # paths a reconcile would need are not configured.
    missing = [k for k in ("uv", "uvBin", "uvToolDir") if not paths.get(k)]
    if missing:
        log(
            "uv: required paths missing "
            f"({', '.join('paths.' + k for k in missing)}), cannot reconcile",
            Color.RED,
        )
        return False

    # Ownership is only meaningful against the tool dir it was recorded for
    # (see bun/npm prefix): after a relocation, uninstalling by name would hit
    # whatever occupies the new location, and "already installed" entries
    # would never materialize there.
    p = plan_removals(packages, paths, state)
    context = p["context"]
    if p["released"]:
        log("uv tool dir changed, releasing previously tracked packages", Color.YELLOW)
        state.setdefault("uv", {})["packages"] = {}

    state_pkgs = state.get("uv", {}).get("packages", {})
    state_packages = set(state_pkgs.keys())
    # tracked mirrors what is actually installed; we mutate it as removes and
    # installs succeed, then persist it. This keeps failed removals and any
    # already-installed packages when a later step fails (state is the only
    # record of installed tools now).
    tracked = dict(state_pkgs)
    success = True

    env = os.environ.copy()
    env["PATH"] = f"{paths['uv']}:{env.get('PATH', '')}"
    env["UV_TOOL_BIN_DIR"] = paths["uvBin"]
    env["UV_TOOL_DIR"] = paths["uvToolDir"]
    env["UV_LINK_MODE"] = "copy"
    # uv exits 2 when --managed-python meets UV_PYTHON_PREFERENCE.
    for var in ("UV_PYTHON_PREFERENCE", "UV_NO_MANAGED_PYTHON"):
        env.pop(var, None)
    # uv serializes tool installs on a tool-dir lock and gives up after 5 min by
    # default; concurrent installs queue on it.
    env.setdefault("UV_LOCK_TIMEOUT", "3600")

    # CLEANUP: uv tool uninstall is keyed by package name. Keep failed removals
    # tracked so the next run retries them.
    to_remove = p["remove"]
    if to_remove:
        log(f"Removing UV packages: {', '.join(to_remove)}", Color.RED)
        for pkg in to_remove:
            cmd = [f"{paths['uv']}/uv", "tool", "uninstall", pkg]
            returncode, _, stderr = run_command(cmd, env)
            if returncode != 0:
                log(f"Failed to remove UV package {pkg}: {stderr}", Color.RED)
                success = False
            else:
                log(f"Removed: {pkg}", Color.GREEN)
                tracked.pop(pkg, None)

    # Install missing packages, reinstall on version change or when a declared
    # binary is gone. Persist each success so a later failure does not discard
    # progress.
    p = plan_installs(packages, paths, state, update, files_declared, follow)
    to_install = [pkg for pkg, kind in p["actions"] if kind != "upgrade"]
    units = p["units"]
    for err in p["unit_errors"].values():
        log(err, Color.RED)
        success = False
    if to_install:
        log(f"Installing UV packages: {', '.join(to_install)}", Color.GREEN)
        # Commands run concurrently; logging, state and restartUnits stay on this
        # thread in declared order.
        batch = []
        for pkg in to_install:
            if pkg not in units:
                continue
            pkg_info = packages[pkg]
            source = get_pkg_source(pkg_info)
            commit = get_pkg_commit(pkg_info)
            if source and commit:
                spec = _uv_commit_spec(source, commit)
            else:
                spec = pkg_install_spec(pkg, get_pkg_version(pkg_info), source)
            if pkg in p["takeover"]:
                path = p["takeover"][pkg]
                released = files_section.release_to(path, state, files_declared)
                if released is False:
                    log(f"Failed to install UV package {spec}: {path} is in the way", Color.RED)
                    success = False
                    continue
                if released:
                    log(f"Deleted {path}: uv now installs it", Color.YELLOW)
            cmd = [f"{paths['uv']}/uv", "tool", "install", spec]
            # Force reinstall if already present (version changed, binary or python gone),
            # or over an entry point the old tool dir left behind.
            if pkg in state_packages or pkg in p["force"]:
                cmd.append("--force")
            # The nix-built tools wrapper puts its /nix/store python first on PATH.
            cmd.append("--managed-python")
            batch.append((pkg, spec, cmd))
        # Two packages exposing one executable must install in config order, so the
        # later one owns it as before; the name is `binary`, else the package name.
        names = [packages[pkg].get("binary") or pkg for pkg, _, _ in batch]
        jobs = install_jobs() if len(set(names)) == len(names) else 1
        failed = []

        def record(entry, result):
            pkg, spec, _ = entry
            returncode, _, stderr = result
            if returncode != 0:
                log(f"Failed to install UV package {spec}: {stderr}", Color.RED)
                failed.append(pkg)
                return
            log(f"Installed: {spec}", Color.GREEN)
            tracked[pkg] = pkg_state_entry(packages[pkg])
            state.setdefault("uv", {})["packages"] = tracked
            secrets_flow.owe_restarts(state, units[pkg], f"uv/{pkg}")

        for_each_ordered(lambda entry: run_command(entry[2], env), batch, jobs, record)
        success = success and not failed
    elif not to_remove:
        debug("All UV packages already installed", Color.BLUE)

    # Sequential: `uv tool upgrade` takes the tool-dir lock before resolving.
    for pkg in (pkg for pkg, kind in p["actions"] if kind == "upgrade"):
        if pkg in units:
            log(f"Upgrading UV package: {pkg}", Color.BLUE)
            cmd = [f"{paths['uv']}/uv", "tool", "upgrade", pkg]
            returncode, _, stderr = run_command(cmd, env)
            if returncode != 0:
                log(f"Failed to upgrade UV package {pkg}: {stderr}", Color.RED)
                success = False
            else:
                secrets_flow.owe_restarts(state, units[pkg], f"uv/{pkg}")

    # Refresh metadata for desired packages already installed and unchanged
    # (drops any legacy fields such as the old "binary").
    for pkg, pkg_info in packages.items():
        if pkg in tracked and pkg not in to_install:
            tracked[pkg] = pkg_state_entry(pkg_info)

    if tracked != state_pkgs:
        state.setdefault("uv", {})["packages"] = tracked
    state.setdefault("uv", {})["context"] = context
    # A failed install still needs --force next run, after the context is saved.
    old_dirs = _old_tool_dirs(paths, state, p["force"].values())
    if old_dirs:
        state["uv"]["oldToolDirs"] = old_dirs
    else:
        state["uv"].pop("oldToolDirs", None)

    return success
