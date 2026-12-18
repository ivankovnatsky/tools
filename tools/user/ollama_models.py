"""Manage Ollama models declaratively.

Pulls desired models via `ollama pull` and tracks them in state.
Previously-managed models that fall out of the desired list are removed
via `ollama rm`; models pulled out-of-band are never touched. The
reconciler degrades gracefully when the Ollama CLI is missing or the
daemon is not reachable, matching the prior shell-snippet behavior.
"""

import os
import shutil
from typing import Dict, List, Optional, Set

from tools.log import Color, log
from tools.util import for_each_ordered, install_jobs, run_command

_OLLAMA_PATH_FALLBACKS = ["/opt/homebrew/bin", "/usr/bin"]


def _canonical(model: str) -> str:
    """Normalize a model ref so untagged names match `ollama list` output.

    `ollama pull foo` is reported by `ollama list` as `foo:latest`, so a
    naive set comparison would never converge. We append `:latest` to
    any ref that lacks an explicit tag, both before comparing against
    the live list and before persisting to state.
    """
    # Only the last path element carries a tag; `host:5000/foo` has a port.
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


def _find_ollama() -> Optional[str]:
    ollama = shutil.which("ollama")
    if ollama:
        return ollama
    for d in _OLLAMA_PATH_FALLBACKS:
        candidate = os.path.join(d, "ollama")
        if os.path.exists(candidate):
            return candidate
    return None


def _build_env(config: Dict) -> Dict[str, str]:
    env = os.environ.copy()
    if config.get("host"):
        env["OLLAMA_HOST"] = config["host"]
    if config.get("modelsPath"):
        env["OLLAMA_MODELS"] = os.path.expanduser(config["modelsPath"])
    return env


def _list_installed(ollama: str, env: Dict[str, str]) -> Optional[Set[str]]:
    """Return the set of installed model tags, or None if the daemon is down."""
    rc, stdout, _ = run_command([ollama, "list"], env=env)
    if rc != 0:
        return None
    installed: Set[str] = set()
    lines = stdout.splitlines()
    for line in lines[1:] if lines else []:
        parts = line.split()
        if parts:
            installed.add(parts[0])
    return installed


def _context(config: Dict) -> str:
    """Where a tracked model lives: models on another host or path aren't ours."""
    host = config.get("host") or ""
    models_path = os.path.expanduser(config.get("modelsPath") or "")
    return f"{host}|{models_path}"


def _tracked_for_context(config: Dict, state: Dict) -> List[str]:
    """Tracked models, but only if state was written against this context.

    Pointing `host` at a different server makes the recorded names refer to
    models we never pulled there — treating them as ours would delete
    someone else's identically-named model.
    """
    section = state.get("ollamaModels", {})
    if section.get("context", _context(config)) != _context(config):
        return []
    return [_canonical(m) for m in section.get("installed", [])]


def plan(config: Dict, state: Dict, update: bool = False) -> Dict:
    """What deploy does with models; the preview renders the same plan.

    ``skip`` is set (to why, or "" when nothing is declared or tracked) when
    there is nothing to act on.
    """
    desired = {_canonical(m) for m in (config.get("models", []) or [])}
    tracked = set(_tracked_for_context(config, state))
    if not desired and not tracked:
        return {"skip": ""}

    ollama = _find_ollama()
    if not ollama:
        return {"skip": "ollama CLI not found"}

    env = _build_env(config)
    installed = _list_installed(ollama, env)
    if installed is None:
        return {"skip": "ollama daemon not reachable"}

    return {
        "skip": None,
        "ollama": ollama,
        "env": env,
        "installed": installed,
        "tracked": tracked,
        "pull": sorted(desired - installed),
        "refresh": sorted(desired & tracked & installed) if update else [],
        "remove": sorted((tracked & installed) - desired),
        # Tracked models that vanished out-of-band produce no pull/remove work,
        # so without their own diff line deploy short-circuits and state keeps
        # claiming them — a later manual pull would then be mistaken for ours
        # and deleted.
        "forget": sorted(tracked - installed - desired),
    }


def diff_ollama_models(config: Dict, state: Dict, update: bool = False) -> List[str]:
    """Return human-readable changes the reconciler would apply."""
    p = plan(config, state, update)
    if p["skip"] is not None:
        return [f"  ? {p['skip']}"] if p["skip"] else []
    return (
        [f"  + pull {m}" for m in p["pull"]]
        + [f"  ~ pull {m} (--update)" for m in p["refresh"]]
        + [f"  - remove {m}" for m in p["remove"]]
        + [f"  ~ forget {m}" for m in p["forget"]]
    )


def install_ollama_models(config: Dict, state: Dict, update: bool = False) -> bool:
    """Reconcile installed Ollama models toward the desired list.

    With ``update``, tracked desired models are pulled again, which moves a
    tag to its newest upstream digest.
    """
    p = plan(config, state, update)
    if p["skip"] is not None:
        if p["skip"]:
            log(f"{p['skip']}, skipping model management", Color.YELLOW)
        return True
    ollama, env, installed, tracked = p["ollama"], p["env"], p["installed"], p["tracked"]

    success = True
    newly_pulled: Set[str] = set()

    def pull(model: str) -> bool:
        log(f"Pulling {model} ...", Color.GREEN)
        rc, _, stderr = run_command([ollama, "pull", model], env=env)
        if rc != 0:
            log(f"Failed to pull {model}: {stderr.strip()}", Color.RED)
        return rc == 0

    to_pull = sorted(set(p["pull"]) | set(p["refresh"]))
    failed = []

    def record(model: str, ok: bool):
        if not ok:
            failed.append(model)
            return
        tracked.add(model)
        newly_pulled.add(model)
        section = state.setdefault("ollamaModels", {})
        section["installed"] = sorted(tracked)
        section["context"] = _context(config)

    for_each_ordered(pull, to_pull, install_jobs(), record)
    success = not failed

    for model in p["remove"]:
        log(f"Removing {model} ...", Color.GREEN)
        rc, _, stderr = run_command([ollama, "rm", model], env=env)
        if rc != 0:
            log(f"Failed to remove {model}: {stderr.strip()}", Color.RED)
            success = False
            continue
        tracked.discard(model)
    # Drop entries that vanished from ollama out-of-band so state
    # converges. Union in `newly_pulled` because `installed` is the
    # pre-pull snapshot and would otherwise discard models pulled
    # in this same run.
    tracked &= installed | newly_pulled

    section = state.setdefault("ollamaModels", {})
    section["installed"] = sorted(tracked)
    section["context"] = _context(config)
    return success
