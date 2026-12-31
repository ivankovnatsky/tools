#!/usr/bin/env python3
"""List of markdown task files.

Recursively scans `--root` for `*.md` files and parses multiple task
formats simultaneously. By default it scans `root`, plus `archiveRoot` for
archived tasks, from ~/.config/tools/tasks-cli.json. With neither that nor
`--root`/`$TASKS_ROOT` the command errors out (it never scans cwd). Passing
`--root` restricts scanning to that single directory (add `--archive-root`
to also scan an archive).

- TaskForge inline (Obsidian Tasks): checkbox states `[ /!>x-]` plus emoji
  metadata (➕ created, 🛫 start, ⏳ scheduled, 📅 due, ✅ done, ❌ cancelled,
  priority 🔺⏫🔼🔽⏬, times ⏰ due, 🎯 scheduled, ⏱️ start, 🔁 recurrence,
  `#tag`s, and ` — ` notes separator). Fenced code blocks are skipped.
- TaskNote files: YAML frontmatter with `title`, `status`, optional
  `taskSourceType: taskNotes`, and a free-form markdown body.

Usage:
  tasks [all|pending|completed|done|cancelled]
      [--root PATH] [--archive-root PATH] [--limit N]
      [--format simple|json]

Subcommands select which tasks to show (default `pending`); options follow the
subcommand name. A bare `tasks` (or `tasks` with only options) runs `pending`,
which lists dated tasks first (due, else scheduled, else start), soonest on top.
The listing is titles only; `--format json` adds dates, times and status.

In JSON an open dated task of an Obsidian vault has a `rem` key: the reminder
it should have, with `repeat` in the words `rems --repeat` takes. A rule that
can't be said that way is in `repeatUnsupported`. A task with a date or time that
can't be used, or no title, gets no `rem` and a warning on stderr.
"""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field, asdict
from datetime import date as Date, datetime
from pathlib import Path
from urllib.parse import quote

import click

CONFIG_PATH = Path.home() / ".config/tools/tasks-cli.json"


def load_config() -> dict:
    """The optional config file: root, archiveRoot."""
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise click.UsageError(f"cannot read {CONFIG_PATH}: {exc}")
    if not isinstance(cfg, dict):
        raise click.UsageError(f"{CONFIG_PATH} is not a JSON object")
    return cfg


def resolve_roots(
    root: Path | None,
    archive_root: Path | None,
    include_default_archive: bool = True,
) -> list[Path]:
    """Resolve the list of scan roots.

    Defaults: `root` (active) plus `archiveRoot` (archived), when it exists,
    from the config file. Both should point at a `Tasks` directory so project
    names come out consistently relative to it (e.g. `Finance`,
    `Configs/Laptop`). An explicit `root` restricts scanning to that directory
    alone (no implicit archive); pass `archive_root` to also scan an archive.
    With `include_default_archive=False` the archive default is
    skipped (used by `pending` mode — archived tasks are finished by
    definition); an explicit `archive_root` is still honored.
    """
    if root is None:
        cfg = load_config()
        if not cfg.get("root"):
            raise click.UsageError(
                f"No --root/$TASKS_ROOT given and no root in {CONFIG_PATH}. "
                "Refusing to scan cwd."
            )
        root = Path(cfg["root"]).expanduser()
        if not root.is_dir():
            raise click.UsageError(f"{root} (root in {CONFIG_PATH}) is not a directory")
        if archive_root is None and include_default_archive and cfg.get("archiveRoot"):
            candidate = Path(cfg["archiveRoot"]).expanduser()
            if candidate.is_dir():
                archive_root = candidate

    roots = [root]
    if archive_root is not None:
        r, a = root.resolve(), archive_root.resolve()
        # Skip the archive root if either root contains the other — the
        # containing root's rglob already covers the nested one, and scanning
        # both would emit duplicate tasks.
        if not (a == r or a.is_relative_to(r) or r.is_relative_to(a)):
            roots.append(archive_root)
    return roots


TASK_RE = re.compile(r"^- \[([ x/!>\-])\] (.*)$")
SUBKV_RE = re.compile(r"^  - ([A-Za-z][A-Za-z0-9_]*): (.*)$")

CHECKBOX_STATUS = {
    " ": "todo",
    "/": "in-progress",
    "!": "on-hold",
    ">": "planned",
    "x": "done",
    "-": "cancelled",
}

PENDING_STATUSES = {"todo", "in-progress", "on-hold", "planned"}
COMPLETED_STATUSES = {"done", "cancelled"}
KNOWN_STATUSES = PENDING_STATUSES | COMPLETED_STATUSES

INLINE_DATE_EMOJI = {
    "➕": "createdDate",  # ➕
    "\U0001f6eb": "start",  # 🛫
    "⏳": "scheduled",  # ⏳
    "\U0001f4c5": "due",  # 📅
    "✅": "completedDate",  # ✅
    "❌": "cancelledDate",  # ❌
}

PRIORITY_EMOJI = {
    "\U0001f53a": "highest",  # 🔺
    "⏫": "high",  # ⏫
    "\U0001f53c": "medium",  # 🔼
    "\U0001f53d": "low",  # 🔽
    "⏬": "lowest",  # ⏬
}

INLINE_TIME_EMOJI = {
    "\u23f0": "dueTime",  # ⏰
    "\U0001f3af": "scheduledTime",  # 🎯
    "\u23f1": "startTime",  # ⏱
}

CLOCK = r"([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d(?:\.\d+)?)?(?:\s*([AP])\.?\s?M\b\.?)?(?![\w:+–-])"
CLOCK_RE = re.compile(CLOCK, re.IGNORECASE)
INLINE_TIME_RE = re.compile(
    "(" + "|".join(INLINE_TIME_EMOJI) + r")\ufe0f?\s*(" + CLOCK + ")", re.IGNORECASE
)


def _list_of(item: str) -> str:
    return rf"(?:{item})\b(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?:{item})\b)*"


WEEKDAY = r"(?:mon|tue(?:s)?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?"
# As in Obsidian Tasks, everything after 🔁 is the rule, up to the next metadata.
INLINE_RECURRENCE_RE = re.compile(
    r"🔁\ufe0f?\s*(every(?:day)?\b.*?)\s*(?=["
    + "".join([*INLINE_DATE_EMOJI, *PRIORITY_EMOJI, *INLINE_TIME_EMOJI])
    + r"🔁🆔⛔🏁]|\s#\S|\s\^[\w-]+\s*$|\s—\s|\[\["
    r"|\((?:created|completed|due|cancelled|started|scheduled):|$)",
    re.IGNORECASE,
)
INLINE_DATE_RE = re.compile(
    "("
    + "|".join(re.escape(e) for e in INLINE_DATE_EMOJI)
    + r")\s*(\d{4}-\d{2}-\d{2})(?=\s|$)"
)
INLINE_PRIORITY_RE = re.compile(
    "(" + "|".join(re.escape(e) for e in PRIORITY_EMOJI) + ")"
)
TAG_RE = re.compile(r"(?:^|\s)#([A-Za-z][\w/]*(?:-[\w/]+)*)")
PAREN_BLOCK_RE = re.compile(r"\(([^()]*)\)")
PAREN_KV_RE = re.compile(
    r"^(created|completed|due|cancelled|started|scheduled):\s*(.*)$",
    re.IGNORECASE,
)
DATE_VALUE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ]*")
# Task fields a reminder's title leaves out. ⛔ and 🏁 can also be part of a title.
TITLE_META_RE = re.compile(
    r"\s*🆔\ufe0f?\s*[\w-]+|(?:^|\s)\^[\w-]+$"
    r"|(?<=\S)\s*(?:⛔\ufe0f?\s*[\w-]+(?:\s*,\s*[\w-]+)*|🏁\ufe0f?\s*\w+)"
    r"(?=\s*(?:$|[🆔⛔🏁^—]))"
)
# Still in a title after parsing, one of these is metadata that was not read.
MARKER_RE = re.compile(r"[🛫⏳📅⏰🎯⏱🔁]\ufe0f?\s*\S*")
FENCE_RE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$")
LIST_ITEM_RE = re.compile(r" {0,3}(?:[-*+]|\d{1,9}[.)])(?: |$)")
FM_DELIM = "---"
FM_KEY_RE = re.compile(r"^([A-Za-z][\w-]*):\s*(.*)$")


@dataclass
class Task:
    project: str = ""
    status: str = "todo"
    title: str = ""
    notes: str = ""
    file: str = ""
    line: int = 0
    extra: dict = field(default_factory=dict)
    # Title with its ` — ` notes. Not a dataclass field, so JSON leaves it out.
    full_title = None


@dataclass
class Options:
    all: bool = False
    pending: bool = False
    completed: bool = False
    done: bool = False
    cancelled: bool = False
    limit: int | None = 20


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _clock(text: str) -> str:
    """`text` as 24h HH:MM, or an empty string if it is not a time."""
    m = CLOCK_RE.fullmatch(text)
    if not m:
        return ""
    hour, meridiem = int(m.group(1)), (m.group(3) or "").upper()
    if meridiem and hour <= 12:
        hour = hour % 12 + (12 if meridiem == "P" else 0)
    return f"{hour:02d}:{m.group(2)}"


def parse_inline_meta(text: str) -> tuple[str, dict, list[str]]:
    """Strip TaskForge emoji/tag metadata from a checkbox title.

    Returns (cleaned_text, extras_dict, tags_list).
    """
    extras: dict = {}
    tags: list[str] = []

    def recurrence_sub(m: re.Match) -> str:
        extras.setdefault("recurrence", " ".join(m.group(1).split()))
        return " "

    text = INLINE_RECURRENCE_RE.sub(recurrence_sub, text)

    def tag_sub(m: re.Match) -> str:
        tags.append(m.group(1))
        return " "

    text = TAG_RE.sub(tag_sub, text)

    def time_sub(m: re.Match) -> str:
        extras.setdefault(INLINE_TIME_EMOJI[m.group(1)], _clock(m.group(2)))
        return " "

    text = INLINE_TIME_RE.sub(time_sub, text)

    def pri_sub(m: re.Match) -> str:
        extras["priority"] = PRIORITY_EMOJI[m.group(1)]
        return " "

    text = INLINE_PRIORITY_RE.sub(pri_sub, text)

    def date_sub(m: re.Match) -> str:
        extras.setdefault(INLINE_DATE_EMOJI[m.group(1)], m.group(2))
        return " "

    text = INLINE_DATE_RE.sub(date_sub, text)
    text = re.sub(r"\s+", " ", text).strip()
    return text, extras, tags


def parse_paren_tail(text: str) -> tuple[str, dict]:
    """Strip a legacy `(key: val, key: val)` metadata block from a title.

    Scans `(...)` blocks rightmost-first and strips the first one whose
    contents parse entirely as `key: value` pairs. This lets a trailing
    non-meta paren (e.g. `(note)`) coexist with a meta block earlier in the
    title.
    """
    matches = list(PAREN_BLOCK_RE.finditer(text))
    for m in reversed(matches):
        parts = [p.strip() for p in m.group(1).split(",") if p.strip()]
        if not parts:
            continue
        candidate: dict = {}
        ok = True
        for p in parts:
            kv = PAREN_KV_RE.match(p)
            if not kv:
                ok = False
                break
            candidate[kv.group(1).lower()] = kv.group(2).strip()
        if ok:
            new_text = text[: m.start()] + " " + text[m.end() :]
            new_text = re.sub(r"\s+", " ", new_text).strip()
            return new_text, candidate
    return text, {}


def split_title_notes(text: str) -> tuple[str, str]:
    parts = text.split(" — ", 1)  # ` — ` em-dash separator
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return text.strip(), ""


def parse_frontmatter(lines: list[str]) -> tuple[dict, int]:
    """Parse YAML-ish frontmatter at the top of `lines`.

    Supports scalar values (with optional quotes), flow lists `[a, b]`, and
    block lists (`key:` followed by `  - item` lines). Returns (data, body_start_index).
    Returns ({}, 0) if no frontmatter is present or it never closes.
    """
    if not lines or lines[0].strip() != FM_DELIM:
        return {}, 0
    data: dict = {}
    current_list_key: str | None = None
    i = 1
    while i < len(lines):
        ln = lines[i]
        if ln.strip() == FM_DELIM:
            return data, i + 1
        if current_list_key is not None and ln.startswith("  - "):
            data[current_list_key].append(_strip_quotes(ln[4:].strip()))
            i += 1
            continue
        current_list_key = None
        m = FM_KEY_RE.match(ln)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val == "":
                data[key] = []
                current_list_key = key
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1]
                data[key] = [_strip_quotes(x) for x in inner.split(",") if x.strip()]
            else:
                data[key] = _strip_quotes(val)
        i += 1
    return {}, 0


TASKNOTE_FIELDS = (
    "createdDate",
    "dateCreated",
    "completedDate",
    "cancelledDate",
    "due",
    "dueAt",
    "scheduled",
    "start",
    "priority",
    "project",
    "context",
    "recurrence",
    "taskSourceType",
)


def make_tasknote(
    fm: dict, body_lines: list[str], path: Path, project: str
) -> Task | None:
    status = fm.get("status")
    title = fm.get("title")
    is_tasknote = fm.get("taskSourceType") == "taskNotes" or (
        isinstance(status, str) and status in KNOWN_STATUSES and title
    )
    if not is_tasknote:
        return None
    if not isinstance(title, str) or not title:
        title = path.stem

    extra: dict = {}
    for k in TASKNOTE_FIELDS:
        v = fm.get(k)
        if v:
            extra[k] = v
    tags = fm.get("tags")
    if isinstance(tags, list) and tags:
        extra["tags"] = ",".join(tags)
    elif isinstance(tags, str) and tags:
        extra["tags"] = tags

    body = "\n".join(body_lines).strip()
    notes = " ".join(body.split())

    return Task(
        project=project,
        status=status if str(status) in KNOWN_STATUSES else "todo",
        title=title,
        notes=notes,
        file=str(path),
        line=1,
        extra=extra,
    )


def fenced_lines(lines: list[str]) -> set[int]:
    """Indexes of lines in top-level fenced code blocks.

    A fence inside a list item ends with the item, so it can't hold a
    top-level task and is not tracked. A fence never closed is ignored.
    """
    fenced: set[int] = set()
    lines = [ln.expandtabs(4) for ln in lines]
    item_indent = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        if item_indent and len(line) - len(line.lstrip()) >= item_indent:
            continue
        if m := LIST_ITEM_RE.match(line):
            item_indent = len(m.group().rstrip()) + 1
            continue
        m = FENCE_RE.match(line)
        # Plain text right below an item's text still belongs to the item.
        if m or line.startswith("#") or (i > 1 and not lines[i - 2].strip()):
            item_indent = 0
        if not m:
            continue
        for end in range(i, len(lines)):
            close = FENCE_RE.match(lines[end])
            if close and close[1].startswith(m[1]) and not close[2].strip():
                fenced.update(range(i - 1, end + 1))
                i = end + 1
                break
    return fenced


def parse_file(path: Path, root: Path) -> list[Task]:
    rel = path.relative_to(root)
    project = str(rel.parent) if rel.parent != Path(".") else path.parent.name

    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    tasks: list[Task] = []

    fm, body_start = parse_frontmatter(lines)
    if fm:
        body_lines = lines[body_start:]
        tn = make_tasknote(fm, body_lines, path, project)
        if tn is not None:
            # The TaskNote IS the task; body checkboxes are its sub-checklist
            # and should not surface as their own top-level tasks.
            tasks.append(tn)
            return tasks
        scan_lines = lines[body_start:]
        scan_offset = body_start
    else:
        scan_lines = lines
        scan_offset = 0

    fenced = fenced_lines(scan_lines)
    i = 0
    while i < len(scan_lines):
        line = scan_lines[i]
        m = TASK_RE.match(line)
        if not m or i in fenced:
            i += 1
            continue

        status = CHECKBOX_STATUS.get(m.group(1), "todo")
        raw = m.group(2)

        cleaned, inline_extras, tags = parse_inline_meta(raw)
        cleaned, paren_extras = parse_paren_tail(cleaned)
        title, notes_inline = split_title_notes(cleaned)

        t = Task(
            project=project,
            status=status,
            title=title,
            file=str(path),
            line=scan_offset + i + 1,
        )
        t.full_title = TITLE_META_RE.sub("", cleaned).strip()
        if tags:
            t.extra["tags"] = ",".join(tags)
        # Precedence: inline emoji meta > sub-bullet meta > legacy paren tail.
        # Inline is the canonical TaskForge source; legacy formats only fill
        # gaps inline didn't supply.
        t.extra.update(inline_extras)
        for k, v in paren_extras.items():
            t.extra.setdefault(k, v)

        j = i + 1
        notes_extra: list[str] = []
        while j < len(scan_lines):
            ln = scan_lines[j]
            if not ln.startswith("  "):
                break
            sub = SUBKV_RE.match(ln)
            if sub:
                k, v = sub.group(1), sub.group(2).strip()
                t.extra.setdefault(k, v)
            else:
                stripped = ln.strip().lstrip("- ").strip()
                if stripped:
                    notes_extra.append(stripped)
            j += 1

        explicit_notes = t.extra.pop("notes", "")
        t.notes = " | ".join(
            x for x in [notes_inline, explicit_notes, *notes_extra] if x
        )

        tasks.append(t)
        i = j
    return tasks


def gather(roots: list[Path]) -> list[Task]:
    files: list[tuple[Path, Path]] = []
    for root in roots:
        files.extend(
            (f, root)
            for f in root.rglob("*.md")
            if not any(part.startswith(".") for part in f.relative_to(root).parts)
        )
    files.sort(key=lambda pair: pair[0].stat().st_mtime)
    out: list[Task] = []
    for f, root in files:
        out.extend(parse_file(f, root))
    pending = [t for t in out if t.status in PENDING_STATUSES]
    done = [t for t in out if t.status in COMPLETED_STATUSES]
    other = [t for t in out if t.status not in KNOWN_STATUSES]
    return pending + done + other


WHEN_KEYS = {
    "due": "dueTime",
    "dueAt": "dueTime",
    "scheduled": "scheduledTime",
    "start": "startTime",
    "started": "startTime",
}


def when_fields(t: Task) -> list[tuple[str, str]]:
    """(time key, date with its time as written) of a task, the one to use first."""
    return [
        (time_key, f"{t.extra[key]} {t.extra.get(time_key, '')}".strip())
        for key, time_key in WHEN_KEYS.items()
        if t.extra.get(key)
    ]


def read_when(value: str) -> tuple[str, str]:
    """(date, time) in `value`, no time at a plain midnight.

    A time with an offset becomes local, an unreadable one is returned as written.
    """
    with suppress(ValueError, OverflowError):
        moment = datetime.fromisoformat(value)
        # After a space `15:00-16:00` is a range, not an offset.
        if moment.tzinfo and "T" in value:
            local = moment.astimezone()
            return local.date().isoformat(), f"{local:%H:%M}"
    m = DATE_VALUE_RE.match(value)
    if not m:
        return "", ""
    time = _clock(value[m.end() :]) or value[m.end() :]
    return m.group(1), "" if time == "00:00" else time


def task_when(t: Task) -> tuple[str, str]:
    """(date, time) of a task: due, else scheduled, else start. Empty if unset."""
    whens = (read_when(value) for _, value in when_fields(t))
    return next((when for when in whens if when[0]), ("", ""))


def unused_meta(t: Task) -> str:
    """The first date, time or repeat marker a reminder would lose, if any."""
    fields = when_fields(t)
    for _, value in fields:
        day, time = read_when(value)
        try:
            usable = Date.fromisoformat(day).year >= 1970
        except ValueError:
            usable = False
        if not usable or (time and not _clock(time)):
            return value
    for time_key in INLINE_TIME_EMOJI.values():
        if t.extra.get(time_key) and time_key not in dict(fields):
            return f"{time_key} {t.extra[time_key]}"
    m = MARKER_RE.search(t.full_title or "")
    return m.group() if m else ""


WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
REPEAT_RE = re.compile(
    rf"every\s+(?:(?P<workdays>weekdays?)|(?P<days>{_list_of(WEEKDAY)})"
    r"|(?:(?P<count>\d{1,3}|other)\s+)?(?P<unit>day|week|month|year)s?"
    rf"(?:\s+on\s+(?P<on>{_list_of(WEEKDAY)}))?)",
    re.IGNORECASE,
)


def rem_repeat(rule: str, date: Date) -> str | None:
    """`rule` as a phrase for `rems --repeat`, None if it can't say the same."""
    m = REPEAT_RE.fullmatch(rule.strip())
    if not m:
        return None
    if m["workdays"]:
        return "every weekday" if date.weekday() < 5 else None

    count = (m["count"] or "1").lower()
    n = 2 if count == "other" else int(count)
    unit = (m["unit"] or "week").lower()
    named = re.findall(WEEKDAY, (m["days"] or m["on"] or "").lower())
    days = [d for d in WEEKDAYS if d[:3] in {name[:3] for name in named}]
    if n == 0 or (days and (unit != "week" or WEEKDAYS[date.weekday()] not in days)):
        return None
    # Obsidian moves a day the next month lacks to its last day, a reminder skips it.
    if (unit == "month" and date.day > 28) or (
        unit == "year" and (date.month, date.day) == (2, 29)
    ):
        return None
    phrase = f"every {unit}" if n == 1 else f"every {n} {unit}s"
    return f"{phrase} on {', '.join(days)}" if days else phrase


def make_rem(t: Task, root: Path, vault: Path | None) -> dict | None:
    """The reminder an open dated task under `root` should have."""
    path = Path(t.file)
    if not vault or t.status not in PENDING_STATUSES or not path.is_relative_to(root):
        return None
    rel = path.relative_to(vault).as_posix()
    title = t.title if t.full_title is None else t.full_title
    day, time = task_when(t)
    problem = unused_meta(t) or ("no title" if day and not title else "")
    if problem:
        click.echo(f"no rem: {problem} ({rel}:{t.line})", err=True)
    if problem or not day:
        return None

    link = quote(rel.removesuffix(".md"), safe="")
    rem = {
        "title": title,
        "date": day,
        "time": time or None,
        "notes": f"{rel}\nobsidian://open?vault={quote(vault.name)}&file={link}",
        "repeat": None,
    }
    if rule := t.extra.get("recurrence"):
        rem["repeat"] = rem_repeat(str(rule), Date.fromisoformat(day))
        if rem["repeat"] is None:
            rem["repeatUnsupported"] = rule
    return rem


def to_json(tasks: list[Task], root: Path) -> str:
    """`root` is the active one: open tasks of an archive get no `rem`."""
    vault = next((p for p in (root, *root.parents) if (p / ".obsidian").is_dir()), None)
    out = []
    for t in tasks:
        item = asdict(t)
        if rem := make_rem(t, root, vault):
            item["rem"] = rem
        out.append(item)
    return json.dumps(out, indent=2, ensure_ascii=False)


def sort_pending(tasks: list[Task]) -> list[Task]:
    """Dated tasks first, soonest on top; undated ones keep their order."""
    dated = [t for t in tasks if task_when(t)[0]]
    undated = [t for t in tasks if not task_when(t)[0]]
    return sorted(dated, key=task_when) + undated


def filter_tasks(tasks: list[Task], args) -> list[Task]:
    out = tasks
    if args.pending:
        out = sort_pending([t for t in out if t.status in PENDING_STATUSES])
    elif args.completed:
        out = [t for t in out if t.status in COMPLETED_STATUSES]
    elif args.done:
        out = [t for t in out if t.status == "done"]
    elif args.cancelled:
        out = [t for t in out if t.status == "cancelled"]
    elif not args.all:
        out = [t for t in out if t.status in PENDING_STATUSES]
    if args.limit:
        out = out[: args.limit]
    return out


# A character with its modifiers, or a whole emoji joined by U+200D.
CLUSTER_RE = re.compile(
    r".(?:[\u0300-\u036f\u20e3\ufe0f\U0001f3fb-\U0001f3ff]|\u200d.)*", re.DOTALL
)


def _cluster_width(cluster: str) -> int:
    wide = unicodedata.east_asian_width(cluster[0]) in "WF"
    return 2 if wide or "\ufe0f" in cluster else 1


def _truncate(text: str, width: int) -> str:
    """Cut text to a terminal width, ending it with `..` when it is too long."""
    clusters = CLUSTER_RE.findall(text)
    if sum(map(_cluster_width, clusters)) <= width:
        return text
    out, used = "", 0
    for cluster in clusters:
        used += _cluster_width(cluster)
        if used > width - 2:
            break
        out += cluster
    return out.rstrip() + ".."


def render_simple(tasks: list[Task], totals: dict | None = None) -> str:
    """Titles only, one per line, cut to the terminal width, then a totals line."""
    width = max(20, shutil.get_terminal_size((100, 24)).columns)

    out: list[str] = []
    for t in tasks:
        line = _truncate(t.title, width)
        if t.status in COMPLETED_STATUSES:
            line = f"\033[2m{line}\033[0m"
        out.append(line)
    out.append("")
    if totals:
        out.append(
            f"shown: {len(tasks)}  "
            f"total: {totals['total']} "
            f"(pending: {totals['pending']}, "
            f"done: {totals['done']}, "
            f"cancelled: {totals['cancelled']})"
        )
    else:
        out.append(f"{len(tasks)} tasks")
    return "\n".join(out)


def _execute(
    mode: str,
    root: Path | None,
    archive_root: Path | None,
    limit: int | None,
    output_format: str,
) -> None:
    if limit is None:
        limit = 0 if mode == "all" else 20

    args = Options(
        all=mode == "all",
        pending=mode == "pending",
        completed=mode == "completed",
        done=mode == "done",
        cancelled=mode == "cancelled",
        limit=limit,
    )
    scan_roots = resolve_roots(
        root, archive_root, include_default_archive=mode != "pending"
    )
    scan_roots = [r.resolve() for r in scan_roots]
    all_tasks = gather(scan_roots)
    tasks = filter_tasks(all_tasks, args)
    totals = {
        "total": len(all_tasks),
        "pending": sum(1 for t in all_tasks if t.status in PENDING_STATUSES),
        "done": sum(1 for t in all_tasks if t.status == "done"),
        "cancelled": sum(1 for t in all_tasks if t.status == "cancelled"),
    }
    if output_format == "json":
        click.echo(to_json(tasks, scan_roots[0]))
    else:
        click.echo(render_simple(tasks, totals))


def shared_options(f):
    """Options common to every listing. Live after the subcommand name."""
    f = click.option(
        "--root",
        type=click.Path(path_type=Path, file_okay=False, dir_okay=True),
        envvar="TASKS_ROOT",
        default=None,
        help=(
            "Active-tasks root to scan recursively. Defaults to "
            "root in ~/.config/tools/tasks-cli.json."
        ),
    )(f)
    f = click.option(
        "--archive-root",
        type=click.Path(path_type=Path, file_okay=False, dir_okay=True),
        envvar="TASKS_ARCHIVE_ROOT",
        default=None,
        help=(
            "Archived-tasks root scanned in addition to --root. Defaults to the "
            "config's archiveRoot when it exists; not added when "
            "--root is passed explicitly."
        ),
    )(f)
    f = click.option(
        "--limit",
        type=click.IntRange(min=0),
        default=None,
        metavar="N",
        help="Limit rows. Use 0 for no limit. Defaults to no limit with 'all', otherwise 20.",
    )(f)
    f = click.option(
        "--format",
        "output_format",
        type=click.Choice(["simple", "json"]),
        default="simple",
        show_default=True,
        help="Output format. simple is titles only. json adds dates, times, status and the rest.",
    )(f)
    return f


class DefaultGroup(click.Group):
    """Group that runs the `pending` subcommand when none is given.

    Options live on the subcommands, so a bare invocation (or one with only
    options, e.g. `tasks --format json`) is dispatched to `pending`.
    """

    DEFAULT = "pending"

    def parse_args(self, ctx, args):
        if not args or (args[0].startswith("-") and args[0] not in ("-h", "--help")):
            args = [self.DEFAULT, *args]
        return super().parse_args(ctx, args)


@click.group(
    cls=DefaultGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Listing of markdown task files under a directory. Defaults to 'pending'.",
)
def main():
    pass


@main.command(name="all", help="Show all tasks.")
@shared_options
def cmd_all(root, archive_root, limit, output_format):
    _execute("all", root, archive_root, limit, output_format)


@main.command(name="pending", help="Show pending tasks. This is the default.")
@shared_options
def cmd_pending(root, archive_root, limit, output_format):
    _execute("pending", root, archive_root, limit, output_format)


@main.command(name="completed", help="Show completed tasks (done or cancelled).")
@shared_options
def cmd_completed(root, archive_root, limit, output_format):
    _execute("completed", root, archive_root, limit, output_format)


@main.command(name="done", help="Show done tasks only.")
@shared_options
def cmd_done(root, archive_root, limit, output_format):
    _execute("done", root, archive_root, limit, output_format)


@main.command(name="cancelled", help="Show cancelled tasks only.")
@shared_options
def cmd_cancelled(root, archive_root, limit, output_format):
    _execute("cancelled", root, archive_root, limit, output_format)


if __name__ == "__main__":
    main(prog_name="tasks")
