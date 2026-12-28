import json
import os
import re
import socket
import sys
from typing import Any, Dict, List, Optional

from tools.fsutil import resolve_path

SUPPORTED_SUFFIXES = (".json", ".yaml", ".yml", ".toml", ".py")
# Folder of the config dir holding the modules Python config files import as `lib.<name>`.
PYTHON_LIB = "lib"

SECTIONS = (
    "bun",
    "npm",
    "uv",
    "go",
    "cargo",
    "pi",
    "mcp",
    "curlShell",
    "gitRepos",
    "sops",
    "templates",
    "files",
    "fetch",
    "env",
    "skills",
    "links",
    "brew",
    "ollamaModels",
    "flatpak",
    "pacman",
    "aur",
    "nix",
    "settingsctl",
    "users",
    "plist",
    "ini",
    "launchd",
    "systemd",
    "defaults",
    "dock",
    "mgmt",
)

# Top-level keys that are not sections. `include` is consumed per file by
# load_config and never reaches the merged config.
SETTINGS_KEYS = ("stateFile", "paths", "vars", "include")
TOP_LEVEL_KEYS = frozenset(SECTIONS + SETTINGS_KEYS)
_RENAMED_KEYS = {"services": "mgmt"}

# Sections with no Linux implementation; a Linux config naming one is an error.
DARWIN_SECTIONS = ("brew", "settingsctl", "launchd", "defaults", "dock")


_PACKAGE_SECTIONS = ("bun", "npm", "uv", "go", "cargo", "pi")

# Keys whose value is what a section manages: it drops what it tracks but no
# longer finds there. A YAML key with nothing under it (`files:`, `uv:
# {packages: }`) is null, which sections read as empty, removing everything
# tracked. Paths are relative to the section; () is the section, "*" any key.
_MAP, _LIST = "mapping", "list"
_MANAGED_KEYS: Dict[str, Dict[tuple, str]] = {
    **{s: {(): _MAP, ("packages",): _MAP} for s in _PACKAGE_SECTIONS},
    "mcp": {(): _MAP, ("servers",): _MAP},
    "curlShell": {(): _MAP},
    "gitRepos": {(): _MAP},
    "sops": {(): _MAP, ("secrets",): _MAP},
    "templates": {(): _MAP},
    "files": {(): _LIST},
    "fetch": {(): _MAP},
    "env": {(): _MAP, ("vars",): _MAP, ("path",): _LIST},
    "skills": {(): _MAP, ("sources",): _MAP, ("targets",): _LIST, ("enable",): _LIST},
    "links": {(): _LIST},
    "brew": {
        (): _MAP,
        ("brews",): _LIST,
        ("casks",): _LIST,
        ("taps",): _LIST,
        ("masApps",): _MAP,
        ("trust",): _MAP,
        ("trust", "taps"): _LIST,
    },
    "ollamaModels": {(): _MAP, ("models",): _LIST},
    "flatpak": {(): _MAP, ("packages",): f"{_LIST} or {_MAP}", ("remotes",): _MAP},
    "settingsctl": {
        (): _MAP,
        ("fullDiskAccess",): _LIST,
        ("accessibility",): _LIST,
        ("loginItems",): _LIST,
    },
    "pacman": {(): _MAP, ("packages",): _LIST, ("protected",): _LIST},
    "aur": {(): _MAP, ("packages",): _LIST},
    "nix": {(): _MAP, ("settings",): _MAP},
    "users": {(): _MAP},
    "plist": {(): _MAP},
    "ini": {(): _MAP},
    "launchd": {(): _MAP, ("agents",): _MAP, ("daemons",): _MAP},
    "systemd": {(): _MAP, ("system",): _MAP, ("user",): _MAP},
    "defaults": {(): _MAP, ("user",): _MAP, ("currentHost",): _MAP, ("system",): _MAP},
    "dock": {(): _MAP, ("apps",): _LIST, ("others",): _LIST},
    "mgmt": {(): _MAP, ("*",): _MAP, ("nextdns", "profiles"): _MAP},
}


def _nulls(value: Any, path: tuple, where: str) -> List[str]:
    """Dotted names of the nulls ``path`` reaches under ``value``."""
    if not path:
        return [where] if value is None else []
    if not isinstance(value, dict):
        return []
    head, rest = path[0], path[1:]
    keys = list(value) if head == "*" else [head] if head in value else []
    return [name for k in keys for name in _nulls(value[k], rest, f"{where}.{k}")]


def null_section_errors(config: Dict[str, Any]) -> Dict[str, List[str]]:
    """{section: errors} for each null where a section expects what it manages.

    Each such section is held, removals included: an absent key still means
    none and `{}`/`[]` still removes everything, but a bare key left after
    commenting out its entries must not."""
    held: Dict[str, List[str]] = {}
    for section, keys in _MANAGED_KEYS.items():
        for path, kind in keys.items():
            for where in _nulls(config.get(section, {}), path, section):
                empty = "{}" if kind == _MAP else "[]"
                held.setdefault(section, []).append(
                    f"{where} must be a {kind}, got NoneType (use {empty} for none)"
                )
    return held


class ConfigError(Exception):
    """Raised when the config cannot be resolved into a usable desired state."""


# Managed lists that includes extend instead of replace.
_APPEND_LISTS = frozenset(
    (section, *path)
    for section, keys in _MANAGED_KEYS.items()
    for path, kind in keys.items()
    if kind.startswith(_LIST)
)


# Managed lists whose entries an overlay replaces by this key, not only when identical.
_LIST_ITEM_KEYS = {("links",): "target"}
# Order and repeats (spacers) are meant: these append without dropping anything.
_PLAIN_APPEND = frozenset({("dock", "apps"), ("dock", "others")})


def _same_item(path: tuple, a: Any, b: Any) -> bool:
    key = _LIST_ITEM_KEYS.get(path)
    if key and isinstance(a, dict) and isinstance(b, dict) and key in a:
        return a.get(key) == b.get(key)
    return a == b


def deep_merge(
    base: Dict[str, Any], overlay: Dict[str, Any], append_lists: bool = False, _path: tuple = ()
) -> Dict[str, Any]:
    """Deep-merge overlay into base.

    Rules:
      - scalar values: overlay wins
      - dict values: recurse
      - list values: overlay REPLACES, except that with ``append_lists`` a
        managed list (`files`, `brew.brews`, `dock.apps`, ...) is base's items
        followed by overlay's, dropping a base item the overlay repeats (for
        `links`, any base entry with the same target), so later sources win;
        `dock` lists append as they are
      - missing keys: keep existing value
    """
    result = dict(base)
    for key, overlay_value in overlay.items():
        base_value = result.get(key)
        path = (*_path, key)
        if isinstance(base_value, dict) and isinstance(overlay_value, dict):
            result[key] = deep_merge(base_value, overlay_value, append_lists, path)
        elif (
            append_lists
            and path in _APPEND_LISTS
            and isinstance(base_value, list)
            and isinstance(overlay_value, list)
        ):
            kept = base_value
            if path not in _PLAIN_APPEND:
                kept = [v for v in kept if not any(_same_item(path, v, o) for o in overlay_value)]
            result[key] = kept + overlay_value
        else:
            result[key] = overlay_value
    return result


def check_top_level_keys(data: Dict[str, Any], source: str) -> None:
    """Reject top-level keys no section or setting reads."""
    unknown = sorted((k for k in data if k not in TOP_LEVEL_KEYS), key=str)
    if not unknown:
        return
    hints = "".join(
        f"; use {_RENAMED_KEYS[key]!r} instead of {key!r} (renamed)"
        for key in unknown
        if key in _RENAMED_KEYS
    )
    raise ConfigError(
        f"{source}: unknown top-level key(s) {', '.join(repr(k) for k in unknown)}{hints}"
        f" (valid keys: {', '.join(sorted(TOP_LEVEL_KEYS))})"
    )


_UNIQUE_KEY_LOADER = None


def _unique_key_loader():
    """SafeLoader that rejects duplicate mapping keys instead of keeping the last."""
    global _UNIQUE_KEY_LOADER
    if _UNIQUE_KEY_LOADER is not None:
        return _UNIQUE_KEY_LOADER
    import yaml

    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_document(self, node):
            # Checked on the whole graph before construction: flatten_mapping
            # rewrites an aliased mapping's node.value in place when a `<<:`
            # reaches it first, and keys pulled in by `<<:` may legitimately be
            # overridden locally.
            self._check_duplicate_keys(node)
            return super().construct_document(node)

        def flatten_mapping(self, node):
            # PyYAML 6.0.4 dedupes merged pairs by key-string identity, so an
            # interned key from `<<:` beats a nested mapping's own override.
            # Keep the 6.0.3 semantics so results don't depend on the version.
            merge = []
            index = 0
            while index < len(node.value):
                key_node, value_node = node.value[index]
                if key_node.tag == "tag:yaml.org,2002:merge":
                    del node.value[index]
                    if isinstance(value_node, yaml.MappingNode):
                        self.flatten_mapping(value_node)
                        merge.extend(value_node.value)
                    elif isinstance(value_node, yaml.SequenceNode):
                        submerge = []
                        for subnode in value_node.value:
                            if not isinstance(subnode, yaml.MappingNode):
                                raise yaml.constructor.ConstructorError(
                                    "while constructing a mapping",
                                    node.start_mark,
                                    f"expected a mapping for merging, but found {subnode.id}",
                                    subnode.start_mark,
                                )
                            self.flatten_mapping(subnode)
                            submerge.append(subnode.value)
                        for value in reversed(submerge):
                            merge.extend(value)
                    else:
                        raise yaml.constructor.ConstructorError(
                            "while constructing a mapping",
                            node.start_mark,
                            "expected a mapping or list of mappings for merging,"
                            f" but found {value_node.id}",
                            value_node.start_mark,
                        )
                elif key_node.tag == "tag:yaml.org,2002:value":
                    key_node.tag = "tag:yaml.org,2002:str"
                    index += 1
                else:
                    index += 1
            if merge:
                node.value = merge + node.value

        def _check_duplicate_keys(self, root):
            stack, visited = [root], set()
            while stack:
                node = stack.pop()
                if id(node) in visited:
                    continue
                visited.add(id(node))
                if isinstance(node, yaml.SequenceNode):
                    stack.extend(node.value)
                elif isinstance(node, yaml.MappingNode):
                    seen: Dict[Any, Any] = {}
                    for key_node, value_node in node.value:
                        stack.extend((key_node, value_node))
                        if key_node.tag == "tag:yaml.org,2002:merge" or not isinstance(
                            key_node, yaml.ScalarNode
                        ):
                            continue
                        if key_node.tag == "tag:yaml.org,2002:value":
                            key = "="  # flatten_mapping later turns `=` keys into strings
                        else:
                            key = self.construct_object(key_node)
                        if key in seen:
                            raise yaml.constructor.ConstructorError(
                                None,
                                None,
                                f"duplicate key {key!r} on line {key_node.start_mark.line + 1}"
                                f" (first defined on line {seen[key].start_mark.line + 1})",
                            )
                        seen[key] = key_node

    _UNIQUE_KEY_LOADER = UniqueKeyLoader
    return UniqueKeyLoader


def check_platform_sections(config: Dict[str, Any], platform: Optional[str] = None) -> None:
    """Reject macOS-only sections in a config deployed anywhere else."""
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return
    found = [s for s in DARWIN_SECTIONS if s in config]
    if found:
        raise ConfigError(
            f"macOS-only section(s) {', '.join(repr(s) for s in found)} on {platform}; "
            "drop them from this host's config"
        )


HOOK_KEYS = ("onChange", "onUpdate", "postInstall")
_RM = re.compile(r"(?:^|[;&|(`\n])\s*(?:\S*/)?rm(?:\s|$)")


def rm_hook_warnings(config: Any, path: str = "") -> List[str]:
    """Hook commands running `rm`: tools cannot make them recoverable, so
    suggest `trash` (a warning, not an error)."""
    found: List[str] = []
    items = (
        config.items()
        if isinstance(config, dict)
        else enumerate(config)
        if isinstance(config, list)
        else ()
    )
    for key, value in items:
        where = f"{path}.{key}" if path else str(key)
        if key in HOOK_KEYS and isinstance(value, str) and _RM.search(value):
            found.append(f"{where} runs rm; use trash so removed data stays recoverable")
        elif key != "content" and isinstance(value, (dict, list)):
            found += rm_hook_warnings(value, where)
    return found


def _load_raw(path: str, config_dir: str = "") -> Dict[str, Any]:
    """Load a single config file without processing includes."""
    suffix = os.path.splitext(path)[1].lower()

    if suffix == ".json":
        with open(path, "r") as f:
            content = f.read()
        if not content.strip():
            return {}
        return json.loads(content)

    if suffix in (".yaml", ".yml"):
        import yaml  # lazy import

        with open(path, "r") as f:
            try:
                data = yaml.load(f, Loader=_unique_key_loader())
            except yaml.YAMLError as exc:
                raise ConfigError(f"{path}: {exc}") from None
        return data or {}

    if suffix == ".toml":
        import tomllib  # stdlib, Python 3.11+

        with open(path, "rb") as f:
            return tomllib.load(f)

    if suffix == ".py":
        from tools import python_config

        return python_config.load(path, config_dir or os.path.dirname(path))

    raise ValueError(f"Unsupported config file suffix {suffix!r}: {path}")


def load_config(
    path: str,
    _seen: Optional[Dict[str, None]] = None,
    loaded: Optional[List[str]] = None,
    config_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Load a config file and resolve include directives.

    If the file contains an ``include:`` key with a list of relative
    paths, each included file is loaded (recursively) and deep-merged
    in order. The including file's own keys are then merged on top,
    so local values override included ones, and managed lists append
    (see ``deep_merge``).

    Paths in ``include:`` are resolved relative to the directory
    containing the file that declares them. Python files import shared
    modules from ``config_dir``'s ``lib/`` (default: the directory of
    ``path``). Every file read, and that ``lib/`` for a Python file, is
    appended to ``loaded``.
    """
    abs_path = os.path.abspath(path)
    config_dir = config_dir or os.path.dirname(abs_path)
    if loaded is not None:
        loaded.append(abs_path)
        if abs_path.lower().endswith(".py"):
            loaded.append(os.path.join(os.path.abspath(config_dir), PYTHON_LIB))

    # Insertion-ordered dict-as-set: the error message renders the actual
    # include chain, not an arbitrary set ordering.
    if _seen is None:
        _seen = {}
    if abs_path in _seen:
        raise ValueError(
            f"Circular include detected: {path} was already included "
            f"(chain: {' -> '.join(_seen)} -> {abs_path})"
        )
    _seen = {**_seen, abs_path: None}  # copy to avoid cross-branch pollution

    data = _load_raw(path, config_dir)
    if not isinstance(data, dict):
        # deep_merge on a list/str would die with a raw AttributeError.
        raise ConfigError(f"{path}: top level must be a mapping, got {type(data).__name__}")
    check_top_level_keys(data, path)

    includes = data.pop("include", None)
    if not includes:
        return data

    if not isinstance(includes, list):
        raise TypeError(
            f"include: must be a list of paths, got {type(includes).__name__} in {path}"
        )

    base_dir = os.path.dirname(abs_path)
    merged: Dict[str, Any] = {}
    for inc_path in includes:
        resolved = os.path.normpath(resolve_path(str(inc_path), base_dir))
        if not os.path.isfile(resolved):
            raise FileNotFoundError(
                f"include: {inc_path!r} resolved to {resolved} but file does not exist "
                f"(included from {path})"
            )
        included = load_config(resolved, _seen, loaded, config_dir)
        merged = deep_merge(merged, included, append_lists=True)

    return deep_merge(merged, data, append_lists=True)


_PINNED_HOSTNAME: Optional[str] = None
_MACHINE: Optional[str] = None


def set_machine(name: Optional[str]) -> None:
    """Load machines/<name>.* from config dirs instead of the hostname's file."""
    global _MACHINE
    if name is not None and (not name or "/" in name or name in (".", "..")):
        raise ConfigError(f"Invalid machine name: {name!r}")
    _MACHINE = name


def pin_hostname() -> str:
    """Keep the machine chosen now for the rest of this process and its forks, so a
    hostname set mid-run (settingsctl hostName under sudo) cannot switch configs."""
    global _PINNED_HOSTNAME
    _PINNED_HOSTNAME = None
    _PINNED_HOSTNAME = _get_hostname()
    return _PINNED_HOSTNAME


def _get_hostname() -> str:
    """Get the short hostname (strip .local suffix on macOS)."""
    if _PINNED_HOSTNAME is not None:
        return _PINNED_HOSTNAME
    hostname = socket.gethostname()
    # macOS commonly appends .local
    if hostname.endswith(".local"):
        hostname = hostname[: -len(".local")]
    return hostname


def load_config_dir(path: str, loaded: Optional[List[str]] = None) -> Dict[str, Any]:
    """Load config for the current host from a tools-config directory.

    The directory must contain ``machines/``. The loader detects the
    current hostname, loads ``machines/<hostname>.yaml`` (or
    .yml/.json/.toml/.py), else ``machines/<hostname>/default.yaml``, and the
    files it names in ``include:``. Nothing else
    in the directory is read.
    """
    if not os.path.isdir(path):
        raise NotADirectoryError(f"Not a directory: {path}")

    machines_dir = os.path.join(path, "machines")
    if not os.path.isdir(machines_dir):
        raise ConfigError(
            f"No machines/ directory in {path}; pass a config file or a "
            "directory with machines/<hostname>.yaml"
        )

    return _load_host_config(path, machines_dir, loaded)


def _load_host_config(
    config_dir: str, machines_dir: str, loaded: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Load config for the current host from machines/<hostname>.*, or
    machines/<machine>.* when --machine is given."""
    hostname = _MACHINE if _MACHINE is not None else _get_hostname()

    # Find the host config file: machines/<host>.<ext>, else machines/<host>/default.<ext>
    host_file = None
    flat = [os.path.join(machines_dir, hostname + s) for s in SUPPORTED_SUFFIXES]
    nested = [os.path.join(machines_dir, hostname, "default" + s) for s in SUPPORTED_SUFFIXES]
    if loaded is not None:
        # Any candidate appearing later changes which file loads, or makes it ambiguous.
        loaded.extend(os.path.abspath(c) for c in flat + nested)
    for candidate in flat + nested:
        if os.path.isfile(candidate):
            host_file = candidate
            break

    if host_file in flat:
        both = [c for c in nested if os.path.isfile(c)]
        if both:
            raise ConfigError(
                f"Both {host_file} and {both[0]} exist; keep one entry point for {hostname!r}"
            )

    if not host_file:
        # Continuing would hand the reconcilers an empty desired state, which
        # now reads as "remove everything we track" rather than "nothing to do".
        what = "machine" if _MACHINE is not None else "hostname"
        raise ConfigError(f"No machine config found for {what} {hostname!r} in {machines_dir}")

    return load_config(host_file, loaded=loaded, config_dir=config_dir)


# --------------------------------------------------------------------------
# Placeholders (`vars`, ${var}, ${env:NAME}, ${sopsPath:NAME})
# --------------------------------------------------------------------------


def _config_relative(path: Any, config_dir: Optional[str]) -> Any:
    if not isinstance(path, str) or not path or not config_dir:
        return path
    return resolve_path(path, config_dir)


def _prepare_sops(raw: Any, config_dir: Optional[str]) -> Any:
    if not isinstance(raw, dict):
        return raw
    out = dict(raw)
    if "defaultSopsFile" in out:
        out["defaultSopsFile"] = _config_relative(out["defaultSopsFile"], config_dir)
    secrets = out.get("secrets")
    if isinstance(secrets, dict):
        out["secrets"] = {
            name: (
                {**spec, "sopsFile": _config_relative(spec["sopsFile"], config_dir)}
                if isinstance(spec, dict) and "sopsFile" in spec
                else spec
            )
            for name, spec in secrets.items()
        }
    return out


def _prepare_templates(
    raw: Any, resolver, config_dir: Optional[str], sources: Optional[List[str]] = None
) -> Any:
    from tools.placeholders import PlaceholderError

    if not isinstance(raw, dict):
        return raw
    out = {}
    for name, spec in raw.items():
        where = f"templates.{name}"
        if not isinstance(spec, dict):
            out[name] = spec
            continue
        spec = dict(spec)
        if "file" in spec:
            if "content" in spec:
                raise ConfigError(f"{where}: set either file or content, not both")
            try:
                source = resolver.resolve(spec.pop("file"), f"{where}.file")
            except PlaceholderError as exc:
                raise ConfigError(str(exc)) from None
            if not isinstance(source, str) or not source:
                raise ConfigError(f"{where}.file must be a non-empty path string")
            source = _config_relative(source, config_dir)
            if sources is not None:
                sources.append(source)
            try:
                with open(source, "r", encoding="utf-8") as f:
                    spec["content"] = f.read()
            except OSError as exc:
                raise ConfigError(f"{where}.file: cannot read {source}: {exc}") from None
            except UnicodeDecodeError:
                raise ConfigError(f"{where}.file: {source} is not UTF-8 text") from None
            spec.setdefault("format", "raw")
        try:
            out[name] = {
                key: resolver.resolve(value, f"{where}.{key}", keep_secrets=key == "content")
                for key, value in spec.items()
            }
        except PlaceholderError as exc:
            raise ConfigError(str(exc)) from None
    return out


def _sops_path_lookup(sops_raw: Any):
    from tools.placeholders import PlaceholderError
    from tools.user.sops import parse_sops

    parsed = parse_sops(sops_raw)
    paths = {s.name: s.path for s in parsed.secrets}

    def lookup(name: str) -> str:
        if name in paths:
            return paths[name]
        if parsed.errors:
            raise PlaceholderError(
                f"${{sopsPath:{name}}}: sops config is invalid: {'; '.join(parsed.errors)}"
            )
        raise KeyError(name)

    return lookup


def resolve_config(
    config: Dict[str, Any],
    config_dir: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    sources: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Resolve placeholders across a fully merged config.

    Runs once after every file and ``--config`` path is merged, so a
    per-host ``vars`` value overrides a shared one. ``${sops:...}`` is
    only allowed inside ``templates`` content, where it stays verbatim
    for the render-time pass. Relative ``sopsFile`` and template
    ``source`` paths resolve against ``config_dir``. A ``${NAME}`` that
    is not a var stays literal; the environment is read only through
    ``${env:NAME}``. Template ``file`` paths read are appended to ``sources``.
    """
    from tools.placeholders import PlaceholderError, Resolver

    env = dict(os.environ) if env is None else env
    raw_vars = config.get("vars")
    raw_vars = {} if raw_vars is None else raw_vars
    if not isinstance(raw_vars, dict):
        raise ConfigError(f"vars must be a mapping, got {type(raw_vars).__name__}")

    out: Dict[str, Any] = {}
    try:
        # sops first, without ${sopsPath:}: the paths it defines come from here.
        if "sops" in config:
            sops_resolver = Resolver(raw_vars, env=env)
            out["sops"] = _prepare_sops(sops_resolver.resolve(config["sops"], "sops"), config_dir)
        resolver = Resolver(raw_vars, env=env, sops_path=_sops_path_lookup(out.get("sops")))
        for key, value in config.items():
            if key in ("vars", "sops"):
                continue
            if key == "templates":
                out[key] = _prepare_templates(value, resolver, config_dir, sources)
            else:
                out[key] = resolver.resolve(value, key)
        if raw_vars:
            out["vars"] = resolver.vars()
    except PlaceholderError as exc:
        raise ConfigError(str(exc)) from None
    for section in _PACKAGE_SECTIONS:
        section_config = out.get(section)
        packages = section_config.get("packages") if isinstance(section_config, dict) else None
        if isinstance(packages, dict):
            # A bare key (`ruff:`) installs with defaults, same as `ruff: {}`.
            out[section]["packages"] = {k: {} if v is None else v for k, v in packages.items()}
    return out
