"""Default nix-config path.

Used by the CLI to resolve a config path when the user invokes `rebuild`
without an explicit argument, regardless of the current working directory.
Set by $REBUILD_CONFIG_PATH, else "configPath" in ~/.config/rebuild/config.json;
`~` is expanded.
"""

import json
import os
import socket
from pathlib import Path

CONFIG_PATH = Path.home() / ".config/rebuild/config.json"


def current_hostname():
    return socket.gethostname().removesuffix(".local")


def resolve_config_path():
    """Return nix-config path for the current host, or exit."""
    path = os.environ.get("REBUILD_CONFIG_PATH")
    if not path:
        try:
            path = json.loads(CONFIG_PATH.read_text()).get("configPath")
        except FileNotFoundError:
            path = None
        except (OSError, ValueError, AttributeError) as exc:
            raise SystemExit(f"cannot read {CONFIG_PATH}: {exc}")
    if not path:
        raise SystemExit(
            f"no config path: pass it, set $REBUILD_CONFIG_PATH or {CONFIG_PATH}"
        )
    return os.path.expanduser(path)
