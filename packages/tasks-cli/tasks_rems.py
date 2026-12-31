"""Copy open dated tasks to Apple Reminders (`tasks rems`).

The Markdown files are the source of truth and are never written. A rem is
ours when its body starts with a path in the tasks folder and links to this vault;
it is matched to its task by name.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from urllib.parse import quote, unquote

import click

READ_JS = """
const pad = n => String(n).padStart(2, "0");
const iso = d => d && `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
JSON.stringify(Application("Reminders").defaultList().reminders().map(r => {
  const d = r.dueDate(), done = r.completionDate();
  const time = d ? `${pad(d.getHours())}:${pad(d.getMinutes())}` : "";
  return {id: r.id(), name: r.name(), body: r.body() || "", completed: r.completed(),
    date: iso(d) || "", time: time === "00:00" ? "" : time, done: iso(done) || ""};
}))
"""

WRITE_JS = """
function run(argv) {
  const R = Application("Reminders");
  for (const c of JSON.parse(argv[0])) {
    if (c.op === "delete") { R.delete(R.reminders.byId(c.id)); continue; }
    const [y, m, d] = c.date.split("-").map(Number);
    const [hh, mm] = (c.time || "00:00").split(":").map(Number);
    const when = new Date(y, m - 1, d, hh, mm);
    const dates = c.time ? {dueDate: when, remindMeDate: when} : {alldayDueDate: when};
    if (c.op === "add") {
      R.defaultList().reminders.push(R.Reminder({name: c.name, body: c.body, ...dates}));
      continue;
    }
    const r = R.reminders.byId(c.id);
    r.name = c.name;
    r.body = c.body;
    for (const k in dates) r[k] = dates[k];
  }
}
"""


def osascript(script: str, *args: str) -> str:
    cmd = ["osascript", "-l", "JavaScript", "-e", script, *args]
    try:
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(f"cannot reach Reminders: {exc}")


LINK_RE = re.compile(r"obsidian://open\?vault=([^&\s]*)&file=\S*")


def rem_body(path: str, vault: str) -> str:
    link = quote(path.removesuffix(".md"), safe="")
    return f"{path}\nobsidian://open?vault={quote(vault)}&file={link}"


def plan(tasks: list[dict], rems: list[dict], prefix: str, vault: str):
    """Return (changes, deletions, lines to handle by hand)."""
    changes, deletions, todo = [], [], []
    unfinished = [t for t in tasks if t["status"] not in ("done", "cancelled")]
    open_tasks = [t for t in unfinished if t["date"]]
    undated = {t["name"] for t in unfinished if not t["date"]}
    pending = {(t["name"], t["date"]) for t in open_tasks}
    finished = [t for t in tasks if t["status"] in ("done", "cancelled")]
    closed = {(t["name"], t["date"]) for t in finished}
    # The past dates of a repeating task, whose next one is open.
    past = {(t["name"], t["date"]) for t in finished if t["repeats"]}

    names = Counter(t["name"] for t in open_tasks)
    for name in (n for n, count in names.items() if count > 1):
        todo.append(f"several open tasks with one name, skipped: {name}")
    by_name = {t["name"]: t for t in open_tasks if names[t["name"]] == 1}

    ours, manual, own_text = [], [], {}
    for r in rems:
        path, _, rest = r["body"].partition("\n")
        link = LINK_RE.match(rest)
        copied = link and f"{path}\n{link[0]}" == rem_body(path, unquote(link[1]))
        this_vault = link and unquote(link[1]) == vault
        if copied and this_vault and path.startswith(prefix):
            ours.append(r)
            own_text[r["id"]] = rest[link.end() :]
        elif copied or (link and not this_vault):
            todo.append(f"rem of another vault, left alone: {r['name']}")
        else:
            manual.append(r)

    ticked = set()
    for r in (r for r in ours if r["completed"]):
        task = by_name.get(r["name"])
        key = (r["name"], r["date"])
        if names[r["name"]]:
            finished_one = key in past and task and task["repeats"]
        else:
            finished_one = key in closed and r["name"] not in undated
        if finished_one and key not in pending and own_text[r["id"]].strip():
            todo.append(
                "done in the vault, but has your own text, move it to the notes "
                f"and delete the rem in the app: {r['name']}"
            )
        elif finished_one and key not in pending:
            deletions.append({"op": "delete", "id": r["id"], "name": r["name"]})
        elif key in pending:
            ticked.add(r["name"])
            repeat = ", then add its next line" if task and task["repeats"] else ""
            where = f" ({task['where']})" if task else ""
            todo.append(
                f"ticked {r['done']}, mark done in the vault{repeat}: {r['name']}{where}"
            )
        else:
            if names[r["name"]]:
                ticked.add(r["name"])
            todo.append(f"ticked {r['done']}, no task with its date: {r['name']}")

    live, twice = {}, set()
    for r in (r for r in ours if not r["completed"]):
        if r["name"] in live:
            twice.add(r["name"])
            todo.append(f"rem exists twice, skipped: {r['name']}")
        elif names[r["name"]]:
            live[r["name"]] = r
        else:
            todo.append(
                f"open rem without a dated open task (renamed or done?): {r['name']}"
            )

    manual_open = set()
    for r in manual:
        key = (r["name"], r["date"])
        if not r["completed"]:
            manual_open.add(r["name"])
            todo.append(f"rem made by hand, open, add to the vault: {r['name']}")
        elif key in pending:
            manual_open.add(r["name"])
            todo.append(f"ticked {r['done']}, mark done in the vault: {r['name']}")
        elif key in closed:
            todo.append(f"rem made by hand, done in the vault too: {r['name']}")
        else:
            todo.append(
                f"rem made by hand, ticked {r['done']}, add to the vault: {r['name']}"
            )

    for name, t in by_name.items():
        if name in ticked or name in manual_open or name in twice:
            continue
        rem = live.get(name)
        if rem is None:
            changes.append({"op": "add", **t})
        elif rem["time"] and not t["time"]:
            # Setting an all-day date may leave the old timed alert in place.
            todo.append(f"task has no time now, remove it in the app: {name}")
        else:
            # Text the user added after the link stays.
            new = {**t, "body": t["body"] + own_text[rem["id"]]}
            if any(rem[k] != new[k] for k in ("date", "time", "body")):
                old = f"{rem['date']} {rem['time']}".strip()
                changes.append({"op": "update", "id": rem["id"], "old": old, **new})
    return changes, deletions, todo


def show(changes: list[dict], deletions: list[dict], todo: list[str]) -> None:
    for c in changes:
        when = f"{c['date']} {c['time']}".strip()
        was = f" (rem has {c['old'] or 'no date'})" if c["op"] == "update" else ""
        click.echo(f"{c['op']}: {when} {c['name']}{was}")
    for d in deletions:
        click.echo(f"done in the vault, rem can go: {d['name']}")
    for line in todo:
        click.echo(f"by hand: {line}")


def sync(read_tasks, prefix: str, vault: str, apply: bool, delete_done: bool) -> bool:
    """Show the differences, make the requested ones. False if any are left."""

    def current():
        return plan(read_tasks(), json.loads(osascript(READ_JS)), prefix, vault)

    changes, deletions, todo = current()
    show(changes, deletions, todo)
    batch = (changes if apply else []) + (deletions if delete_done else [])
    if batch:
        osascript(WRITE_JS, json.dumps(batch, ensure_ascii=False))
        click.echo("--- after")
        changes, deletions, todo = current()
        show(changes, deletions, todo)
    click.echo(
        f"{len(changes)} to copy, {len(deletions)} to delete, {len(todo)} by hand"
    )
    return not ((apply and changes) or (delete_done and deletions))
