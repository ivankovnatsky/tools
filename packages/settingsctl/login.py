"""Login: List, add, or remove login items (macOS only)."""

from __future__ import annotations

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


def login_list_status() -> tuple[bool, list[str]]:
    """Returns (ok, items). ok is False if osascript itself failed."""
    script = 'tell application "System Events" to get the name of every login item'
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        return False, []
    names = result.stdout.strip()
    if not names:
        return True, []
    return True, [n.strip() for n in names.split(",")]


def _app_name(entry: str) -> str:
    """Login item name: the bundle name for a path, else the entry itself."""
    return Path(entry).stem if "/" in entry else entry


def _app_path(entry: str) -> str:
    """Accept a full .app path (e.g. ~/Applications/Home Manager Apps/X.app)
    or a bare name resolved under /Applications."""
    return entry if "/" in entry else f"/Applications/{entry}.app"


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


def login_remove(item_name: str) -> bool:
    result = _osascript_argv(
        'tell application "System Events" to delete login item (item 1 of argv)',
        item_name,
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
    kept = [a for a in managed if _app_name(a) not in removed]
    if kept != managed:
        write_list_state(STATE, kept)


def register(cli):
    @cli.command()
    @click.argument("action", type=click.Choice(["list", "add", "remove", "set"]))
    @click.argument("apps", required=False)
    def login(action, apps):
        """List, add, remove, or set login items (macOS only)

        APPS is a single app name or comma-separated list (e.g. "Amethyst,Hammerspoon,Mac Mouse Fix").

        The "set" action declaratively syncs login items to the provided list:
        items previously managed by us but no longer in the list are removed.
        """
        if not is_macos():
            print("Login items are only supported on macOS.", file=sys.stderr)
            sys.exit(1)

        if action == "list":
            ok, items = login_list_status()
            if not ok:
                print("Could not read login items", file=sys.stderr)
                sys.exit(1)
            if not items:
                print("No login items found.")
            else:
                for item in items:
                    print(item)
            return

        app_list = [a.strip() for a in apps.split(",")] if apps else []

        if action == "add":
            if not app_list:
                print("Error: specify app name(s) to add", file=sys.stderr)
                sys.exit(1)
            if list_state_matches(STATE, app_list):
                print("Skipping login add (already configured)")
                return
            ok = True
            for app in app_list:
                read, existing = login_list_status()
                if not read:
                    print("Could not read login items", file=sys.stderr)
                    sys.exit(1)
                if _app_name(app) in existing:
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
                read, existing = login_list_status()
                if not read:
                    _forget_removed(removed)
                    print("Could not read login items", file=sys.stderr)
                    sys.exit(1)
                if app not in existing:
                    print(f"Not a login item: {app}")
                    removed.add(app)
                    continue
                if login_remove(app):
                    print(f"Removed login item: {app}")
                    removed.add(app)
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
