import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import Dict, List, Optional, Tuple

from tools.log import Color, debug, log
from tools.system_paths import system_bin, system_dir, system_dir_optional
from tools.util import for_each_ordered, in_no_tty, install_jobs, run_command

_KEYS = {"shell", "uninstall"}
STOP_GRACE = 5.0


class _Detached:
    """Runs installers in their own sessions, where Ctrl-C does not reach them,
    and stops them all on ``stop``: SIGTERM to each process group, then SIGKILL
    after ``STOP_GRACE`` seconds."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = set()
        self._stopping = False

    def run(self, argv, data: bytes, env) -> subprocess.CompletedProcess:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        with self._lock:
            self._procs.add(proc)
            stopping = self._stopping
        if stopping:
            _killpg(proc, signal.SIGKILL)
        try:
            out, err = proc.communicate(data)
        finally:
            with self._lock:
                self._procs.discard(proc)
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            procs = list(self._procs)
        for proc in procs:
            _killpg(proc, signal.SIGTERM)
        deadline = time.monotonic() + STOP_GRACE
        for proc in procs:
            try:
                proc.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        # Also after the leader exited: a child that ignores SIGTERM keeps the pipes open.
        for proc in procs:
            _killpg(proc, signal.SIGKILL)


def _killpg(proc, sig) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # already gone (macOS gives EPERM for an exited, unreaped leader)


Script = Tuple[str, Optional[str]]


def parse(raw) -> Tuple[Dict[str, Script], List[str]]:
    """Map each url to (shell, uninstall command or None), plus config errors."""
    if raw is None:
        return {}, []
    if not isinstance(raw, Mapping):
        return {}, [f"curlShell must be a mapping of url -> shell, got {type(raw).__name__}"]
    scripts: Dict[str, Script] = {}
    errors: List[str] = []
    for url, spec in raw.items():
        where = f"curlShell.{url}"
        if not isinstance(url, str) or not url.lower().startswith("https://"):
            errors.append(f"{where}: url must be https://")
            continue
        if isinstance(spec, str):
            spec = {"shell": spec}
        if not isinstance(spec, Mapping):
            errors.append(f"{where}: must be a shell or a mapping with shell")
            continue
        unknown = set(spec) - _KEYS
        if unknown:
            errors.append(f"{where}: unknown keys {', '.join(sorted(map(str, unknown)))}")
            continue
        shell = spec.get("shell")
        if not isinstance(shell, str) or not shell.strip():
            errors.append(f"{where}: shell must be a non-empty string")
            continue
        uninstall = spec.get("uninstall")
        if uninstall is not None and (not isinstance(uninstall, str) or not uninstall.strip()):
            errors.append(f"{where}: uninstall must be a non-empty shell command")
            continue
        scripts[url] = (shell, uninstall)
    return scripts, errors


def _env() -> Dict[str, str]:
    env = os.environ.copy()
    path_parts = [system_dir("bash"), system_dir("curl")]
    perl_dir = system_dir_optional("perl")
    if perl_dir:
        path_parts.append(perl_dir)
    path_parts.append(env.get("PATH", ""))
    env["PATH"] = ":".join(path_parts)
    return env


def _shell_path(shell: str, env: Dict[str, str]) -> Optional[str]:
    if shell == "bash":
        return f"{system_dir('bash')}/bash"
    return shutil.which(shell, path=env.get("PATH"))


def install_curl_shell_scripts(raw: Dict, state: Dict):
    """Install scripts via curl piped to shell interpreter."""
    section = state.get("curlShell", {})
    installed = set(section.get("installed", []))
    recorded = dict(section.get("uninstall", {}))
    if raw is None and not installed:
        return True

    scripts, errors = parse(raw)
    if errors:
        for err in errors:
            log(err, Color.RED)
        return False

    desired = set(scripts)
    to_install = sorted(desired - installed)
    stale = sorted(installed - desired)
    success = True
    env = _env() if to_install or any(url in recorded for url in stale) else None
    shells = {url: _shell_path(scripts[url][0], env) for url in to_install}
    unknown = [url for url, path in shells.items() if not path]
    if unknown:
        for url in unknown:
            log(f"curlShell.{url}: shell {scripts[url][0]!r} not found", Color.RED)
        return False

    # A dropped url with no recorded uninstall can only be released from
    # state — otherwise re-adding it later would never re-run.
    for url in stale:
        command = recorded.get(url)
        if command:
            log(f"Uninstalling {url}: {command}", Color.RED)
            rc, _, stderr = run_command(["/bin/sh", "-c", command], env=env)
            if rc != 0:
                log(f"Failed to uninstall {url} (exit {rc}): {stderr}", Color.RED)
                success = False
                continue
        installed.discard(url)
        recorded.pop(url, None)

    # The config entry is gone by removal time, so the command must already
    # be in state; keep it current for entries installed earlier.
    for url in desired & installed:
        uninstall = scripts[url][1]
        if uninstall:
            recorded[url] = uninstall
        else:
            recorded.pop(url, None)

    if to_install:
        curl_bin = system_bin("curl")
    elif not stale:
        debug("All curl shell scripts already installed", Color.BLUE)

    def run(url: str) -> bool:
        shell = scripts[url][0]
        log(f"Running: curl -fsSL {url} | {shell}", Color.GREEN)

        # Run concurrently, an installer must fail instead of prompting: no
        # stdin and no controlling terminal, so sudo cannot ask either.
        quiet = in_no_tty()
        # Fetched whole before the shell sees a byte: a cut-off download must not half-run.
        try:
            fetch = subprocess.run(
                [curl_bin, "--proto", "=https", "--proto-redir", "=https", "-fsSL", url],
                capture_output=True,
                env=env,
                stdin=subprocess.DEVNULL if quiet else None,
            )
        except OSError as err:
            log(f"Failed to fetch {url}: {err}", Color.RED)
            return False
        if fetch.returncode != 0 or not fetch.stdout.strip():
            reason = f"curl exit {fetch.returncode}" if fetch.returncode else "empty body"
            log(
                f"Failed to fetch {url} ({reason}): {fetch.stderr.decode(errors='replace')}",
                Color.RED,
            )
            return False

        try:
            if quiet:
                shell_proc = detached.run([shells[url]], fetch.stdout, env)
            else:
                shell_proc = subprocess.run(
                    [shells[url]], input=fetch.stdout, capture_output=True, env=env
                )
        except OSError as err:
            log(f"Failed to run script from {url}: {err}", Color.RED)
            return False

        if shell_proc.returncode != 0:
            output = (shell_proc.stdout + shell_proc.stderr).decode(errors="replace")
            log(f"Failed to run script from {url}: {output}", Color.RED)
            return False

        log(f"Successfully installed from {url}", Color.GREEN)
        return True

    def save():
        out = state.setdefault("curlShell", {})
        out["installed"] = sorted(installed)
        if recorded:
            out["uninstall"] = dict(sorted(recorded.items()))
        else:
            out.pop("uninstall", None)

    failed = []

    def record(url: str, ok: bool):
        if not ok:
            failed.append(url)
            return
        installed.add(url)
        uninstall = scripts[url][1]
        if uninstall:
            recorded[url] = uninstall
        save()

    detached = _Detached()
    for_each_ordered(
        run, to_install, install_jobs(), record, prompts=False, on_interrupt=detached.stop
    )
    success = success and not failed

    if installed != set(section.get("installed", [])) or recorded != section.get("uninstall", {}):
        save()

    return success


def diff_curl_shell(raw, state: Dict) -> List[str]:
    scripts, errors = parse(raw)
    if errors:
        return [f"  ! {err}" for err in errors]
    section = state.get("curlShell", {})
    installed = set(section.get("installed", []))
    recorded = section.get("uninstall", {})
    changes = [f"  + install {url}" for url in sorted(set(scripts) - installed)]
    for url in sorted(installed - set(scripts)):
        if recorded.get(url):
            changes.append(f"  - uninstall {url} (runs: {recorded[url]})")
        else:
            # Deploy releases it from state; the preview must show that or the
            # interactive path never reconciles it.
            changes.append(f"  ~ forget {url} (no uninstall; releases tracking)")
    return changes
