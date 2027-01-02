"""Pinned packages whose installed version is not the pinned one, changed outside
tools. Diff notes them; deploy leaves them as they are."""

import glob
import json
import os
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional

from tools.user import cargo, go, uv
from tools.util import NOTE_ROW, get_pkg_commit, get_pkg_source, get_pkg_version, run_command

PINNED_ROW = f"{NOTE_ROW}pinned "

_COMMIT = re.compile(r"[0-9a-f]{7,40}")
# Anything else is a range or a tag, which names no single version.
_SEMVER = re.compile(r"\d+\.\d+\.\d+([-+][0-9A-Za-z.+-]+)?")
_GO_VERSION = re.compile(rf"v{_SEMVER.pattern}")
_PEP440 = re.compile(r"\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?(\+[\w.]+)?")
_UV_EXACT = re.compile(r"[\w.-]+(?:\[[^\]]*\])?\s*==\s*([^\s;,]+)")
_GO_PSEUDO_VERSION = re.compile(r"v.+[.-]\d{14}-([0-9a-f]{12})(\+\w+)?")


def _exact_version(pkg_info: Dict, pattern=_SEMVER) -> str:
    version = str(get_pkg_version(pkg_info) or "")
    return version if pattern.fullmatch(version) else ""


def _commit(value) -> str:
    value = str(value or "").lower()
    return value if _COMMIT.fullmatch(value) else ""


def _package_json_version(package_dir: Path) -> str:
    try:
        data = json.loads((package_dir / "package.json").read_text())
    except (OSError, ValueError):
        return ""
    return str(data.get("version") or "") if isinstance(data, dict) else ""


# Each reader returns (pin, installed), or None when the entry has no pin it can
# compare or no configured install dir; installed is "" when it cannot be read.


def _node(modules: Optional[Path], name: str, pkg_info: Dict) -> Optional[tuple[str, str]]:
    # The installer ignores a version next to a source.
    pin = "" if get_pkg_source(pkg_info) else _exact_version(pkg_info)
    return (pin, _package_json_version(modules / name)) if pin and modules else None


def _npm(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    bin_dir = paths.get("npmBin")
    root = Path(bin_dir).expanduser().parent / "lib/node_modules" if bin_dir else None
    return _node(root, pkg, pkg_info)


def _bun(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    bin_dir = paths.get("bunBin")
    root = Path(bin_dir).expanduser().parent / "install/global/node_modules" if bin_dir else None
    return _node(root, pkg, pkg_info)


def _pi(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    if not pkg.startswith("npm:"):
        return None
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent"
    root = Path(agent_dir).expanduser() / "npm/node_modules"
    return _node(root, pkg.removeprefix("npm:"), pkg_info)


def _uv_version(pkg: str, tool_dir: str) -> str:
    name = re.sub(r"[-_.]+", "-", pkg).lower()
    site = os.path.join(
        glob.escape(os.path.expanduser(tool_dir)), name, "lib/python*/site-packages"
    )
    for path in glob.glob(os.path.join(site, "*.dist-info")):
        dist, _, version = os.path.basename(path).removesuffix(".dist-info").rpartition("-")
        if re.sub(r"[-_.]+", "-", dist).lower() == name:
            return version
    return ""


def _strip_release_zeros(version: str) -> str:
    """PEP 440 reads 1.0.0 and 1.0 as the same release."""
    return re.sub(r"^(\d+(?:\.\d+)*?)(?:\.0+)+(?!\.?\d)", r"\1", version)


def _uv(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    source, tool_dir = get_pkg_source(pkg_info), paths.get("uvToolDir")
    if not tool_dir:
        return None
    git = uv._split_git_source(source)
    if git:
        url, ref, subdirectory = git
        # A shorter ref may be a tag or a branch.
        pin = _commit(get_pkg_commit(pkg_info)) or (_commit(ref) if len(ref) == 40 else "")
        if not pin:
            return None
        installed = uv._installed_commit(pkg, tool_dir, url, subdirectory)
        return pin, installed or _uv_version(pkg, tool_dir)
    if source:
        match = _UV_EXACT.fullmatch(source)
        pin = match[1] if match and _PEP440.fullmatch(match[1]) else ""
    else:
        pin = _exact_version(pkg_info, _PEP440)
    # Wheels record 2026.01.02 as 2026.1.2.
    pin = re.sub(r"(^|\.)0+(?=\d)", r"\1", pin)
    if not pin:
        return None
    installed = _uv_version(pkg, tool_dir)
    same = _strip_release_zeros(pin) == _strip_release_zeros(installed)
    return pin, pin if same else installed


def _go(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    declared = get_pkg_commit(pkg_info)
    pin = _commit(declared) if declared else _exact_version(pkg_info, _GO_VERSION)
    if not pin:
        return None
    entry = state.get("go", {}).get("packages", {}).get(pkg)
    path = entry.get("path") if isinstance(entry, dict) else None
    if not path:
        go_bin = go._resolve_go_bin(paths)
        path = go_bin and os.path.join(go_bin, go._go_binary(pkg, pkg_info))
    go_cmd = shutil.which("go")
    if not path or not go_cmd:
        return pin, ""
    code, out, _ = run_command([go_cmd, "version", "-m", path])
    mod = re.search(r"^\tmod\t\S+\t(\S+)", out, re.MULTILINE) if code == 0 else None
    if not mod:
        return pin, ""
    if declared:
        pseudo = _GO_PSEUDO_VERSION.fullmatch(mod[1])
        # A release build records its tag only, so its commit is not known.
        return pin, pseudo[1] if pseudo else ""
    # go adds the suffix to v2+ of a module whose path has no /vN.
    return pin, pin if mod[1] == f"{pin}+incompatible" else mod[1]


def _cargo(pkg: str, pkg_info: Dict, paths: Dict, state: Dict):
    source, declared = get_pkg_source(pkg_info), get_pkg_commit(pkg_info)
    pin = _commit(declared) if declared else _exact_version(pkg_info)
    if not pin:
        return None
    try:
        root = Path(cargo._resolve_cargo_bin(paths)).parent
        installs = json.loads((root / ".crates2.json").read_text())["installs"]
        records = [key.split(" ", 2) for key in installs]
    except (OSError, ValueError, KeyError, TypeError):
        return pin, ""
    found = []
    for name, version, origin in (r for r in records if len(r) == 3):
        if declared and not source:
            ours = re.match(rf"\(git\+{re.escape(pkg)}[?#]", origin)
        else:
            ours = name == (pkg if declared else source or pkg)
        if ours:
            commit = origin.rstrip(")").rpartition("#")[2] if "#" in origin else ""
            found.append(commit if declared and commit else version)
    # A key that is a repo names no crate, and the repo can hold several.
    return pin, found[0] if len(found) == 1 else ""


_READERS = {"npm": _npm, "bun": _bun, "pi": _pi, "uv": _uv, "go": _go, "cargo": _cargo}


def _matches(pin: str, installed: str) -> bool:
    if pin == installed:
        return True
    # go records 12 digits of the commit. Two all-digit values are versions.
    commits = _COMMIT.fullmatch(pin) and _COMMIT.fullmatch(installed)
    if not commits or (pin.isdecimal() and installed.isdecimal()):
        return False
    return installed.startswith(pin) or pin.startswith(installed)


def _short(value: str) -> str:
    return value[:7] if len(value) == 40 and _COMMIT.fullmatch(value) else value


def notes(section: str, packages: Dict, paths: Dict, state: Dict, actions) -> List[str]:
    """Rows for pinned packages deploy leaves alone although another version is
    installed, or whose installed version cannot be read."""
    acted = {pkg for pkg, _ in actions}
    rows = []
    for pkg, pkg_info in packages.items():
        found = None if pkg in acted else _READERS[section](pkg, pkg_info, paths, state)
        if not found:
            continue
        pin, installed = found
        if not installed:
            rows.append(f"{NOTE_ROW}unknown {pkg} (pin {_short(pin)}, installed version not found)")
        elif not _matches(pin, installed):
            rows.append(f"{PINNED_ROW}{pkg} (pin {_short(pin)}, installed {_short(installed)})")
    return rows
