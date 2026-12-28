import codecs
import contextlib
import difflib
import os
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Iterable, Iterator, List, Optional, TypeVar

from tools.log import Color, buffered, log, replay

T = TypeVar("T")
R = TypeVar("R")

# Cap diff output to keep terminals readable when large config files
# diverge. Anything past this is suppressed with a "(... N more lines)"
# footer so the user knows the diff was truncated.
_DIFF_MAX_LINES = 200


def sh_quote(value: str) -> str:
    """POSIX single quotes, always, with ``'`` written ``'\\''``; sh reads it back byte for byte."""
    return "'" + value.replace("'", "'\\''") + "'"


_thread = threading.local()


# An empty GIT_ASKPASS also overrides core.askPass.
_NO_PROMPT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}


@contextlib.contextmanager
def no_tty() -> Iterator[None]:
    """Commands this thread runs through ``run_command`` get no stdin and no git
    credential prompts, so they fail instead of asking. ssh can still ask for a
    key passphrase on /dev/tty."""
    previous = getattr(_thread, "no_tty", False)
    _thread.no_tty = True
    try:
        yield
    finally:
        _thread.no_tty = previous


def in_no_tty() -> bool:
    """Whether this thread runs under ``no_tty``."""
    return getattr(_thread, "no_tty", False)


def run_command(cmd: List[str], env: Dict = None, cwd: str = None) -> tuple[int, str, str]:
    """(returncode, stdout, stderr); a command that cannot start (e.g. its runtime is
    not installed yet) is exit 127 with the reason in stderr instead of an exception."""
    env = env or os.environ.copy()
    stdin = None
    if getattr(_thread, "no_tty", False):
        env, stdin = {**env, **_NO_PROMPT_ENV}, subprocess.DEVNULL
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd, stdin=stdin)
    except OSError as exc:
        return 127, "", f"{exc.filename or cmd[0]}: {exc.strerror or exc}"
    return result.returncode, result.stdout, result.stderr


def install_jobs() -> int:
    """Concurrent jobs: ``TOOLS_JOBS`` if a positive int, else the CPU count."""
    value = os.environ.get("TOOLS_JOBS", "")
    if value.isdigit() and int(value) > 0:
        return int(value)
    return os.cpu_count() or 1


def for_each_ordered(
    fn: Callable[[T], R],
    items: Iterable[T],
    jobs: int,
    on_result: Callable[[T, R], None],
    prompts: bool = True,
    on_interrupt: Optional[Callable[[], None]] = None,
) -> None:
    """``fn(item)`` for each item on at most ``jobs`` threads; ``on_result(item,
    result)`` runs on this thread in ``items`` order as each is ready, so callers
    record state there. What ``fn`` logs is held back and printed just before its
    ``on_result``, so output reads as if the items ran one by one. On Ctrl-C or an
    exception, items not started are cancelled, running ones finish, and every
    item that finished without raising still gets its ``on_result`` before the
    exception propagates; on Ctrl-C, ``on_interrupt`` runs first so it can stop
    work that Ctrl-C does not reach. Without ``prompts``, concurrent items run
    their commands under ``no_tty``; run one at a time they stay interactive."""
    items = list(items)
    # Root forks user children later; no threads there (see privilege.run_as_user).
    if jobs <= 1 or len(items) <= 1 or os.geteuid() == 0:
        for item in items:
            on_result(item, fn(item))
        return

    def task(item):
        lines: List[str] = []
        try:
            with buffered(lines), contextlib.nullcontext() if prompts else no_tty():
                return lines, fn(item), None
        except BaseException as exc:
            return lines, None, exc

    pool = ThreadPoolExecutor(max_workers=min(jobs, len(items)))
    futures = []
    i = 0
    try:
        for item in items:
            futures.append(pool.submit(task, item))
        while i < len(futures):
            lines, result, exc = futures[i].result()
            replay(lines)
            i += 1
            if exc is not None:
                raise exc
            on_result(items[i - 1], result)
    except BaseException as exc:
        pool.shutdown(wait=False, cancel_futures=True)
        if on_interrupt is not None and isinstance(exc, KeyboardInterrupt):
            on_interrupt()
        pool.shutdown(wait=True)
        for item, future in zip(items[i:], futures[i:]):
            if future.cancelled():
                continue
            lines, result, exc = future.result()
            replay(lines)
            if exc is None:
                on_result(item, result)
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def map_ordered(
    fn: Callable[[T], R], items: Iterable[T], jobs: int, prompts: bool = True
) -> List[R]:
    """``for_each_ordered`` collecting the results, for callers that record no state."""
    results: List[R] = []
    for_each_ordered(fn, items, jobs, lambda _, result: results.append(result), prompts)
    return results


def run_streaming(cmd: List[str], env: Dict = None, cwd: str = None) -> tuple[int, str]:
    """(returncode, stderr): stdout goes straight to ours and stderr is copied to ours
    as it arrives, so long commands show progress; exit 127 if it cannot start."""
    # Our own buffered lines must land before the child's output.
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, env=env or os.environ.copy(), cwd=cwd)
    except OSError as exc:
        return 127, f"{exc.filename or cmd[0]}: {exc.strerror or exc}"
    # Raw chunks, not lines: git and curl redraw progress with \r.
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    captured = []
    # Popen's exit closes the pipe and waits, so the child is reaped even if a write fails.
    with proc:
        while True:
            chunk = os.read(proc.stderr.fileno(), 65536)
            text = decoder.decode(chunk, final=not chunk)
            sys.stderr.write(text)
            sys.stderr.flush()
            captured.append(text)
            if not chunk:
                break
    return proc.returncode, "".join(captured)


def run_hooks(
    section: str,
    hooks: Dict[str, List[str]],
    kind: str = "onChange",
    retry: str = "retried next deploy",
) -> Dict[str, List[str]]:
    """Run each hook command once, in order, via ``/bin/sh -c``.

    ``hooks`` maps a command to the paths that triggered it.
    Returns the commands that failed, in the same shape.
    """
    failed: Dict[str, List[str]] = {}
    for command, changed in hooks.items():
        more = f" and {len(changed) - 1} more" if len(changed) > 1 else ""
        log(f"{section}: {kind} ({changed[0]}{more}): {command}", Color.BLUE)
        try:
            code = subprocess.run(["/bin/sh", "-c", command]).returncode
        except OSError as e:
            log(f"{section}: {kind} failed ({e}): {command}", Color.RED)
            failed[command] = changed
            continue
        if code != 0:
            log(f"{section}: {kind} failed (exit {code}); {retry}", Color.RED)
            failed[command] = changed
    return failed


def pending_hooks(state: Dict, section: str, declared) -> Dict[str, List[str]]:
    """Commands that failed on an earlier deploy and are still declared."""
    pending = (state.get("onChange") or {}).get(section) or {}
    if not isinstance(pending, dict):
        return {}
    return {
        cmd: [p for p in paths if isinstance(p, str)] or ["(earlier deploy)"]
        for cmd, paths in pending.items()
        if cmd in declared and isinstance(paths, list)
    }


def add_pending_hooks(state: Dict, section: str, hooks: Dict[str, List[str]]) -> None:
    """Record ``hooks`` as owed in state before they run."""
    if not hooks:
        return
    pending = state.setdefault("onChange", {}).setdefault(section, {})
    for cmd, paths in hooks.items():
        known = pending.setdefault(cmd, [])
        known += [p for p in paths if p not in known]


def settle_hooks(
    state: Dict, section: str, hooks: Dict[str, List[str]], declared, held=frozenset()
) -> bool:
    """Run ``hooks`` plus still-pending ones; a failure stays pending in state.

    Pending ``held`` commands (declared only by ``skip: true`` entries) neither
    run nor drop out of state.
    """
    merged = pending_hooks(state, section, declared)
    pending = (state.get("onChange") or {}).get(section)
    kept = {
        cmd: paths
        for cmd, paths in (pending.items() if isinstance(pending, dict) else ())
        if cmd in held and cmd not in declared
    }
    for cmd, paths in hooks.items():
        merged.setdefault(cmd, [])
        merged[cmd] += [p for p in paths if p not in merged[cmd]]
    store = state.setdefault("onChange", {})
    # Recorded before running, so an interrupted deploy still retries.
    store[section] = {**kept, **merged}
    failed = run_hooks(section, merged)
    if failed or kept:
        store[section] = {**kept, **failed}
    else:
        store.pop(section, None)
    if not store:
        state.pop("onChange", None)
    return not failed


def parse_on_change(value, label: str, key: str = "onChange") -> Optional[str]:
    """Validate a hook value (``onChange``, ``onUpdate``): absent, or a non-empty string."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}: {key} must be a non-empty string, got {value!r}")
    return value


# Diff rows starting with this are notes, not changes: they never prompt.
NOTE_ROW = "  = "
SKIPPED_ROW = f"{NOTE_ROW}skip "


def skipped_row(target: str) -> str:
    return f"{SKIPPED_ROW}{target} (skip: true; not written)"


# Keys each package section reads. version/source/commit drive installs and
# version_changed; pi installs from version/source only, so a commit pin there
# would never take effect.
_PKG_KEYS = ("version", "source", "commit")
PACKAGE_ENTRY_KEYS = {
    "npm": _PKG_KEYS + ("binary", "subpackages", "postInstall", "restartUnits"),
    "bun": _PKG_KEYS + ("restartUnits",),
    "uv": _PKG_KEYS + ("binary", "restartUnits"),
    "go": _PKG_KEYS + ("binary", "restartUnits"),
    "cargo": _PKG_KEYS + ("restartUnits",),
    "pi": ("version", "source"),
}
# npm/bun `configFile` stays known so its own "was removed" error shows.
PACKAGE_SECTION_KEYS = {
    section: ("packages", "configFile") if section in ("npm", "bun") else ("packages",)
    for section in PACKAGE_ENTRY_KEYS
}
PACKAGE_SECTION_KEYS["uv"] += ("updates",)
# When a new version of an installed package arrives: `manual` (default) on
# --update only, `follow` on every deploy.
UPDATE_MODES = ("manual", "follow")


def package_section_errors(section: str, section_config) -> List[str]:
    """Config errors for `<section>` itself: a typo of `packages` would read as an
    empty package list and remove every tracked package. An absent section is {};
    a bare `<section>:` is None and an error, or every later `.get` crashes."""
    if not isinstance(section_config, dict):
        return [f"{section} must be a mapping, got {type(section_config).__name__}"]
    allowed = PACKAGE_SECTION_KEYS[section]
    unknown = sorted((k for k in section_config if k not in allowed), key=str)
    if unknown:
        return [f"{section}: unknown keys {unknown} (expected {list(allowed)})"]
    if "updates" in section_config and section_config["updates"] not in UPDATE_MODES:
        return [
            f"{section}.updates must be one of {list(UPDATE_MODES)}, "
            f"got {section_config['updates']!r}"
        ]
    return []


def checked_section(section: str, section_config) -> bool:
    """package_section_errors logged; False means the section must not run."""
    errors = package_section_errors(section, section_config)
    for err in errors:
        log(err, Color.RED)
    return not errors


def package_entries(section: str, packages) -> tuple[Dict[str, Dict], List[str]]:
    """`<section>.packages` with bare keys (None) as {}, plus config errors. A null
    `packages` is an error: read as {}, it would remove every tracked package."""
    if not isinstance(packages, dict):
        return {}, [f"{section}.packages must be a mapping, got {type(packages).__name__}"]
    entries: Dict[str, Dict] = {}
    errors: List[str] = []
    for name, info in packages.items():
        if info is None:
            info = {}
        if not isinstance(info, dict):
            errors.append(f"{section}.packages.{name} must be a mapping, got {type(info).__name__}")
            continue
        allowed = PACKAGE_ENTRY_KEYS.get(section)
        unknown = sorted((k for k in info if k not in allowed), key=str) if allowed else []
        if unknown:
            errors.append(
                f"{section}.packages.{name}: unknown keys {unknown} (expected {list(allowed)})"
            )
            continue
        entries[name] = info
    return entries, errors


def checked_packages(section: str, packages) -> tuple[Dict[str, Dict], bool]:
    """package_entries with its errors logged; False means the section must not run."""
    entries, errors = package_entries(section, packages)
    for err in errors:
        log(err, Color.RED)
    return entries, not errors


def get_pkg_version(pkg_info: Dict) -> str:
    """Extract version from package info dict."""
    return pkg_info.get("version", "latest")


def get_pkg_subpackages(pkg_info: Dict) -> Dict:
    """Extract subpackages dict from package info dict."""
    return pkg_info.get("subpackages", {})


def get_pkg_post_install(pkg_info: Dict) -> str:
    """Extract postInstall command from package info dict."""
    return pkg_info.get("postInstall", "")


def get_pkg_source(pkg_info: Dict) -> str:
    """Extract source URL from package info dict."""
    return pkg_info.get("source", "")


def pkg_install_spec(name: str, version: str, source: str = "") -> str:
    """Build package install specifier."""
    if source:
        return source
    if version and version != "latest":
        return f"{name}@{version}"
    return name


def get_pkg_commit(pkg_info: Dict) -> str:
    """Extract commit pin from package info dict."""
    return pkg_info.get("commit", "")


def pkg_unpinned(pkg_info: Dict) -> bool:
    """No version or commit pin: reinstalling may move it to a newer release."""
    return get_pkg_version(pkg_info) in ("", "latest") and not get_pkg_commit(pkg_info)


def pkg_spec_full(name: str, pkg_info: Dict) -> str:
    """Install spec honoring source and commit (npm/bun style `source#commit`).

    `version_changed` compares source and commit, so the install spec must
    honor them too — otherwise a declared source is silently ignored and the
    package reinstalls from the registry on every run, never converging.
    """
    source = get_pkg_source(pkg_info)
    commit = get_pkg_commit(pkg_info)
    if source and commit:
        return f"{source}#{commit}"
    return pkg_install_spec(name, get_pkg_version(pkg_info), source)


def pkg_state_entry(pkg_info: Dict) -> Dict:
    """Canonical installed-state entry: version/source(/commit) as declared.

    Everything `version_changed` compares must be persisted, or the
    comparison sees a permanent mismatch and reinstalls forever.
    """
    entry = {
        "installed": True,
        "version": get_pkg_version(pkg_info),
        "source": get_pkg_source(pkg_info),
    }
    commit = get_pkg_commit(pkg_info)
    if commit:
        entry["commit"] = commit
    return entry


def binary_missing(pkg_info: Dict, bin_dir: str) -> bool:
    binary = pkg_info.get("binary")
    return bool(binary) and not os.path.exists(os.path.join(os.path.expanduser(bin_dir), binary))


def version_changed(pkg: str, pkg_info, tracked: Dict) -> bool:
    """Check if declared version, source, or commit differs from its tracked entry."""
    pkg_state = tracked.get(pkg, {})
    declared_version = get_pkg_version(pkg_info)
    stored_version = pkg_state.get("version", "latest")
    declared_source = get_pkg_source(pkg_info)
    stored_source = pkg_state.get("source", "")
    declared_commit = get_pkg_commit(pkg_info)
    stored_commit = pkg_state.get("commit", "")
    # Compare unconditionally: removing a commit pin (declared "" vs stored
    # "abc") must reinstall at the plain version, not be treated as unchanged.
    if declared_commit != stored_commit:
        return True
    return declared_version != stored_version or declared_source != stored_source


def _is_binary(data: bytes) -> bool:
    """Heuristic: a NUL byte in the first 8 KiB means binary."""
    return b"\x00" in data[:8192]


# PEM-armored private keys (RSA, EC, OpenSSH, generic). Header is
# stable across formats. Scanned anywhere in the file because cert
# bundles routinely place certs (1.5–2 KiB each) before the key,
# pushing the BEGIN marker past any short prefix window.
_PEM_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

# `@VAR@` secret-substitution template marker. A file whose source carries
# @VAR@ placeholders is a *template* signal: the resolved file would contain
# a credential at that position. Require at least three chars between the @
# delimiters so single letters and common doc usages (`@A@`, `@O@example.com`)
# do not trip it.
_SECRET_PLACEHOLDER = re.compile(rb"@[A-Z_][A-Z0-9_]{2,}@")


def looks_like_secret(data: bytes) -> bool:
    """Cheap heuristic: does this content likely contain a secret?

    Catches PEM-armored private keys and @VAR@ template placeholders.
    Used as a safety net so deploy/diff output does not leak credentials
    when the user forgot to mark an entry with ``secrets: true``. False
    negatives are expected (AWS keys, tokens in JSON, .netrc, .env, etc.
    are not detected) — this is opportunistic, not a security boundary.
    Always set ``secrets: true`` explicitly on entries known to carry
    credentials and treat this heuristic as a tripwire only.
    """
    if _PEM_PRIVATE_KEY.search(data):
        return True
    if _SECRET_PLACEHOLDER.search(data):
        return True
    return False


def _decode_for_diff(data: bytes) -> Optional[List[str]]:
    """Return text-split lines for diffing, or None if binary/undecodable."""
    if _is_binary(data):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.splitlines(keepends=True)


def _try_delta(src_bytes: bytes, tgt_bytes: bytes, label_old: str, label_new: str) -> Optional[str]:
    """Pipe both contents to `delta` if available; return its stdout.

    `delta` reads a unified diff from stdin and renders it. We feed it
    a python-generated diff so we keep one source of truth for the
    diff body and just borrow delta's syntax highlighting.
    """
    delta = shutil.which("delta")
    if not delta:
        return None
    src_lines = _decode_for_diff(src_bytes)
    tgt_lines = _decode_for_diff(tgt_bytes)
    if src_lines is None or tgt_lines is None:
        return None
    unified = "".join(
        difflib.unified_diff(tgt_lines, src_lines, fromfile=label_old, tofile=label_new)
    )
    if not unified:
        return ""
    try:
        result = subprocess.run(
            [delta, "--paging", "never"],
            input=unified,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def format_diff_bytes(
    src_bytes: bytes, tgt_bytes: bytes, label_path: str, indent: str = "    "
) -> Optional[str]:
    """Build a printable diff from in-memory bytes.

    Returns a string ready to print, or None when no readable diff is
    available (binary content, decode failure). Empty string if the
    inputs are byte-equal. Output is capped at ``_DIFF_MAX_LINES`` with
    a truncation footer and left-padded with ``indent``.
    """
    if src_bytes == tgt_bytes:
        return ""

    label_old = f"a/{label_path}"
    label_new = f"b/{label_path}"

    rendered = _try_delta(src_bytes, tgt_bytes, label_old, label_new)
    if rendered is None:
        src_lines = _decode_for_diff(src_bytes)
        tgt_lines = _decode_for_diff(tgt_bytes)
        if src_lines is None or tgt_lines is None:
            return f"{indent}(binary content changed)"
        rendered = "".join(
            difflib.unified_diff(tgt_lines, src_lines, fromfile=label_old, tofile=label_new)
        )

    if not rendered:
        return ""

    lines = rendered.splitlines()
    truncated = False
    if len(lines) > _DIFF_MAX_LINES:
        omitted = len(lines) - _DIFF_MAX_LINES
        lines = lines[:_DIFF_MAX_LINES]
        truncated = True

    body = "\n".join(f"{indent}{line}" for line in lines)
    if truncated:
        body += f"\n{indent}(... {omitted} more lines)"
    return body
