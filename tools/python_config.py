"""Loads `.py` config files: run the file, take its `config`, accept only plain data."""

import contextlib
import datetime
import importlib
import os
import sys
import traceback
from importlib.machinery import FileFinder, ModuleSpec, SourceFileLoader
from importlib.util import module_from_spec
from types import FunctionType
from typing import Any, Optional

from tools.config import PYTHON_LIB as LIB
from tools.config import ConfigError

_CONFIG_MODULE = "__tools_config__"
_MISSING = object()

_SCALARS = (
    str,
    int,
    float,
    bool,
    type(None),
    bytes,
    datetime.date,
    datetime.datetime,
    datetime.time,
)


class _SourceLoader(SourceFileLoader):
    """Compiles the source every time: a cached .pyc can be older than its source."""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _LibFinder:
    """Finds the modules under `lib`, before any other finder."""

    @staticmethod
    def find_spec(fullname, path=None, target=None):
        if not fullname.startswith(f"{LIB}.") or path is None:
            return None
        for directory in path:
            if spec := FileFinder(directory, (_SourceLoader, [".py"])).find_spec(fullname):
                return spec
        raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)


def load(path: str, config_dir: str) -> Any:
    """The `config` value of ``path``, or what it returns when it is a function."""
    lib_dir = os.path.join(os.path.abspath(config_dir), LIB)
    with open(path, "rb") as f:
        source = f.read()
    try:
        with _config_modules(path, lib_dir) as module:
            exec(compile(source, path, "exec", dont_inherit=True), module.__dict__)
            value = module.__dict__.get("config", _MISSING)
            if type(value) is FunctionType:
                value = value()
            error = "must define `config`" if value is _MISSING else _plain_error(value, "config")
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        raise ConfigError(_describe(exc, path, lib_dir)) from None
    if error:
        raise ConfigError(f"{path}: {error}")
    return value


@contextlib.contextmanager
def _config_modules(path: str, lib_dir: str):
    """The module to run ``path`` in, with `lib` importable; both are gone afterwards.

    sys.path is never touched, so no config module can stand in for a stdlib or
    tools one."""
    saved = _pop_config_modules()
    write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    importlib.invalidate_caches()
    lib = ModuleSpec(LIB, None, is_package=True)
    lib.submodule_search_locations.append(lib_dir)
    sys.modules[LIB] = module_from_spec(lib)
    module = module_from_spec(ModuleSpec(_CONFIG_MODULE, None))
    module.__file__ = os.path.abspath(path)
    sys.modules[_CONFIG_MODULE] = module
    sys.meta_path.insert(0, _LibFinder)
    try:
        # `tools dump` prints the config on stdout.
        with contextlib.redirect_stdout(sys.stderr):
            yield module
    finally:
        sys.meta_path.remove(_LibFinder)
        sys.dont_write_bytecode = write_bytecode
        _pop_config_modules()
        sys.modules.update(saved)


def _pop_config_modules() -> dict:
    names = [n for n in sys.modules if n.split(".")[0] in (LIB, _CONFIG_MODULE)]
    return {n: sys.modules.pop(n) for n in names}


def _describe(exc: BaseException, path: str, lib_dir: str) -> str:
    """`file:line: Error: message`, with the line in ``path`` and the one in `lib` it led to."""
    places = [
        f"{frame.filename}:{frame.lineno}"
        for frame in traceback.extract_tb(exc.__traceback__)
        if frame.filename == path or frame.filename.startswith(lib_dir + os.sep)
    ]
    try:
        message = str(exc)
    except Exception:
        message = ""
    if isinstance(exc, SyntaxError) and exc.filename:
        places.append(f"{exc.filename}:{exc.lineno}")
        message = exc.msg
    where = " -> ".join(dict.fromkeys(places[:1] + places[-1:])) or path
    return f"{where}: {type(exc).__name__}" + (f": {message}" if message else "")


def _plain_error(value: Any, where: str) -> Optional[str]:
    """Why ``value`` is not data a YAML or TOML file could hold; None when it is."""
    # Exact types: a subclass (defaultdict, enum) can compare or serialize differently.
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                return f"{where}: key {key!r} must be a str, got {type(key).__name__}"
            if error := _plain_error(item, f"{where}.{key}"):
                return error
    elif type(value) is list:
        for index, item in enumerate(value):
            if error := _plain_error(item, f"{where}[{index}]"):
                return error
    elif type(value) not in _SCALARS:
        hint = " (use a list)" if isinstance(value, (tuple, set, frozenset)) else ""
        return f"{where}: {type(value).__name__} is not plain config data{hint}"
    return None
