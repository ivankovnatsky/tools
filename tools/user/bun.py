from typing import Dict

from tools.user import npm
from tools.util import pkg_state_entry, run_command

BUN = npm.JsManager("bun", "bunBin", ("bun", "nodejs"), ("bun", "nodejs"), "remove", False)


def plan_removals(packages: Dict, paths: Dict, state: Dict) -> Dict:
    return npm.plan_removals(packages, paths, state, BUN)


def plan_installs(packages: Dict, paths: Dict, state: Dict, update: bool = False) -> Dict:
    return npm.plan_installs(packages, paths, state, update, BUN)


def plan(packages: Dict, paths: Dict, state: Dict, update: bool = False) -> Dict:
    """What deploy does with bun packages; the preview renders the same plan."""
    return {
        **plan_removals(packages, paths, state),
        **plan_installs(packages, paths, state, update),
    }


def install_bun_packages(
    packages: Dict, paths: Dict, state: Dict, bun_config: Dict, update: bool = False
):
    """Fully declarative bun package management.

    Ensures all declared packages exist in ~/.bun/bin at the declared version.
    """
    r = npm.sync_global(
        BUN, packages, paths, state, bun_config, update, run_command, plan_removals, plan_installs
    )
    if r is None:
        return False
    npm.record_state(BUN, r, paths, state, lambda _pkg, pkg_info: pkg_state_entry(pkg_info))
    return r.success
