"""`mgmt:` section: run the standalone `<service>-mgmt` packages (packages/*-mgmt).

Each service's config is translated into that package's config file (or flags),
written to a private temp file and passed to its CLI, the way the nix-config
`*-mgmt` modules do. Secrets stay `*File` paths in the payload: the packages read
them; tools reads them only to hash them (INPUT_HASHED services).

State records what each job last applied (`mgmt`: label -> fingerprint of its
argv and payload). A job whose fingerprint matches its record runs its package's
`--dry-run` first and is skipped when that reports nothing to change. An
INPUT_HASHED job records instead an HMAC-SHA256, keyed by a random per-state
salt (`mgmtSalt`), of its argv, payload and the contents of every `*File` it
names, and is skipped without a dry-run when that matches. `--update` runs
every job. A label no longer in config is forgotten; nothing is removed from
the service.
"""

import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from tools.log import Color, debug, log
from tools.util import for_each_ordered, install_jobs, map_ordered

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

# Their dry-run cannot see all a sync sends (arr: masked secrets), so they are skipped
# only on a salted hash of their whole input, secrets included, and never on a dry-run.
# Changes made on the service side are then not undone until `--update`.
INPUT_HASHED = {"arr"}
SALT_KEY = "mgmtSalt"


@dataclass
class Job:
    """One package run: `<service>-mgmt <argv> [--config-file <payload>] [--dry-run]`."""

    service: str
    label: str
    argv: List[str]
    payload: Optional[Dict] = None
    only_selected: bool = False

    def _blob(self) -> bytes:
        # The round trip turns non-str keys (YAML allows ints) into strings, so sorting never fails.
        plain = json.loads(json.dumps([self.argv, self.payload], default=str))
        return json.dumps(plain, sort_keys=True).encode()

    def fingerprint(self) -> str:
        return hashlib.sha256(self._blob()).hexdigest()

    def input_hash(self, salt: str) -> Optional[str]:
        """HMAC of argv, payload and every `*File` the payload names (contents
        included), keyed by ``salt``; None when a file cannot be read."""
        mac = hmac.new(bytes.fromhex(salt), digestmod=hashlib.sha256)
        mac.update(self._blob())
        for path in sorted(set(_file_values(self.payload))):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except (OSError, ValueError):  # ValueError: a NUL byte in the path
                return None
            for part in (path.encode(), data):
                mac.update(len(part).to_bytes(8, "big"))
                mac.update(part)
        return mac.hexdigest()


def _file_values(value):
    if isinstance(value, list):
        for v in value:
            yield from _file_values(v)
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and k.endswith("File") and isinstance(v, str) and v:
                yield os.path.expanduser(v)
            else:
                yield from _file_values(v)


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
    for name, profile in _mapping(raw.get("profiles", {}), "nextdns.profiles").items():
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
    if config is None:
        return False
    if not isinstance(config, dict):
        return True  # malformed: run so it is reported, not ignored
    return any(v is not None for v in config.values())


def plan(config, base_dir: Optional[str]) -> Tuple[List[Job], List[Tuple[str, str]]]:
    """Jobs for every configured service (`onlySelected` ones marked), and
    (service, error) for those that can't run."""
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
            for job in SERVICES[name](raw, base_dir):
                job.only_selected = only_selected
                jobs.append(job)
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


def _applied(state: Dict) -> Dict[str, str]:
    sec = state.get("mgmt")
    return dict(sec) if isinstance(sec, dict) else {}


def _salt(state: Dict, create: bool) -> Optional[str]:
    salt = state.get(SALT_KEY)
    if isinstance(salt, str) and len(salt) == 64:
        try:
            bytes.fromhex(salt)
            return salt
        except ValueError:
            pass
    if not create:
        return None
    state[SALT_KEY] = secrets.token_hex(32)
    return state[SALT_KEY]


def _record(job: Job, salt: Optional[str]) -> str:
    """What a successful run of ``job`` records: its salted input hash when it has one."""
    hashed = job.input_hash(salt) if job.service in INPUT_HASHED and salt else None
    return hashed or job.fingerprint()


def _unchanged(job: Job, recorded: Dict[str, str], salt: Optional[str]) -> bool:
    """An INPUT_HASHED job whose salted input hash matches its record."""
    record = recorded.get(job.label)
    if not salt or not isinstance(record, str) or not record.isascii():
        return False
    hashed = job.input_hash(salt)
    return hashed is not None and hmac.compare_digest(hashed, record)


def _why_run(job: Job, recorded: Dict[str, str], salt: Optional[str]) -> str:
    """Why an INPUT_HASHED job that is not unchanged would run."""
    if job.input_hash(salt or "00" * 32) is None:
        return "a *File it names cannot be read"
    if job.label not in recorded:
        return "not applied yet"
    return "input changed since last apply"


def has_records(state: Dict) -> bool:
    return bool(_applied(state))


def service_of(label: str) -> str:
    return label.split(" ", 1)[0]


def _stale(config, applied: Dict[str, str], jobs: List[Job], errors) -> List[str]:
    """Recorded labels no longer in config. A service with config errors keeps its own;
    a malformed section keeps all."""
    if not isinstance(config, dict):
        return []
    known = {job.label for job in jobs}
    held = {name for name, _msg in errors}
    return [label for label in applied if label not in known and service_of(label) not in held]


FORGET = "not in config; nothing is removed from the service"


def diff_mgmt(
    config, config_dir: str, state: Dict, update: bool = False
) -> List[Tuple[str, List[str]]]:
    """Dry-run output of each service with pending changes, converged ones left out
    (listed as a re-run with ``update``), and each recorded item no longer in config."""
    config = {} if config is None else config
    jobs, errors = plan(config, config_dir)
    out = [(name, [f"    ! {msg}"]) for name, msg in errors]
    stale = _stale(config, _applied(state), jobs, errors)
    out += [(label, [f"    ~ forget ({FORGET})"]) for label in stale]
    jobs = [job for job in jobs if not job.only_selected]
    recorded, salt = _applied(state), _salt(state, create=False)
    skipped = {
        job.label
        for job in jobs
        if not update and job.service in INPUT_HASHED and _unchanged(job, recorded, salt)
    }

    def dry_run(job: Job) -> Tuple[int, str]:
        return (0, "") if job.label in skipped else _run(job, dry_run=True)

    results = map_ordered(dry_run, jobs, install_jobs())
    for job, (code, output) in zip(jobs, results):
        if code == 0:
            if update:
                out.append((job.label, ["    ~ run again (--update)"]))
            elif job.service in INPUT_HASHED and job.label not in skipped:
                out.append((job.label, [f"    ~ run ({_why_run(job, recorded, salt)})"]))
            continue
        rows = [f"    {line}" for line in output.splitlines() if line.strip()]
        if code != PENDING_EXIT:
            rows.append(f"    ! {job.service}-mgmt dry-run failed (exit {code})")
        out.append((job.label, rows))
    return out


def _forget(state: Dict, applied: Dict[str, str], stale: List[str]) -> None:
    for label in stale:
        log(f"mgmt: forget {label} ({FORGET})", Color.YELLOW)
        applied.pop(label)
    if applied:
        state["mgmt"] = applied
    else:
        state.pop("mgmt", None)


def _converged(job: Job, recorded: Dict[str, str]) -> bool:
    """Applied before with this input, and its package's dry-run reports nothing to change."""
    if recorded.get(job.label) != job.fingerprint():
        return False
    code, _output = _run(job, dry_run=True)
    return code == 0


def install_mgmt(
    config,
    config_dir: str,
    state: Dict,
    update: bool = False,
    persist: Callable[[], None] = lambda: None,
) -> bool:
    """Run every configured service; one failing never stops the others. A job that
    succeeds records its fingerprint; a failed one keeps what it had. A recorded job
    the package reports converged is skipped, unless ``update``."""
    jobs, errors = plan(config, config_dir)
    applied = _applied(state)
    recorded = dict(applied)
    stale = _stale(config, applied, jobs, errors)
    jobs = [job for job in jobs if not job.only_selected]
    ok = not errors
    for name, msg in errors:
        log(f"mgmt: {name}: {msg}", Color.RED)
    workers = install_jobs()
    # Concurrent jobs capture their output so it prints whole, in config order.
    capture = workers > 1 and len(jobs) > 1

    def run(job: Job) -> Tuple[int, Optional[str]]:
        if job.service in INPUT_HASHED:
            skip = job.label in unchanged
        else:
            skip = not update and _converged(job, recorded)
        if skip:
            debug(f"mgmt: {job.label}: up to date")
            return 0, None
        # Hashed before the run: a file edited meanwhile then reruns next deploy.
        record = _record(job, salt)
        log(f"mgmt: {job.label}", Color.BLUE)
        code, output = _run(job, dry_run=False, capture=capture)
        if output.strip():
            log(output.rstrip("\n"), Color.RED if code else "")
        if code != 0:
            log(f"mgmt: {job.label}: {job.service}-mgmt failed (exit {code})", Color.RED)
        return code, record

    salt = _salt(state, create=any(job.service in INPUT_HASHED for job in jobs))
    unchanged = set()
    dropped = False
    for job in jobs:
        if job.service not in INPUT_HASHED:
            continue
        if not update and _unchanged(job, recorded, salt):
            unchanged.add(job.label)
        else:
            # Dropped before the run: a partial or interrupted apply must not leave a
            # hash that a later revert of the input would match.
            dropped = applied.pop(job.label, None) is not None or dropped
    _forget(state, applied, stale)
    if dropped:
        persist()
    failed = []

    def on_result(job: Job, result: Tuple[int, Optional[str]]):
        code, record = result
        if code != 0:
            failed.append(job)
            return
        if record is not None:
            applied[job.label] = record
            state["mgmt"] = applied

    for_each_ordered(run, jobs, workers, on_result)
    ok = ok and not failed
    if not ok:
        log("mgmt: one or more services failed (see above)", Color.RED)
    return ok


def release_mgmt(state: Dict) -> None:
    """No services configured: forget every record; nothing remote is touched."""
    applied = _applied(state)
    _forget(state, applied, list(applied))
    state.pop(SALT_KEY, None)
