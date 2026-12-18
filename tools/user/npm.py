import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, Optional, Tuple

from tools.log import Color, debug, log
from tools.user import secrets_flow
from tools.util import (
    binary_missing,
    checked_packages,
    for_each_ordered,
    get_pkg_post_install,
    get_pkg_subpackages,
    install_jobs,
    pkg_install_spec,
    pkg_spec_full,
    pkg_state_entry,
    pkg_unpinned,
    run_command,
    version_changed,
)

CONFIG_FILE_REMOVED = "configFile is no longer supported; manage the dotfile with files"


@dataclass(frozen=True)
class JsManager:
    """A prefix-based global JS package manager (npm, bun)."""

    section: str
    prefix: str  # paths key of the global bin dir that ownership is recorded against
    path: Tuple[str, ...]  # paths keys put on PATH; the first holds the CLI
    required: Tuple[str, ...]
    remove: str
    reinstall_missing: bool


NPM = JsManager("npm", "npmBin", ("nodejs",), ("nodejs", "npmBin"), "uninstall", True)


def _prefix(js: JsManager, paths: Dict, state: Dict):
    """((old prefix, packages tracked there) when the prefix moved, live tracked names)."""
    state_packages = set(state.get(js.section, {}).get("packages", {}).keys())
    old = state.get(js.section, {}).get("prefix", paths.get(js.prefix))
    if old != paths.get(js.prefix):
        return (old, state_packages), set()
    return None, state_packages


def plan_removals(packages: Dict, paths: Dict, state: Dict, js: JsManager = NPM) -> Dict:
    released, state_packages = _prefix(js, paths, state)
    return {
        "released": released,
        "state_packages": state_packages,
        "remove": sorted(state_packages - set(packages)),
    }


def plan_installs(
    packages: Dict, paths: Dict, state: Dict, update: bool = False, js: JsManager = NPM
) -> Dict:
    """Run after removals: a removal can take a binary another package declares."""
    _, state_packages = _prefix(js, paths, state)
    actions = []
    for pkg, pkg_info in packages.items():
        if pkg not in state_packages:
            actions.append((pkg, "install"))
        elif version_changed(pkg, pkg_info, state.get(js.section, {}).get("packages", {})):
            actions.append((pkg, "update"))
        elif (
            js.reinstall_missing
            and paths.get(js.prefix)
            and binary_missing(pkg_info, paths[js.prefix])
        ):
            actions.append((pkg, "reinstall"))
        elif update and pkg_unpinned(pkg_info):
            actions.append((pkg, "upgrade"))
    units, unit_errors = secrets_flow.parse_package_units(js.section, packages)
    return {"actions": actions, "units": units, "unit_errors": unit_errors}


def plan(packages: Dict, paths: Dict, state: Dict, update: bool = False) -> Dict:
    """What deploy does with npm packages; the preview renders the same plan."""
    return {
        **plan_removals(packages, paths, state),
        **plan_installs(packages, paths, state, update),
    }


def sync_global(
    js: JsManager,
    packages: Dict,
    paths: Dict,
    state: Dict,
    config: Dict,
    update: bool,
    run: Callable,
    plan_removals: Callable,
    plan_installs: Callable,
) -> Optional[SimpleNamespace]:
    """Remove undeclared packages, then install the declared ones.

    None when the section cannot run. `run` and the planners come from the
    calling module.
    """
    section = js.section
    packages, ok = checked_packages(section, packages)
    if not ok:
        return None
    if config.get("configFile") is not None:
        log(f"{section}: {CONFIG_FILE_REMOVED}", Color.RED)
        return None

    # Packages recorded against a different global prefix live somewhere we no
    # longer manage; uninstalling by name would hit whatever occupies the new
    # prefix under the same name.
    p = plan_removals(packages, paths, state)
    if p["released"]:
        log(f"{section} prefix changed, releasing previously tracked packages", Color.YELLOW)
        state.setdefault(section, {})["packages"] = {}
    state_packages = set(state.get(section, {}).get("packages", {}).keys())

    # Fail with a clear message instead of a KeyError traceback when the
    # paths a reconcile would need are not configured.
    if packages or state_packages:
        missing = [k for k in js.required if not paths.get(k)]
        if missing:
            log(
                f"{section}: required paths missing "
                f"({', '.join('paths.' + k for k in missing)}), cannot reconcile",
                Color.RED,
            )
            return None

    env = os.environ.copy()
    env["PATH"] = ":".join([paths.get(k, "") for k in js.path] + [env.get("PATH", "")])
    cli = f"{paths.get(js.path[0])}/{section}"

    state_changed = False
    success = True

    # 1. CLEANUP: Remove packages no longer in config (state is the source of
    # truth; removal is keyed by package name, not a binary path).
    # Keep failed removals in state so the next run retries them instead of
    # forgetting a package that is still installed.
    state_pkgs = state.get(section, {}).get("packages", {})
    to_remove = p["remove"]
    failed_removals: Dict[str, Dict] = {}

    if to_remove:
        log(f"Removing {section} packages: {', '.join(to_remove)}", Color.RED)
        returncode, _, stderr = run([cli, js.remove, "-g"] + to_remove, env)
        if returncode != 0:
            log(f"Failed to remove {section} packages: {stderr}", Color.RED)
            failed_removals = {pkg: state_pkgs[pkg] for pkg in to_remove}
            success = False
        state_changed = True

    p = plan_installs(packages, paths, state, update)
    units = p["units"]
    for err in p["unit_errors"].values():
        log(err, Color.RED)
        success = False

    # 2. INSTALL: Ensure all declared packages exist at correct version
    to_install = []
    to_install_names = []
    for pkg, _ in p["actions"]:
        if pkg in units:
            to_install.append(pkg_spec_full(pkg, packages[pkg]))
            to_install_names.append(pkg)
    # Entries with invalid restartUnits are not (re)installed: keep their old state.
    install_failed = {pkg for pkg in packages if pkg not in units}
    if to_install:
        log(f"Installing {section} packages: {', '.join(to_install)}", Color.GREEN)
        returncode, stdout, stderr = run([cli, "install", "-g"] + to_install, env)
        if returncode != 0:
            log(f"Failed to install {section} packages: {stderr}", Color.RED)
            # No early return: the removals above already mutated the system,
            # so state must still be rewritten or the next run retries the
            # removal of packages that are already gone — forever.
            success = False
            install_failed |= set(to_install_names)
        else:
            for pkg in to_install_names:
                secrets_flow.owe_restarts(state, units[pkg], f"{section}/{pkg}")
        state_changed = True

    if not to_remove and not to_install:
        debug(f"All {section} packages in sync", Color.BLUE)

    return SimpleNamespace(
        packages=packages,
        env=env,
        success=success,
        changed=state_changed,
        failed_removals=failed_removals,
        install_failed=install_failed,
        installed=to_install_names,
    )


def record_state(
    js: JsManager, r: SimpleNamespace, paths: Dict, state: Dict, entry: Callable
) -> None:
    """Rewrite tracked packages (always, even on partial failure). Failed
    removals are kept so cleanup retries; packages not (re)installed keep their
    old entry (or none) so the next run still sees the mismatch. Comparing the
    rebuilt entries persists a pure metadata change (e.g. shedding a legacy
    "binary" field) even on a no-op sync."""
    stored = state.get(js.section, {}).get("packages", {})
    tracked = dict(r.failed_removals)
    for pkg, pkg_info in r.packages.items():
        if pkg in r.install_failed:
            if pkg in stored:
                tracked[pkg] = stored[pkg]
            continue
        tracked[pkg] = entry(pkg, pkg_info)
    if r.changed or tracked != stored:
        state.setdefault(js.section, {})["packages"] = tracked
    state.setdefault(js.section, {})["prefix"] = paths.get(js.prefix)


def install_npm_packages(
    packages: Dict, paths: Dict, state: Dict, npm_config: Dict, update: bool = False
):
    """Declarative npm package management.

    Ensures all declared packages exist in ~/.npm/bin at the declared version.
    """
    r = sync_global(
        NPM, packages, paths, state, npm_config, update, run_command, plan_removals, plan_installs
    )
    if r is None:
        return False
    packages, env = r.packages, r.env

    # 3. POST-INSTALL: Run postInstall commands for packages that need them
    # npm global prefix layout: <prefix>/lib/node_modules/<pkg>
    post_install_failed: set = set()
    npm_lib = Path(paths.get("npmBin") or "").parent / "lib" / "node_modules"
    for pkg, pkg_info in packages.items():
        post_install = get_pkg_post_install(pkg_info)
        if not post_install:
            continue
        pkg_dir = npm_lib / pkg
        if not pkg_dir.exists():
            continue
        stored_post_install = (
            state.get("npm", {}).get("packages", {}).get(pkg, {}).get("postInstall", "")
        )
        # Run if: package was just installed, or postInstall command changed,
        # or never ran before
        just_installed = pkg in r.installed and pkg not in r.install_failed
        if just_installed or post_install != stored_post_install:
            log(f"Running postInstall for {pkg}: {post_install}", Color.GREEN)
            returncode, stdout, stderr = run_command(
                ["bash", "-c", post_install], env, cwd=str(pkg_dir)
            )
            if returncode != 0:
                log(f"postInstall failed for {pkg}: {stderr}", Color.RED)
                # Nothing on disk reveals that the hook did not run, so if the
                # command is still recorded as current it is never retried.
                post_install_failed.add(pkg)
            else:
                log(f"postInstall completed for {pkg}", Color.GREEN)
                r.changed = True

    # 4. SUBPACKAGES: Install additional deps inside package's node_modules
    # pkg -> its previously recorded subpackages, kept while an install is
    # pending or after it failed, so the next run still sees the mismatch.
    subpkg_failed: Dict[str, Dict] = {}
    subpkg_pending: Dict[str, Dict] = {}
    batch = []
    for pkg, pkg_info in packages.items():
        subpkgs = get_pkg_subpackages(pkg_info)
        if not subpkgs:
            continue
        pkg_dir = npm_lib / pkg
        if not pkg_dir.exists():
            log(f"Skipping subpackages for {pkg}: package dir not found", Color.YELLOW)
            continue
        # Compare declared subpackages with state to detect version changes
        stored_subpkgs = (
            state.get("npm", {}).get("packages", {}).get(pkg, {}).get("subpackages", {})
        )
        # Migrate from old list format to dict
        if isinstance(stored_subpkgs, list):
            stored_subpkgs = {}
        to_install_sub = []
        for sp_name, sp_info in subpkgs.items():
            sp_version = sp_info.get("version", "latest")
            # Normalize both sides to "latest": a stored entry without an
            # explicit version must not read as None and reinstall forever.
            stored = stored_subpkgs.get(sp_name)
            stored_version = stored.get("version", "latest") if stored is not None else None
            missing = not (pkg_dir / "node_modules" / sp_name).exists()
            version_diff = sp_version != stored_version
            if missing or version_diff:
                to_install_sub.append(pkg_install_spec(sp_name, sp_version))
        if to_install_sub:
            batch.append((pkg, pkg_dir, to_install_sub))
            subpkg_pending[pkg] = stored_subpkgs

    def install_sub(item) -> bool:
        pkg, pkg_dir, to_install_sub = item
        log(
            f"Installing subpackages for {pkg}: {', '.join(to_install_sub)}",
            Color.GREEN,
        )
        cmd = [f"{paths['nodejs']}/npm", "install", "--save=false"] + to_install_sub
        returncode, stdout, stderr = run_command(cmd, env, cwd=str(pkg_dir))
        if returncode != 0:
            log(f"Failed to install subpackages for {pkg}: {stderr}", Color.RED)
            return False
        log(f"Installed subpackages for {pkg}", Color.GREEN)
        return True

    def save():
        record_state(
            NPM,
            r,
            paths,
            state,
            lambda pkg, pkg_info: {
                **pkg_state_entry(pkg_info),
                "subpackages": {**subpkg_pending, **subpkg_failed}.get(
                    pkg, get_pkg_subpackages(pkg_info)
                ),
                # A failed hook records the empty "never ran" marker, so the next
                # run still sees a mismatch and retries it — keeping the old
                # command would mask a failure of an *unchanged* hook after a
                # version update.
                "postInstall": (
                    "" if pkg in post_install_failed else get_pkg_post_install(pkg_info)
                ),
            },
        )

    # Each install runs in its own package dir, so they do not share a lockfile.
    def record(item, ok: bool):
        pkg = item[0]
        stored_subpkgs = subpkg_pending.pop(pkg)
        if ok:
            r.changed = True
        else:
            subpkg_failed[pkg] = stored_subpkgs
        save()

    for_each_ordered(install_sub, batch, install_jobs(), record, prompts=False)

    save()
    return r.success and not subpkg_failed and not post_install_failed
