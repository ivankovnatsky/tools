"""Shared UI automation for Privacy & Security app lists (macOS only).

Accessibility and Full Disk Access share the same pane layout: an outline of
app rows with checkboxes, and +/- buttons below it. Everything here goes
through osascript and the System Settings UI.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PANE_GROUP = (
    "group 1 of scroll area 1 of group 1 of group 3 of splitter group 1 "
    "of group 1 of window 1"
)
PANE_OUTLINE = f"outline 1 of scroll area 1 of {PANE_GROUP}"
PANE_READY_POLLS = 60  # x 0.5s
QUIT_POLLS = 20  # x 0.5s
# Worst-case seconds before the body runs: quit wait plus two waits for the list.
PANE_SETUP = (QUIT_POLLS + 2 * PANE_READY_POLLS) * 0.5
LIST_MISSING = "app list did not appear"
# osascript's error (-25211 or -1719) when the app running it lacks Accessibility.
NO_ASSISTIVE_ACCESS = "not allowed assistive access"
NO_ACCESS_EXIT = 3

# On current macOS the file picker runs in its own process, not as a sheet.
OPEN_PANEL_PROCESS = "com.apple.appkit.xpc.openAndSavePanelService"


def _app_dirs() -> list[Path]:
    home = Path.home()
    return [
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
        home / "Applications",
        home / "Applications" / "Home Manager Apps",
    ]


def parse_app_specs(spec: str) -> dict[str, str | None]:
    """Parse "Name" or "Name=/path" entries into {name: path or None}."""
    apps: dict[str, str | None] = {}
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        name, _, path = item.partition("=")
        apps[name.strip()] = path.strip() or None
    return apps


def resolve_app_path(name: str, path: str | None) -> str | None:
    """Return an existing path for the app: the given one, else NAME.app in the app dirs."""
    candidates = [Path(path)] if path else [d / f"{name}.app" for d in _app_dirs()]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def quit_settings() -> None:
    subprocess.run(
        ["osascript", "-e", 'tell application "System Settings" to quit'],
        capture_output=True,
    )


def calling_app(ps=None) -> str:
    """The .app the parent process chain runs under (the one needing Accessibility)."""
    ps = ps or (
        lambda pid: subprocess.run(
            ["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True
        ).stdout
    )
    pid = os.getppid()
    for _ in range(30):
        ppid, _, comm = ps(pid).strip().partition(" ")
        if ".app/" in comm:
            return comm[: comm.index(".app/")].rsplit("/", 1)[-1]
        if not ppid.isdigit() or int(ppid) <= 1:
            break
        pid = int(ppid)
    return "the terminal or app running this"


def run_in_pane(pane_url: str, body: str, timeout: int = 60 * 2) -> str | None:
    """Open the pane, run body inside `tell process "System Settings"`, quit.

    Returns osascript stdout, or None if the script failed or timed out. Exits
    with NO_ACCESS_EXIT when the calling app lacks Accessibility, since every
    later pane step would fail the same way.
    """
    # The app list is populated asynchronously after the pane opens; a fixed
    # delay is not enough under load (e.g. during nix-darwin activation), so
    # wait for the outline to exist before touching it. A URL opened while the
    # old instance still quits lands on its default pane, so wait for the quit
    # and open the pane once more if the list does not show.
    wait_list = f"""        repeat {PANE_READY_POLLS} times
            if exists ({PANE_OUTLINE}) then exit repeat
            delay 0.5
        end repeat"""
    script = f"""
tell application "System Settings" to quit
repeat {QUIT_POLLS} times
    if not (application "System Settings" is running) then exit repeat
    delay 0.5
end repeat
do shell script "open '{pane_url}'"
tell application "System Events"
    tell process "System Settings"
        set frontmost to true
{wait_list}
        if not (exists ({PANE_OUTLINE})) then
            tell current application to do shell script "open '{pane_url}'"
{wait_list}
        end if
        if not (exists ({PANE_OUTLINE})) then error "{LIST_MISSING}"
        delay 0.5
{body}
    end tell
end tell
"""
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print("  timed out driving System Settings", file=sys.stderr)
        return None
    finally:
        quit_settings()
    if result.returncode != 0:
        err = (result.stderr or "").strip()
        if NO_ASSISTIVE_ACCESS in err or "-25211" in err:
            print(
                f"Give {calling_app()} Accessibility (System Settings > Privacy & "
                "Security > Accessibility), then rerun",
                file=sys.stderr,
            )
            sys.exit(NO_ACCESS_EXIT)
        if LIST_MISSING in err:
            print(
                "  could not read the pane list: it did not appear after two tries",
                file=sys.stderr,
            )
        elif err:
            print(f"  {err}", file=sys.stderr)
        return None
    return result.stdout


def _for_each_checkbox(inner: str) -> str:
    """AppleScript looping over every app checkbox `el` (and its row `r`).

    Each row holds one UI element wrapping the app's checkbox; `entire contents`
    of a row cannot be iterated on macOS 27 (-1700), so address it directly.
    """
    return f"""
        set theOutline to {PANE_OUTLINE}
        repeat with r in (every row of theOutline)
            repeat with el in (every checkbox of UI element 1 of r)
{inner}
            end repeat
        end repeat"""


def _parse_pairs(output: str | None) -> dict[str, str] | None:
    if output is None:
        return None
    pairs: dict[str, str] = {}
    for line in output.strip().splitlines():
        if ":" in line:
            name, value = line.rsplit(":", 1)
            pairs[name.strip()] = value.strip()
    return pairs


def list_apps(pane_url: str) -> list[dict] | None:
    """List {name, enabled} for every app in the pane, or None on UI failure."""
    body = (
        '        set output to ""'
        + _for_each_checkbox(
            '                    set output to output & (name of el) & ":" & (value of el) & linefeed'
        )
        + "\n        return output"
    )
    pairs = _parse_pairs(run_in_pane(pane_url, body))
    if pairs is None:
        return None
    return [{"name": n, "enabled": v == "1"} for n, v in pairs.items()]


def toggle_app(pane_url: str, name: str) -> bool | None:
    """Toggle one app's checkbox. Returns the new state, or None if not found."""
    body = (
        _for_each_checkbox(f'''                    if name of el is "{name}" then
                        click el
                        delay 0.5
                        return value of el as string
                    end if''')
        + '\n        return "not found"'
    )
    out = (run_in_pane(pane_url, body) or "").strip()
    return out == "1" if out in ("0", "1") else None


def _auth_wait(done: str) -> str:
    """AppleScript waiting out the auth prompt after a click (at most 120s).

    The prompt may be a sheet on the System Settings window or a separate
    SecurityAgent window, so wait while either is up. `done` is AppleScript
    that sets `clickDone`; the wait ends as soon as the click took effect, so a
    SecurityAgent window left open never stalls a click that worked.
    """
    return f"""\
        delay 2
        repeat 120 times
{done}
            if clickDone then exit repeat
            delay 1
            set prompting to (count of sheets of window 1) > 0
            if not prompting then
                try
                    tell application "System Events"
                        set prompting to (count of windows of process "SecurityAgent") > 0
                    end tell
                end try
            end if
            if not prompting then exit repeat
        end repeat
        delay 0.5"""


# Labels (AXDescription, title or help) that mark the remove button; button 1
# of the pane group is the add (+) button, so never pick a button by position.
REMOVE_LABELS = ("Remove", "−", "-")


def remove_app(pane_url: str, name: str) -> bool:
    """Select an app's row, click the remove (-) button, confirm the row is gone.

    The button is found by its label, not position. True only when the row is
    no longer listed after the click (and any authentication sheet).
    """
    labels = " or ".join(f'labels contains "{label}"' for label in REMOVE_LABELS)
    wait = _auth_wait(f"""            set clickDone to true
            try
                repeat with r2 in (every row of theOutline)
                    repeat with el2 in (every checkbox of UI element 1 of r2)
                        if name of el2 is "{name}" then set clickDone to false
                    end repeat
                end repeat
            on error
                set clickDone to false
            end try""")
    body = (
        _for_each_checkbox(f'''                    if name of el is "{name}" then
                        select r
                        delay 0.3
                        set removeBtn to missing value
                        set seen to ""
                        repeat with btn in (every button of {PANE_GROUP})
                            set labels to {{}}
                            try
                                set end of labels to (description of btn) as string
                            end try
                            try
                                set end of labels to (name of btn) as string
                            end try
                            try
                                set end of labels to (help of btn) as string
                            end try
                            if {labels} then
                                set removeBtn to contents of btn
                                exit repeat
                            end if
                            set AppleScript's text item delimiters to "/"
                            set seen to seen & "[" & (labels as string) & "] "
                            set AppleScript's text item delimiters to ""
                        end repeat
                        if removeBtn is missing value then return "no remove button: " & seen
                        click removeBtn
{wait}
                        repeat with r2 in (every row of theOutline)
                            repeat with el2 in (every checkbox of UI element 1 of r2)
                                if name of el2 is "{name}" then return "still listed"
                            end repeat
                        end repeat
                        return "removed"
                    end if''')
        + '\n        return "not found"'
    )
    out = (run_in_pane(pane_url, body, timeout=60 * 5) or "").strip()
    if out.startswith("no remove button"):
        seen = out.partition(":")[2].strip() or "none"
        print(
            f"  remove button not found in the pane; nothing clicked (buttons: {seen})",
            file=sys.stderr,
        )
    elif out == "still listed":
        print(f"  {name}: still listed after clicking remove", file=sys.stderr)
    return out == "removed"


def set_listed(pane_url: str, apps: list[str], on: bool = True) -> dict[str, str] | None:
    """Turn listed apps' checkboxes on (or off) in one session.

    Returns {name: status} for apps found in the pane: "enabled" or "already
    enabled" (or the "disabled" forms), "unchanged" when the click did not
    stick (authentication cancelled). None if the UI could not be read.
    """
    if not apps:
        return {}
    want = 1 if on else 0
    verb = "enabled" if on else "disabled"
    checks = " or ".join(f'name of el is "{app}"' for app in apps)
    wait = _auth_wait(f"""            set clickDone to false
            try
                set clickDone to (value of el is {want})
            end try""")
    body = (
        '        set output to ""'
        + _for_each_checkbox(f"""                    if {checks} then
                        set appName to name of el
                        if value of el is not {want} then
                            click el
{wait}
                            if value of el is {want} then
                                set output to output & appName & ":{verb}" & linefeed
                            else
                                set output to output & appName & ":unchanged" & linefeed
                            end if
                        else
                            set output to output & appName & ":already {verb}" & linefeed
                        end if
                    end if""")
        + "\n        return output"
    )
    return _parse_pairs(run_in_pane(pane_url, body, timeout=60 * 5))


def enable_listed(pane_url: str, apps: list[str]) -> dict[str, str] | None:
    return set_listed(pane_url, apps, on=True)


def add_apps(pane_url: str, paths: list[str]) -> None:
    """Add apps in one session: per path click +, authenticate, pick it.

    The picker is driven with keystrokes (Go to Folder, then Return to open),
    since it lives in a separate process. Callers verify the result by
    re-reading the pane.
    """
    if not paths:
        return
    picks = "\n".join(
        f"""        click button 1 of {PANE_GROUP}
        -- Wait for authentication, then for the file picker to take focus
        set opened to false
        repeat 120 times
            delay 1
            if exists (first process whose frontmost is true and name is "{OPEN_PANEL_PROCESS}") then
                set opened to true
                exit repeat
            end if
        end repeat
        if not opened then return "no picker"
        delay 0.5
        keystroke "g" using {{command down, shift down}}
        delay 1
        keystroke "{path}"
        delay 0.5
        keystroke return
        delay 1
        keystroke return
        delay 2
        set frontmost to true"""
        for path in paths
    )
    out = run_in_pane(
        pane_url, picks + '\n        return "done"', timeout=PANE_SETUP + (60 * 2 + 30) * len(paths)
    )
    if out is not None and "no picker" in out:
        print("  file picker did not open (authentication cancelled?)", file=sys.stderr)


def ensure_enabled(
    pane_url: str, label: str, apps: dict[str, str | None], add_missing: bool = False
) -> bool:
    """Enable apps; with add_missing, first add unlisted ones by path.

    Returns True only when every app is listed and enabled. Apps that are not
    listed are reported, not retried: adding needs a person to authenticate, so
    it only runs when explicitly requested (add_missing), never from activation.
    """
    return enable_apps(pane_url, label, apps, add_missing)[0]


def enable_apps(
    pane_url: str, label: str, apps: dict[str, str | None], add_missing: bool = False
) -> tuple[bool, dict[str, bool]]:
    """ensure_enabled, plus {name: enabled} for each app whose outcome is known."""
    names = list(apps)
    found = enable_listed(pane_url, names)
    if found is None:
        print(f"Could not read the {label} list", file=sys.stderr)
        return False, {}

    added: dict[str, str] = {}
    missing = [name for name in names if name not in found]
    if missing and add_missing:
        to_add: dict[str, str] = {}
        for name in missing:
            path = resolve_app_path(name, apps[name])
            if path:
                to_add[name] = path
            else:
                print(f"  {name}: no app found to add (pass NAME=/path)", file=sys.stderr)
        add_apps(pane_url, list(to_add.values()))
        again = enable_listed(pane_url, list(to_add)) or {}
        for name, path in to_add.items():
            if name in again:
                found[name] = again[name]
                added[name] = path
            else:
                print(
                    f"  {name}: not listed after adding {path}; check the {label} "
                    "pane (it may show under another name)",
                    file=sys.stderr,
                )
        missing = [name for name in names if name not in found]

    ok = not missing
    outcome = {name: False for name in missing}
    for name in names:
        if name not in found:
            continue
        status = found[name]
        shown = f"added from {added[name]}, {status}" if name in added else status
        outcome[name] = status in ("enabled", "already enabled")
        if outcome[name]:
            print(f"  {name}: {shown}")
        else:
            print(f"  {name}: {shown} (not enabled)", file=sys.stderr)
            ok = False
    for name in missing:
        hint = "" if add_missing else " (run with --add-missing to add it)"
        print(f"  {name}: not in {label} list{hint}", file=sys.stderr)
    return ok, outcome


def ensure_disabled(
    pane_url: str, label: str, names: list[str]
) -> tuple[bool, dict[str, bool]]:
    """Turn listed apps off; apps not in the pane already have no grant.

    Returns (True when the pane could be read and every listed one is off,
    {name: off} for each app whose outcome is known).
    """
    if not names:
        return True, {}
    found = set_listed(pane_url, names, on=False)
    if found is None:
        print(f"Could not read the {label} list", file=sys.stderr)
        return False, {}
    ok = True
    outcome = {}
    for name in names:
        status = found.get(name)
        outcome[name] = status is None or status in ("disabled", "already disabled")
        if status is None:
            continue
        if outcome[name]:
            print(f"  {name}: {status}")
        else:
            print(f"  {name}: {status} (still enabled)", file=sys.stderr)
            ok = False
    return ok, outcome


def print_list(items: list[dict] | None, label: str, as_json: bool) -> bool:
    """Print a pane's rows (or {"items": [...]} as JSON); False when unreadable."""
    if items is None:
        print(f"Could not read the {label} list", file=sys.stderr)
        return False
    if as_json:
        import json

        print(json.dumps({"items": items}))
    elif not items:
        print(f"No {label} items found")
    else:
        for item in items:
            status = "enabled" if item["enabled"] else "disabled"
            print(f"  {item['name']}: {status}")
    return True


NO_STATE_SET = "Error: set needs the state file; with --no-state use enable and revoke"


def partial_state(
    previous: list[str], gone: dict[str, bool], enabled: dict[str, bool]
) -> list[str]:
    """Apps still granted by us after a sync that partly failed.

    Keeps previously managed apps unless known to be off or gone, and adds the
    ones turned on. Apps that failed to turn on are left out, so the state
    differs from the list and the next run retries.
    """
    kept = {a for a in previous if not gone.get(a) and enabled.get(a) is not False}
    return sorted(kept | {a for a, on in enabled.items() if on})
