"""`mgmt:` section: run the standalone `<service>-mgmt` packages (packages/*-mgmt).

Each service's config is translated into that package's config file (or flags),
written to a private temp file and passed to its CLI, the way the nix-config
`*-mgmt` modules do. Secrets stay `*File` paths: the packages read them; tools
never does.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from tools.log import Color, log
from tools.util import install_jobs, map_ordered

INLINE_SECRET_KEYS = {"apiKey", "password", "token", "webhook", "discordWebhook"}
_PATH_KEYS = {"configDir"}
_PATH_MAPS = {"baseUrlFiles", "varsFiles"}
_EXPAND_KEYS = {"workPath", "forgejoBin"}

ARR_APPS = ("radarr", "sonarr", "lidarr", "prowlarr")

# A service with `onlySelected: true` runs only when named with `--only mgmt:<service>`.
ONLY_SELECTED = "onlySelected"


class MgmtError(Exception):
    """A service's config cannot be turned into a package run."""


# A package's `--dry-run` exits 0 when it would change nothing and this when it would.
PENDING_EXIT = 10


@dataclass
class Job:
    """One package run: `<service>-mgmt <argv> [--config-file <payload>] [--dry-run]`."""

    service: str
    label: str
    argv: List[str]
    payload: Optional[Dict] = None


# -- config -> package input ------------------------------------------------


def config_path(value: str, base_dir: Optional[str]) -> str:
    if not value:
        return value
    value = os.path.expanduser(value)
    if base_dir and not os.path.isabs(value):
        value = os.path.join(base_dir, value)
    return value


def _resolve(value, base_dir: Optional[str], where: str):
    """Copy of `value` with every path key resolved; inline secrets are an error."""
    if isinstance(value, list):
        return [_resolve(v, base_dir, f"{where}[{i}]") for i, v in enumerate(value)]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, v in value.items():
        if key in INLINE_SECRET_KEYS:
            raise MgmtError(f"{where}: inline secret {key!r} is not allowed; use {key}File")
        if isinstance(v, str) and (key.endswith("File") or key in _PATH_KEYS):
            out[key] = config_path(v, base_dir)
        elif isinstance(v, str) and key in _EXPAND_KEYS:
            out[key] = os.path.expanduser(v)
        elif key in _PATH_MAPS and isinstance(v, dict):
            out[key] = {k: config_path(str(p), base_dir) for k, p in v.items()}
        else:
            out[key] = _resolve(v, base_dir, f"{where}.{key}")
    return out


def _check_keys(raw: Dict, allowed, where: str) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise MgmtError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")


def _mapping(raw, where: str) -> Dict:
    if not isinstance(raw, dict):
        raise MgmtError(f"{where} must be a mapping, got {type(raw).__name__}")
    return raw


def _arr(raw: Dict, base_dir) -> List[Job]:
    _check_keys(raw, ARR_APPS, "arr")
    payload = {}
    for app, sub in raw.items():
        if sub is None:
            continue
        where = f"arr.{app}"
        sub = _resolve(_mapping(sub, where), base_dir, where)
        if app == "prowlarr":
            lists = {"indexers", "applications"}
        else:
            lists = {"downloadClients", "rootFolders"}
        _check_keys(sub, {"baseUrl", "apiKeyFile", "bindAddress"} | lists, where)
        sub = {k: v for k, v in sub.items() if v is not None}
        if "bindAddress" in sub:
            sub["hostConfig"] = {"bindAddress": sub.pop("bindAddress")}
        if not sub.get("baseUrl"):
            raise MgmtError(f"{where}.baseUrl is required")
        payload[app] = sub
    return [Job("arr", "arr", ["sync"], payload)]


def _beszel(raw: Dict, base_dir) -> List[Job]:
    raw = _resolve(raw, base_dir, "beszel")
    _check_keys(
        raw,
        {"baseUrl", "baseUrlFiles", "emailFile", "passwordFile", "discordWebhookFile"}
        | {"systems", "userSettings"},
        "beszel",
    )
    if not raw.get("baseUrl") or raw.get("systems") is None:
        raise MgmtError("beszel: baseUrl and systems are required")
    payload = {
        "base_url": raw["baseUrl"],
        # beszel-mgmt compares ports as strings.
        "systems": [{**s, "port": str(s["port"])} if "port" in s else s for s in raw["systems"]],
    }
    for key, out in (
        ("baseUrlFiles", "base_url_files"),
        ("emailFile", "email_file"),
        ("passwordFile", "password_file"),
        ("discordWebhookFile", "discord_webhook_file"),
        ("userSettings", "user_settings"),
    ):
        if raw.get(key):
            payload[out] = raw[key]
    return [Job("beszel", "beszel", ["sync"], payload)]


def _forgejo(raw: Dict, base_dir) -> List[Job]:
    raw = _resolve(raw, base_dir, "forgejo")
    _check_keys(
        raw,
        {"baseUrl", "forgejoBin", "configFile", "workPath", "tokenFile", "users", "repositories"},
        "forgejo",
    )
    if not raw.get("baseUrl") or not raw.get("forgejoBin"):
        raise MgmtError("forgejo: baseUrl and forgejoBin are required")
    return [Job("forgejo", "forgejo", ["sync"], raw)]


def _jellyfin(raw: Dict, base_dir) -> List[Job]:
    raw = _resolve(raw, base_dir, "jellyfin")
    _check_keys(raw, {"baseUrl", "apiKeyFile", "bindAddress", "libraries"}, "jellyfin")
    if not raw.get("baseUrl"):
        raise MgmtError("jellyfin.baseUrl is required")
    payload = {"baseUrl": raw["baseUrl"]}
    if raw.get("apiKeyFile"):
        payload["apiKeyFile"] = raw["apiKeyFile"]
    if raw.get("bindAddress") is not None:
        payload["networkConfig"] = {"localNetworkAddresses": [raw["bindAddress"]]}
    if raw.get("libraries") is not None:
        libraries = []
        for lib in raw["libraries"]:
            lib = dict(lib)
            options = {
                k: lib.pop(k)
                for k in ("enableRealtimeMonitor", "automaticRefreshIntervalDays")
                if k in lib
            }
            libraries.append({**lib, **({"libraryOptions": options} if options else {})})
        payload["libraries"] = libraries
    return [Job("jellyfin", "jellyfin", ["sync"], payload)]


def _nextdns(raw: Dict, base_dir) -> List[Job]:
    _check_keys(raw, {"profiles"}, "nextdns")
    jobs = []
    for name, profile in _mapping(raw.get("profiles") or {}, "nextdns.profiles").items():
        where = f"nextdns.profiles.{name}"
        p = _resolve(_mapping(profile, where), base_dir, where)
        _check_keys(p, {"profileFile", "apiKeyFile", "profileIdFile", "vars", "varsFiles"}, where)
        if not p.get("profileFile"):
            raise MgmtError(f"{where}.profileFile is required")
        argv = ["update", "--name", str(name), "--profile-file", p["profileFile"]]
        for key, flag in (("apiKeyFile", "--api-key-file"), ("profileIdFile", "--profile-id-file")):
            if p.get(key):
                argv += [flag, p[key]]
        for k, v in (p.get("vars") or {}).items():
            argv += ["--var", f"{k}={v}"]
        for k, v in (p.get("varsFiles") or {}).items():
            argv += ["--var-file", f"{k}={v}"]
        jobs.append(Job("nextdns", f"nextdns {name}", argv))
    return jobs


def _syncthing(raw: Dict, base_dir) -> List[Job]:
    raw = _resolve(raw, base_dir, "syncthing")
    _check_keys(
        raw,
        {"baseUrl", "configDir", "localDeviceName", "gui", "devices"}
        | {"deviceDefinitionsFile", "folders", "restart"},
        "syncthing",
    )
    if not raw.get("baseUrl"):
        raise MgmtError("syncthing.baseUrl is required")
    if not raw.get("configDir"):
        raise MgmtError("syncthing.configDir is required (the API key is read from config.xml)")
    argv = [
        "declarative",
        "--base-url",
        raw["baseUrl"],
        "--config-xml",
        os.path.join(raw["configDir"], "config.xml"),
    ]
    if raw.get("restart"):
        argv.append("--restart")
    payload = {
        k: raw[k]
        for k in ("gui", "devices", "deviceDefinitionsFile", "folders", "localDeviceName")
        if raw.get(k) is not None
    }
    return [Job("syncthing", "syncthing", argv, payload)]


SERVICES: Dict[str, Callable[[Dict, Optional[str]], List[Job]]] = {
    "arr": _arr,
    "beszel": _beszel,
    "forgejo": _forgejo,
    "jellyfin": _jellyfin,
    "nextdns": _nextdns,
    "syncthing": _syncthing,
}


def has_work(config) -> bool:
    """Gate: an absent or empty section means no-op and no network calls."""
    if not isinstance(config, dict):
        return bool(config)  # malformed: run so it is reported, not ignored
    return any(v is not None for v in config.values())


def plan(config, base_dir: Optional[str]) -> Tuple[List[Job], List[Tuple[str, str]]]:
    """Jobs for every configured service but `onlySelected` ones, and (service, error)
    for those that can't run, `onlySelected` ones included."""
    if not isinstance(config, dict):
        return [], [("mgmt", "mgmt must be a mapping")]
    jobs: List[Job] = []
    errors: List[Tuple[str, str]] = []
    for name, raw in config.items():
        if raw is None:
            continue  # null (children commented out) is unmanaged
        if name not in SERVICES:
            errors.append((str(name), f"unknown service {name!r}"))
            continue
        try:
            raw = dict(_mapping(raw, name))
            only_selected = raw.pop(ONLY_SELECTED, False)
            if not isinstance(only_selected, bool):
                raise MgmtError(f"{name}.{ONLY_SELECTED} must be true or false")
            service_jobs = SERVICES[name](raw, base_dir)
            if not only_selected:
                jobs += service_jobs
        except (MgmtError, KeyError, TypeError, AttributeError) as e:
            errors.append((name, str(e) if isinstance(e, MgmtError) else f"bad config: {e!r}"))
    return jobs, errors


# -- running ------------------------------------------------------------------


def binary(service: str) -> Optional[str]:
    """`<service>-mgmt` on PATH, else next to the running `tools` (a uv tool bin dir)."""
    name = f"{service}-mgmt"
    found = shutil.which(name)
    if found:
        return found
    sibling = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), name)
    return sibling if os.path.isfile(sibling) and os.access(sibling, os.X_OK) else None


def _run(job: Job, dry_run: bool, capture: bool = False) -> Tuple[int, str]:
    """(exit code, output). Output is captured for a dry run or with ``capture``,
    streamed otherwise."""
    exe = binary(job.service)
    if exe is None:
        return 127, f"{job.service}-mgmt not found on PATH or next to tools"
    argv = [exe] + job.argv
    payload_file = None
    try:
        if job.payload is not None:
            fd, payload_file = tempfile.mkstemp(prefix=f"{job.service}-mgmt.", suffix=".json")
            with os.fdopen(fd, "w") as f:
                json.dump(job.payload, f)
            argv += ["--config-file", payload_file]
        if dry_run:
            argv.append("--dry-run")
        if dry_run or capture:
            result = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            return result.returncode, result.stdout
        return subprocess.run(argv).returncode, ""
    except OSError as e:
        return 127, f"{job.service}-mgmt: {e.strerror or e}"
    finally:
        if payload_file:
            os.unlink(payload_file)


def diff_mgmt(config: Dict, config_dir: str) -> List[Tuple[str, List[str]]]:
    """Dry-run output of each service with pending changes; converged ones are left out."""
    jobs, errors = plan(config, config_dir)
    out = [(name, [f"    ! {msg}"]) for name, msg in errors]
    results = map_ordered(lambda job: _run(job, dry_run=True), jobs, install_jobs())
    for job, (code, output) in zip(jobs, results):
        if code == 0:
            continue
        rows = [f"    {line}" for line in output.splitlines() if line.strip()]
        if code != PENDING_EXIT:
            rows.append(f"    ! {job.service}-mgmt dry-run failed (exit {code})")
        out.append((job.label, rows))
    return out


def install_mgmt(config: Dict, config_dir: str, state: Dict) -> bool:
    """Run every configured service; one failing never stops the others."""
    # mgmt keeps no state; drop what an older tools version left.
    state.pop("mgmt", None)
    jobs, errors = plan(config, config_dir)
    ok = not errors
    for name, msg in errors:
        log(f"mgmt: {name}: {msg}", Color.RED)
    workers = install_jobs()
    # Concurrent jobs capture their output so it prints whole, in config order.
    capture = workers > 1 and len(jobs) > 1

    def run(job: Job) -> int:
        log(f"mgmt: {job.label}", Color.BLUE)
        code, output = _run(job, dry_run=False, capture=capture)
        if output.strip():
            log(output.rstrip("\n"), Color.RED if code else "")
        if code != 0:
            log(f"mgmt: {job.label}: {job.service}-mgmt failed (exit {code})", Color.RED)
        return code

    for code in map_ordered(run, jobs, workers):
        ok = ok and code == 0
    if not ok:
        log("mgmt: one or more services failed (see above)", Color.RED)
    return ok


def release_mgmt(state: Dict) -> None:
    """No services configured: drop leftover state; nothing remote is touched."""
    state.pop("mgmt", None)
