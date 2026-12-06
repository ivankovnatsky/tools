"""Login: List, add, or remove login items (macOS only)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import click

from common import (
    is_macos,
    list_state,
    list_state_matches,
    quit_app,
    write_list_state,
)


STATE = "login-items"


_ITEMS_SCRIPT = """
tell application "System Events"
  set out to ""
  repeat with li in login items
    set p to ""
    try
      set p to path of li
    end try
    if p is missing value then set p to ""
    set out to out & (name of li) & tab & p & linefeed
  end repeat
end tell
return out
"""


def login_items_status() -> tuple[bool, list[dict]]:
    """Returns (ok, [{"name", "path"}]); path is None when System Events has none."""
    result = subprocess.run(["osascript", "-e", _ITEMS_SCRIPT], capture_output=True, text=True)
    if result.returncode != 0:
        return False, []
    items = []
    for line in result.stdout.splitlines():
        name, _, path = line.partition("\t")
        if name.strip():
            items.append({"name": name.strip(), "path": path.strip() or None})
    return True, items


def login_list_status() -> tuple[bool, list[str]]:
    """Returns (ok, names). ok is False if osascript itself failed."""
    ok, items = login_items_status()
    return ok, [i["name"] for i in items]


def _norm(path: str) -> str:
    """Compare paths resolved: System Events may list an app behind a symlinked folder
    (e.g. ~/Applications/Home Manager Apps into /nix/store) by either path."""
    return os.path.realpath(os.path.expanduser(path))


def _split(apps: str) -> list[str]:
    """APPS as entries: one path (starting with / or ~) is never split, since paths may
    hold commas; anything else is a comma-separated list."""
    if apps.startswith(("/", "~")):
        return [apps.strip()]
    return [a.strip() for a in apps.split(",")]


def _listed(entry: str) -> bool | None:
    """Whether entry is a login item: by path for a path, else by name. None if unreadable."""
    if "/" in entry:
        ok, items = login_items_status()
        return any(i["path"] and _norm(i["path"]) == _norm(entry) for i in items) if ok else None
    ok, names = login_list_status()
    return entry in names if ok else None


def _app_name(entry: str) -> str:
    """Login item name: the bundle name for a path, else the entry itself."""
    return Path(entry).stem if "/" in entry else entry


def _app_path(entry: str) -> str:
    """Accept a full .app path (e.g. ~/Applications/Home Manager Apps/X.app)
    or a bare name resolved under /Applications."""
    return os.path.expanduser(entry) if "/" in entry else f"/Applications/{entry}.app"


def _osascript_argv(statement: str, arg: str) -> subprocess.CompletedProcess:
    """Run statement with arg as `item 1 of argv`, so arg needs no quoting."""
    return subprocess.run(
        ["osascript", "-e", "on run argv", "-e", statement, "-e", "end run", "--", arg],
        capture_output=True,
        text=True,
    )


def login_add(entry: str) -> bool:
    app_path = _app_path(entry)
    if not Path(app_path).exists():
        print(f"Error: {app_path} does not exist", file=sys.stderr)
        return False
    result = _osascript_argv(
        'tell application "System Events" to make login item at end '
        "with properties {path:(item 1 of argv), hidden:false}",
        app_path,
    )
    if result.returncode != 0:
        print(f"Error adding login item: {result.stderr.strip()}", file=sys.stderr)
        return False
    return True


_DELETE_AT_PATH = (
    'tell application "System Events" to delete (every login item whose path is (item 1 of argv))'
)


def _items_at(entry: str) -> list[dict] | None:
    """Items at path entry (paths exactly as System Events lists them); None if unreadable."""
    ok, items = login_items_status()
    if not ok:
        return None
    want = _norm(entry)
    return [i for i in items if i["path"] and _norm(i["path"]) == want]


def _paths_at(entry: str) -> list[str] | None:
    items = _items_at(entry)
    return None if items is None else [i["path"] for i in items]


def _remove_path(entry: str) -> bool:
    """Delete every item at entry, then check none is left."""
    paths = _paths_at(entry)
    if paths is None:
        print("Error: could not read login items", file=sys.stderr)
        return False
    for path in dict.fromkeys(paths):
        result = _osascript_argv(_DELETE_AT_PATH, path)
        if result.returncode != 0:
            print(f"Error removing login item: {result.stderr.strip()}", file=sys.stderr)
            return False
    left = _paths_at(entry)
    if left is None or left:
        print(f"Error: a login item is still at {entry}", file=sys.stderr)
        return False
    return True


def login_remove(entry: str) -> bool:
    """Remove the login item named entry, or every one at entry when it is a path."""
    if "/" in entry:
        return _remove_path(entry)
    result = _osascript_argv(
        'tell application "System Events" to delete login item (item 1 of argv)', entry
    )
    if result.returncode != 0:
        print(f"Error removing login item: {result.stderr.strip()}", file=sys.stderr)
        return False
    return True


def login_set(target_apps: list[str]) -> bool:
    """Sync login items to exactly target_apps (declarative).

    Diffs against the actual current login items every run, so items
    added outside our management (e.g. by an app's own installer) are
    removed too, not just ones we previously added ourselves.
    """
    ok_list, current_list = login_list_status()
    if not ok_list:
        print(
            "Error: could not read current login items, skipping login set",
            file=sys.stderr,
        )
        return False

    current = set(current_list)
    target = {_app_name(a) for a in target_apps}

    to_remove = current - target
    to_add = [a for a in target_apps if _app_name(a) not in current]

    if not to_remove and not to_add:
        print("Skipping login set (already configured)")
        return True

    ok = True
    for app in sorted(to_remove):
        if login_remove(app):
            print(f"Removed login item: {app}")
            if quit_app(app):
                print(f"Quit running app: {app}")
        else:
            ok = False
    failed_adds = set()
    for app in sorted(to_add):
        if login_add(app):
            print(f"Added login item: {_app_name(app)}")
        else:
            ok = False
            failed_adds.add(app)
    write_list_state(STATE, [a for a in target_apps if a not in failed_adds])
    return ok


def _forget_removed(removed: set[str]) -> None:
    """Drop removed login items from the state file so a later add redoes them."""
    managed = list_state(STATE)
    names = {r for r in removed if "/" not in r}
    kept = [a for a in managed if a not in removed and _app_name(a) not in names]
    if kept != managed:
        write_list_state(STATE, kept)


def register(cli):
    @cli.command()
    @click.argument("action", type=click.Choice(["list", "add", "remove", "set"]))
    @click.argument("apps", required=False)
    @click.option("--json", "as_json", is_flag=True, help="list: names and paths as JSON")
    def login(action, apps, as_json):
        """List, add, remove, or set login items (macOS only)

        APPS is a single app name or comma-separated list (e.g. "Amethyst,Hammerspoon,Mac Mouse Fix").
        APPS starting with / or ~ is one app path, never split (paths may hold commas).
        An entry with a "/" is an app path: add skips it only when an item has that
        path, and remove deletes every item at that path (failing when there is none).

        The "set" action declaratively syncs login items to the provided list:
        items previously managed by us but no longer in the list are removed.
        """
        if not is_macos():
            print("Login items are only supported on macOS.", file=sys.stderr)
            sys.exit(1)

        if action == "list":
            ok, items = login_items_status() if as_json else login_list_status()
            if not ok:
                print("Could not read login items", file=sys.stderr)
                sys.exit(1)
            if as_json:
                print(json.dumps({"items": items}))
            elif not items:
                print("No login items found.")
            else:
                for item in items:
                    print(item)
            return

        app_list = _split(apps) if apps else []

        if action == "add":
            if not app_list:
                print("Error: specify app name(s) to add", file=sys.stderr)
                sys.exit(1)
            if list_state_matches(STATE, app_list):
                print("Skipping login add (already configured)")
                return
            ok = True
            for app in app_list:
                listed = _listed(app)
                if listed is None:
                    print("Could not read login items", file=sys.stderr)
                    sys.exit(1)
                if listed:
                    print(f"Already a login item: {app}")
                    continue
                if login_add(app):
                    print(f"Added login item: {app}")
                else:
                    ok = False
            if not ok:
                sys.exit(1)
            write_list_state(STATE, app_list)
            return

        if action == "remove":
            if not app_list:
                print("Error: specify app name(s) to remove", file=sys.stderr)
                sys.exit(1)
            ok = True
            removed = set()
            for app in app_list:
                listed = _listed(app)
                if listed is None:
                    _forget_removed(removed)
                    print("Could not read login items", file=sys.stderr)
                    sys.exit(1)
                if not listed and "/" in app:
                    print(f"Error: no login item at {app}", file=sys.stderr)
                    ok = False
                    continue
                if not listed:
                    print(f"Not a login item: {app}")
                    removed.add(app)
                    continue
                at = _items_at(app) if "/" in app else []
                if login_remove(app):
                    print(f"Removed login item: {app}")
                    removed.add(app)
                    removed.update(i["name"] for i in at or [])
                else:
                    ok = False
            _forget_removed(removed)
            if not ok:
                sys.exit(1)
            return

        if action == "set":
            if apps is None:
                print(
                    "Error: specify app list (use empty string for none)",
                    file=sys.stderr,
                )
                sys.exit(1)
            if not login_set(app_list):
                sys.exit(1)
            return
