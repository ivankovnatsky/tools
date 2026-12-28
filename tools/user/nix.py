"""Nix itself: installed when missing, and its settings.

Config shape::

    nix:
      installer:                # only used while Nix is missing
        version: v3.25.0        # the GitHub release tag
        sha256: 275c0a23...     # of this machine's nix-installer-<arch>-<os>
      settings:
        max-jobs: 4
        trusted-users: [root, "@admin"]

Root only (`sudo tools deploy`); as the user, `deploy` and `diff` print a note.

- The installer is Determinate's on macOS and the NixOS project's on Linux. On Arch,
  `nix` in `pacman.packages` does the same without one.
- A Nix that is already there is used as it is, whoever installed it. One that is
  half installed, or whose /nix volume is not mounted, is an error: the installer
  exits 0 without repairing anything when it finds its own receipt.
- Settings go to /etc/nix/nix.custom.conf, never to nix.conf, which Determinate Nix
  replaces. nix.conf must include it; Arch's does not until you add the line.
- The daemon restarts only when that file changed, which stops running builds on macOS.
- Dropping the section removes the settings file. Nix is never uninstalled.
"""

import hashlib
import os
import platform
import pwd
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Dict, List, Optional, Tuple

from tools import fsutil, privilege
from tools.log import Color, debug, log
from tools.system_paths import system_kind, system_path
from tools.user.files import restorable_backup
from tools.user.pacman import PACMAN
from tools.util import run_command, run_streaming

KEYS = ("installer", "settings")
INSTALLER_KEYS = ("version", "sha256")
ROOT_HINT = "run sudo tools deploy --scope nix"
# -q: no curlrc.
CURL_ARGS = ("-q", "-fL", "--connect-timeout", "30", "--proto", "=https", "--proto-redir", "=https")

NIX_CONF = "/etc/nix/nix.conf"
CUSTOM_CONF = "/etc/nix/nix.custom.conf"
INCLUDE_LINE = "!include nix.custom.conf"
# uid and gid of the settings file.
OWNER = (0, 0)
HEADER = "# Written by tools, changes here are replaced.\n"
UNINSTALLER = "/nix/nix-installer"

REPOS = {"darwin": "DeterminateSystems/nix-installer", "linux": "NixOS/nix-installer"}
INSTALL_ARGS = {
    "darwin": ["install", "--no-confirm"],
    "linux": ["install", "--no-confirm", "--enable-flakes"],
}
UNIT_DIRS = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
NIX_BINARIES = ("/nix/var/nix/profiles/default/bin/nix", "/usr/bin/nix")
DETERMINATE_NIXD = "/usr/local/bin/determinate-nixd"
DAEMON_LABELS = ("systems.determinate.nix-daemon", "org.nixos.nix-daemon")
# Left by an installer, so without a `nix` binary the install is broken or unmounted.
TRACES = (
    "/nix/receipt.json",
    UNINSTALLER,
    "/nix/store",
    DETERMINATE_NIXD,
    "/Library/LaunchDaemons/systems.determinate.nix-store.plist",
    "/Library/LaunchDaemons/org.nixos.darwin-store.plist",
    *(f"/Library/LaunchDaemons/{label}.plist" for label in DAEMON_LABELS),
    "/etc/systemd/system/nix-daemon.service",
    "/etc/systemd/system/nix-daemon.socket",
)
# Determinate Nix sets these itself; its nix-darwin module refuses the same ones.
DETERMINATE_SETTINGS = frozenset(
    {
        "bash-prompt-prefix",
        "external-builders",
        "extra-nix-path",
        "netrc-file",
        "ssl-cert-file",
        "upgrade-nix-store-path-url",
    }
)

_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SETTING = re.compile(r"[a-z][a-z0-9-]*")
# Not plain `include`: nix fails when that file is missing.
_INCLUDE = re.compile(r"\s*!include\s+(\S+)\s*(?:#.*)?")
_UNKNOWN = re.compile(r"unknown setting '[^']*'")


def _scalar(value) -> Optional[str]:
    """``value`` as nix.conf spells it, None when it cannot be written there."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    # nix.conf has no quoting: `#` starts a comment and a line is a setting.
    if isinstance(value, str) and value.isprintable() and "#" not in value:
        return value.strip()
    return None


def _settings(raw) -> Tuple[Dict[str, str], List[str]]:
    if not isinstance(raw, dict):
        return {}, [f"nix.settings must be a mapping, got {type(raw).__name__}"]
    out, errors = {}, []
    for key, value in raw.items():
        where = f"nix.settings.{key}"
        if not isinstance(key, str) or not _SETTING.fullmatch(key) or key == "include":
            errors.append(f"{where}: not a setting name")
            continue
        if key in ("access-tokens", "extra-access-tokens"):
            errors.append(f"{where}: every user can read {CUSTOM_CONF}; keep tokens out of it")
            continue
        if isinstance(value, list):
            items = [_scalar(v) for v in value]
            if any(not v or " " in v for v in items):
                errors.append(f"{where}: list items must be words without spaces or '#'")
                continue
            out[key] = " ".join(items)
            continue
        text = _scalar(value)
        if text is None:
            errors.append(f"{where}: must be a string without '#', a number, a boolean or a list")
            continue
        out[key] = text
    return out, errors


def parse(raw) -> Tuple[Optional[Dict[str, str]], Dict[str, str], List[str]]:
    """Validate `nix`. Returns (installer or None, settings, errors)."""
    if raw is None:
        return None, {}, []
    if not isinstance(raw, dict):
        return None, {}, [f"nix must be a mapping, got {type(raw).__name__}"]
    unknown = sorted(set(raw) - set(KEYS), key=str)
    if unknown:
        return None, {}, [f"nix: unknown keys {unknown} (expected {list(KEYS)})"]
    settings, errors = _settings(raw.get("settings", {}))
    installer = raw.get("installer")
    if "installer" in raw:
        if not isinstance(installer, dict) or set(installer) != set(INSTALLER_KEYS):
            errors.append("nix.installer must be a mapping with version and sha256")
        else:
            version, sha256 = installer["version"], installer["sha256"]
            if not isinstance(version, str) or not _VERSION.fullmatch(version):
                errors.append("nix.installer.version must be a release tag such as v3.25.0")
            if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
                errors.append("nix.installer.sha256 must be 64 lowercase hex digits")
    return (None, {}, errors) if errors else (installer, settings, [])


def _render(settings: Dict[str, str]) -> bytes:
    # `extra-x` adds to `x`, so it only works after it.
    keys = sorted(settings, key=lambda k: (k.startswith("extra-"), k))
    return (HEADER + "".join(f"{k} = {settings[k]}\n" for k in keys)).encode()


def _lines(content: Optional[bytes]) -> List[str]:
    """The lines of a nix.conf that do something."""
    text = (content or b"").decode(errors="replace")
    stripped = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return [line for line in stripped if line]


def _pairs(content: Optional[bytes]) -> Dict[str, str]:
    split = (line.partition("=") for line in _lines(content))
    return {key.strip(): value.strip() for key, _, value in split}


def _record(state: Optional[Dict]) -> Dict:
    record = (state or {}).get("nix")
    return record if isinstance(record, dict) else {}


def owns_settings(raw, state: Optional[Dict] = None) -> bool:
    record = _record(state)
    return bool(parse(raw)[1] or record.get("hashes") or record.get("aside"))


def has_work(raw, state: Optional[Dict] = None) -> bool:
    return raw is not None or bool(_record(state))


def _exists(path: str) -> bool:
    return os.path.lexists(path)


def from_pacman(config: Dict) -> bool:
    """The pacman section installs Nix, before this section runs."""
    if system_kind() != "linux" or not _exists(PACMAN):
        return False
    section = config.get("pacman")
    packages = section.get("packages") if isinstance(section, dict) else None
    return isinstance(packages, list) and "nix" in packages


def _nix_binary() -> Optional[str]:
    return next((p for p in NIX_BINARIES if os.access(p, os.X_OK)), None)


def _digest(content: Optional[bytes]) -> str:
    return hashlib.sha256(content or b"").hexdigest()


class _Plan:
    def __init__(self):
        self.errors: List[str] = []
        self.installer: Optional[Dict[str, str]] = None
        self.write: Optional[bytes] = None
        self.current: Optional[bytes] = None
        self.ours = False
        self.aside = False
        self.remove = False
        self.left: Optional[str] = None
        self.restore = False
        self.restart = False
        self.dropped = False

    def rows(self) -> List[str]:
        rows = [f"  ! {e}" for e in self.errors]
        if self.installer:
            repo = REPOS[system_kind()]
            rows.append(f"  + install Nix with {repo} {self.installer['version']}")
        if self.aside:
            rows.append(f"  ~ move {CUSTOM_CONF} to {fsutil.backup_path(CUSTOM_CONF)}")
        if self.write is not None:
            rows.append(f"  ~ write {CUSTOM_CONF}")
            # What is there may be somebody's token: only names of what tools did not write.
            old = {} if self.aside else _pairs(self.current)
            new = _pairs(self.write)
            rows += [f"    + {k} = {v}" for k, v in new.items() if k not in old]
            rows += [f"    ~ {k} = {v}" for k, v in new.items() if k in old and old[k] != v]
            rows += [f"    - {k}" for k in old if k not in new]
        if self.remove:
            rows.append(f"  - remove {CUSTOM_CONF}")
        if self.restore:
            rows.append(f"  ~ move {fsutil.backup_path(CUSTOM_CONF)} back to {CUSTOM_CONF}")
        if self.left:
            rows.append(f"  ~ leave {CUSTOM_CONF} ({self.left})")
        if self.restart:
            rows.append("  ~ restart the Nix daemon")
        if self.dropped:
            rows.append(f"  ~ stop managing Nix; it stays installed ({_uninstall_hint()})")
        return rows


def _uninstall_hint() -> str:
    if _exists(UNINSTALLER):
        return f"to remove it and all of /nix: sudo {UNINSTALLER} uninstall"
    return "to remove it, use what installed it"


def _after_include(content: Optional[bytes]) -> Optional[bytes]:
    """What follows the include of the settings file in nix.conf, None without one."""
    lines = (content or b"").decode(errors="replace").splitlines()
    base = os.path.dirname(NIX_CONF)
    for i, line in enumerate(lines):
        m = _INCLUDE.fullmatch(line)
        if m and os.path.join(base, m.group(1)) == CUSTOM_CONF:
            return "\n".join(lines[i + 1 :]).encode()
    return None


def _daemon_label() -> Optional[str]:
    return next((x for x in DAEMON_LABELS if _exists(f"/Library/LaunchDaemons/{x}.plist")), None)


def _has_daemon() -> bool:
    """The installers set the daemon up last, so without it they did not finish."""
    if system_kind() == "darwin":
        return _daemon_label() is not None
    return any(_exists(f"{d}/nix-daemon.service") for d in UNIT_DIRS)


def _plan(raw, state: Optional[Dict], pacman: bool = False, conflicts=None) -> _Plan:
    """What deploy changes; reads files only. ``pacman``: a missing Nix is about to be
    installed by the pacman section. ``conflicts``: paths other sections claim
    (`secrets_flow.Ownership`)."""
    p = _Plan()
    installer, settings, p.errors = parse(raw)
    if p.errors:
        return p
    record = _record(state)
    p.dropped = raw is None
    refused = conflicts.reason(CUSTOM_CONF) if conflicts is not None else None
    if refused and settings:
        p.errors.append(f"nix: {CUSTOM_CONF} is {refused}")
        return p
    if system_kind() == "nixos":
        p.errors.append("nix: NixOS manages Nix itself; use nix.settings in its configuration")
        return p
    installed = bool(_nix_binary())
    if not p.dropped and not installed and not pacman:
        traces = [path for path in TRACES if _exists(path)]
        if traces:
            p.errors.append(
                f"nix: found {', '.join(traces)} but no working nix. Either /nix is not mounted or"
                " an install stopped halfway; fix that by hand"
                f" ({_uninstall_hint()}), then deploy again"
            )
            return p
        if not installer:
            p.errors.append(
                "nix: Nix is not installed; set nix.installer, or on Arch add nix to"
                " pacman.packages"
            )
            return p
        p.installer = installer
    if installed and not p.dropped and not _has_daemon():
        p.errors.append(
            "nix: found nix but no nix-daemon service, as when an install stops halfway; fix"
            f" that by hand ({_uninstall_hint()}), then deploy again"
        )
        return p
    if settings:
        determinate = _exists(DETERMINATE_NIXD) or (p.installer and system_kind() == "darwin")
        reserved = sorted(set(settings) & DETERMINATE_SETTINGS) if determinate else []
        if reserved:
            p.errors.append(f"nix: Determinate Nix sets {', '.join(reserved)} itself")
    if settings and installed:
        conf = fsutil.read_current(NIX_CONF)
        # Follows a link: whoever owns nix.conf may keep it elsewhere.
        content = conf.content
        if conf.symlink and os.path.isfile(NIX_CONF):
            try:
                with open(NIX_CONF, "rb") as f:
                    content = f.read()
            except OSError:
                content = None
        after = _after_include(content)
        if after is None:
            p.errors.append(f"nix: add the line `{INCLUDE_LINE}` to the end of {NIX_CONF}")
        # A repeated `extra-x` adds up; a plain `x` replaces every `x` and `extra-x` before it.
        later = _pairs(after)
        overridden = sorted(k for k in settings if k.removeprefix("extra-") in later)
        if overridden:
            p.errors.append(
                f"nix: {NIX_CONF} sets {', '.join(overridden)} after `{INCLUDE_LINE}`, which wins;"
                " remove it there or in nix.settings"
            )
    if p.errors:
        return p
    _plan_settings(p, settings, record, refused, conflicts)
    if installed or not p.dropped:
        p.restart = bool(p.write is not None or p.remove or p.restore or record.get("restart"))
    return p


def _plan_settings(
    p: _Plan, settings: Dict[str, str], record: Dict, refused: Optional[str], conflicts
) -> None:
    hashes = record.get("hashes") or []
    if not settings and not hashes and not record.get("aside"):
        return
    if refused:
        # Moved to another section: forgetting it lets that one take over.
        p.left = refused
        return
    current = fsutil.read_current(CUSTOM_CONF)
    if current.error:
        p.errors.append(f"nix: {CUSTOM_CONF} {current.error}")
        return
    p.current = current.content
    p.ours = ours = current.exists and _digest(current.content) in hashes
    if not settings:
        p.remove = ours
        p.left = "changed since tools wrote it" if current.exists and not ours else None
        p.restore = bool(
            record.get("aside") and not p.left and restorable_backup(CUSTOM_CONF, (), conflicts)
        )
        return
    desired = _render(settings)
    if current.exists and current.content == desired and fsutil.attrs_match(current, 0o644, *OWNER):
        return
    p.write = desired
    p.aside = not ours and current.content != desired and bool(_lines(current.content))
    blocked = fsutil.aside_refused(CUSTOM_CONF) if p.aside else None
    if p.aside and not blocked and conflicts is not None:
        claims = conflicts.claimed_by(fsutil.backup_path(CUSTOM_CONF))
        blocked = f"{fsutil.backup_path(CUSTOM_CONF)} is in the way" if claims else None
    if blocked:
        p.errors.append(f"nix: {blocked}")


def _note_as_user(p: _Plan) -> None:
    rows = p.rows()
    if rows and not privilege.UNDER_SUDO:
        log("\n".join([f"nix: {ROOT_HINT}", *rows]), Color.YELLOW)


def diff_nix(
    raw,
    state: Optional[Dict] = None,
    root: Optional[bool] = None,
    pacman: bool = False,
    conflicts=None,
) -> List[str]:
    if not has_work(raw, state) or (root is False and privilege.UNDER_SUDO):
        return []
    errors = parse(raw)[-1]
    if errors:
        return [f"  ! {e}" for e in errors]
    p = _plan(raw, state, pacman, conflicts)
    if not (os.geteuid() == 0 if root is None else root):
        _note_as_user(p)
        return []
    return p.rows()


def _root_env() -> Dict[str, str]:
    """Nothing from the caller: NIX_INSTALLER_* variables change what gets installed, and
    under sudo HOME is the user's."""
    pw = pwd.getpwuid(0)
    return {
        "PATH": os.pathsep.join(privilege.BASE_PATH_DIRS),
        "HOME": pw.pw_dir,
        "USER": pw.pw_name,
        "LOGNAME": pw.pw_name,
        "NIX_INSTALLER_DIAGNOSTIC_ENDPOINT": "",
    }


def _asset(kind: str) -> str:
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    return f"nix-installer-{arch}-{kind}"


def _install(installer: Dict[str, str], run: Callable) -> bool:
    kind = system_kind()
    version = installer["version"]
    url = f"https://github.com/{REPOS[kind]}/releases/download/{version}/{_asset(kind)}"
    env = _root_env()
    work = tempfile.mkdtemp(prefix="tools-nix-")
    try:
        path = os.path.join(work, "nix-installer")
        log(f"nix: downloading {url}", Color.BLUE)
        # Not urllib: its macOS proxy lookup breaks this process for the forks that drop
        # to the user later (`privilege.run_as_user`).
        rc, err = run([system_path("curl"), *CURL_ARGS, "--output", path, url], env=env)
        if rc != 0:
            log(f"nix: download failed (curl exit {rc}): {err.strip()[-500:]}", Color.RED)
            return False
        with open(path, "rb") as f:
            got = hashlib.file_digest(f, "sha256").hexdigest()
        if got != installer["sha256"]:
            log(
                f"nix: sha256 mismatch for {url}: expected {installer['sha256']}, got"
                f" {got}; not running it",
                Color.RED,
            )
            return False
        os.chmod(path, 0o700)
        log(f"nix: running the installer {version}", Color.GREEN)
        rc, err = run([path, *INSTALL_ARGS[kind]], env=env)
    finally:
        shutil.rmtree(work)
    if rc != 0 or not _nix_binary() or not _has_daemon():
        why = f"exit {rc}" if rc else "no nix or no daemon afterwards"
        log(f"nix: the installer failed ({why}): {err.strip()[-2000:]}", Color.RED)
        return False
    log("nix: installed; open a new shell to use it", Color.GREEN)
    return True


def _run_as_invoker(cmd: List[str], env: Dict[str, str]) -> Tuple[int, str]:
    inv = privilege.invoker()
    ids = {"user": inv.uid, "group": inv.gid, "extra_groups": []} if inv.root else {}
    try:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env=env,
            cwd="/",
            **ids,
        )
    except OSError as e:
        return 127, str(e)
    return r.returncode, r.stdout


def _check(content: bytes, run: Callable) -> Optional[str]:
    """Why the installed nix rejects ``content`` as its configuration."""
    work = tempfile.mkdtemp(prefix="tools-nix-")
    try:
        os.chmod(work, 0o755)
        fsutil.atomic_write(os.path.join(work, "nix.conf"), content, 0o644)
        env = {
            "PATH": os.pathsep.join(privilege.BASE_PATH_DIRS),
            "HOME": "/var/empty",
            "NIX_CONF_DIR": work,
            "NIX_USER_CONF_FILES": "",
        }
        args = ["--extra-experimental-features", "nix-command", "config", "show"]
        rc, out = run([_nix_binary(), *args], env)
    finally:
        shutil.rmtree(work)
    unknown = _UNKNOWN.findall(out)
    if unknown:
        return ", ".join(dict.fromkeys(unknown))
    if rc != 0:
        errors = [line for line in out.splitlines() if line.startswith("error:")]
        return "\n".join(errors) or f"nix config show: exit {rc}"
    return None


def _restart(run: Callable) -> bool:
    if system_kind() == "darwin":
        label = _daemon_label()
        if not label:
            log("nix: no Nix daemon found to restart", Color.RED)
            return False
        cmd = ["/bin/launchctl", "kickstart", "-k", f"system/{label}"]
    else:
        # A stopped daemon reads the new settings when its socket starts it.
        cmd = [system_path("systemctl"), "try-restart", "nix-daemon.service"]
    log("nix: restarting the daemon", Color.BLUE)
    rc, out, err = run(cmd)
    if rc != 0:
        why = (err or out).strip() or f"exit {rc}"
        log(f"nix: {' '.join(cmd)} failed: {why}; the next deploy tries again", Color.RED)
    return rc == 0


def install_nix(
    raw,
    state: Optional[Dict],
    root: Optional[bool] = None,
    persist: Callable[[], None] = lambda: None,
    pacman: bool = False,
    conflicts=None,
    run_installer: Callable = run_streaming,
    run_check: Callable = _run_as_invoker,
    run: Callable = run_command,
) -> bool:
    if not has_work(raw, state) or (root is False and privilege.UNDER_SUDO):
        return True
    errors = parse(raw)[-1]
    for e in errors:
        log(e, Color.RED)
    if errors:
        return False
    if not (os.geteuid() == 0 if root is None else root) or state is None:
        _note_as_user(_plan(raw, state, pacman))
        return True

    p = _plan(raw, state, conflicts=conflicts)
    if p.installer and not p.errors:
        if not _install(p.installer, run_installer):
            return False
        p = _plan(raw, state, conflicts=conflicts)
    for e in p.errors:
        log(e, Color.RED)
    if p.errors:
        return False

    record = dict(_record(state))
    if p.write is not None or p.remove or p.restore:
        why = privilege.root_file_error(CUSTOM_CONF)
        if not why and p.write is not None:
            why = _check(p.write, run_check)
        if why:
            log(f"nix: not changing {CUSTOM_CONF}: {why}", Color.RED)
            return False
    hashes = [_digest(p.write)] if p.write is not None else []
    if p.write is not None or p.remove or p.restore:
        # Saved first: a run cut off here still knows its file, old or new, and the restart.
        record["restart"] = True
        record["hashes"] = ([_digest(p.current)] if p.ours else []) + hashes
        record["aside"] = bool(record.get("aside") or p.aside)
        state["nix"] = record
        persist()
    try:
        if p.write is not None:
            moved = fsutil.atomic_write(CUSTOM_CONF, p.write, 0o644, *OWNER, backup=p.aside)
            if moved:
                log(f"nix: kept your settings as {moved}", Color.YELLOW)
            log(f"nix: wrote {CUSTOM_CONF}", Color.GREEN)
        if p.remove:
            os.unlink(CUSTOM_CONF)
            log(f"nix: removed {CUSTOM_CONF}", Color.RED)
        if p.restore and fsutil.restore_aside(CUSTOM_CONF):
            log(f"nix: moved your earlier settings back to {CUSTOM_CONF}", Color.GREEN)
    except OSError as e:
        log(f"nix: {CUSTOM_CONF}: {e}", Color.RED)
        return False
    settings = parse(raw)[1]
    record["hashes"] = [_digest(_render(settings))] if settings else []
    record["aside"] = bool(settings and record.get("aside"))
    state["nix"] = record
    if p.left:
        log(f"nix: left {CUSTOM_CONF} ({p.left})", Color.YELLOW)
    if p.restart:
        persist()
        if not _restart(run):
            return False
    else:
        debug("nix: nothing to change", Color.BLUE)
    record["restart"] = False
    if p.dropped:
        state.pop("nix", None)
        log(f"nix: no longer managed, still installed; {_uninstall_hint()}", Color.YELLOW)
    return True
