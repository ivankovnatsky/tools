"""`tools validate`: every section's config checks, without running commands or writing."""

import os
from typing import Callable, Dict, List

from tools import selection
from tools.fsutil import is_within
from tools.mgmt import plan as mgmt_plan
from tools.user import (
    aur,
    curl_shell,
    dock,
    env,
    fetch,
    flatpak,
    ini,
    links,
    mcp,
    nix,
    pacman,
    plist,
    settingsctl,
    skills,
    sops,
    systemd,
    users,
)
from tools.user.files import _resolve_entries
from tools.user.npm import CONFIG_FILE_REMOVED
from tools.user.secrets_flow import parse_package_units
from tools.util import PACKAGE_SECTION_KEYS, package_entries, package_section_errors


def _packages(section: str) -> Callable:
    def check(raw, ctx) -> List[str]:
        errors = package_section_errors(section, raw)
        if errors:
            return errors
        if section in ("npm", "bun") and raw.get("configFile") is not None:
            errors.append(CONFIG_FILE_REMOVED)
        if "packages" not in raw:
            return errors
        entries, entry_errors = package_entries(section, raw["packages"])
        return errors + entry_errors + list(parse_package_units(section, entries)[1].values())

    return check


def _files(raw, ctx) -> List[str]:
    """A missing absolute source outside the config dir and ${toolsPath} is built or
    provided on the host; relative sources and those the repos ship must exist."""
    roots = [os.path.realpath(ctx.config_dir)]
    tools_path = (ctx.config.get("vars") or {}).get("toolsPath")
    if isinstance(tools_path, str) and tools_path:
        roots.append(os.path.realpath(os.path.expanduser(tools_path)))

    def host_path(source: str) -> bool:
        path = os.path.expanduser(source)
        if not os.path.isabs(path):
            return False
        path = os.path.realpath(path)
        return not os.path.lexists(path) and not any(is_within(path, r) for r in roots)

    errors = [
        e
        for system in (False, True)
        for e in _resolve_entries(raw, ctx.config_dir, system, host_path)[1]
    ]
    return list(dict.fromkeys(errors))


def _skills(raw, ctx) -> List[str]:
    if not isinstance(raw, dict):
        return [f"skills must be a mapping, got {type(raw).__name__}"]
    return skills.resolve(raw, ctx.config_dir, stale_ok=True)[1]


def _mgmt(raw, ctx) -> List[str]:
    return [f"{name}: {msg}" for name, msg in mgmt_plan(raw, ctx.config_dir)[1]]


def _flatpak(raw, ctx) -> List[str]:
    if not isinstance(raw, dict):
        return [f"flatpak must be a mapping, got {type(raw).__name__}"]
    return flatpak._desired_packages(raw)[1]


def _checks(platform: str) -> Dict[str, Callable]:
    def first(parse):
        return lambda raw, ctx: parse(raw)[-1]

    sel = selection._SECTIONS
    return {
        **{s: _packages(s) for s in PACKAGE_SECTION_KEYS},
        "mcp": lambda raw, ctx: mcp.config_errors(raw),
        "curlShell": first(curl_shell.parse),
        "sops": lambda raw, ctx: sops.parse_sops(raw).errors,
        "templates": sel["templates"].errors,
        "files": _files,
        "fetch": first(fetch.parse),
        "env": lambda raw, ctx: [] if raw is None else env.parse(raw)[1],
        "skills": _skills,
        "links": first(links.resolve),
        "brew": sel["brew"].errors,
        "flatpak": _flatpak,
        "pacman": first(pacman.parse),
        "aur": lambda raw, ctx: aur.parse(raw, ctx.config_dir)[1],
        "nix": first(nix.parse),
        "settingsctl": first(settingsctl.parse),
        "users": lambda raw, ctx: users.parse(raw, linux=platform == "linux")[1],
        "plist": first(plist.parse),
        "ini": first(ini.parse),
        "launchd": sel["launchd"].errors,
        "systemd": lambda raw, ctx: systemd.parse_systemd(raw, os.path.expanduser("~"))[1],
        "defaults": sel["defaults"].errors,
        "dock": first(dock.parse_dock),
        "mgmt": _mgmt,
    }


def section_errors(config: dict, config_dir: str, platform: str) -> Dict[str, List[str]]:
    """{section: errors} for each declared section deploy would hold on `platform`."""
    ctx = selection._Ctx(config, config_dir)
    out: Dict[str, List[str]] = {}
    for section, check in _checks(platform).items():
        if section in config:
            errors = check(config[section], ctx)
            if errors:
                out[section] = list(errors)
    return out
