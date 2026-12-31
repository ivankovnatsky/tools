#!/usr/bin/env python3
"""Table view of markdown task files.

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

`tasks rems` compares open dated tasks with Apple Reminders (macOS only);
`--apply` copies them there, `--delete-done` removes ticked, finished ones.
"""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
from dataclasses import dataclass, field, asdict
from datetime import date as Date
from pathlib import Path

import click

import tasks_rems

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

CLOCK = r"([01]?\d|2[0-3]):([0-5]\d)(?:\s*([AP])M\b)?(?![\w:–-])"
CLOCK_RE = re.compile(CLOCK, re.IGNORECASE)
INLINE_TIME_RE = re.compile(
    "(" + "|".join(INLINE_TIME_EMOJI) + r")\ufe0f?\s*(" + CLOCK + ")", re.IGNORECASE
)


def _list_of(item: str) -> str:
    return rf"(?:{item})\b(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?:{item})\b)*"


WEEKDAY = r"(?:mon|tue(?:s)?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?"
MONTH = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
NTH = rf"(?:the\s+)?(?:\d+(?:st|nd|rd|th)(?:\s+last)?|last)(?:\s+(?:{WEEKDAY}|day)\b)?"
# The rules Obsidian Tasks accepts, e.g. `every 2 weeks on Sunday when done`.
INLINE_RECURRENCE_RE = re.compile(
    r"🔁\ufe0f?\s*(every\s+(?:(?:\d+|other)\s+)?"
    rf"(?:(?:weekday|day|week|month|year)s?\b|{_list_of(WEEKDAY + '|' + MONTH)})"
    rf"(?:\s+(?:on|in)\s+{_list_of(NTH + '|' + WEEKDAY + '|' + MONTH)})*"
    r"(?:\s+when\s+done\b)?)",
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
TASK_ID_RE = re.compile(r"\s*(?:🆔|⛔)\ufe0f?\s*[\w-]+(?:\s*,\s*[\w-]+)*")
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
    full_title = ""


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
    """The time `text` starts with as 24h HH:MM, or an empty string."""
    m = CLOCK_RE.match(text)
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

    def tag_sub(m: re.Match) -> str:
        tags.append(m.group(1))
        return " "

    text = TAG_RE.sub(tag_sub, text)

    def recurrence_sub(m: re.Match) -> str:
        extras.setdefault("recurrence", " ".join(m.group(1).split()))
        return " "

    text = INLINE_RECURRENCE_RE.sub(recurrence_sub, text)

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
        t.full_title = TASK_ID_RE.sub("", cleaned).strip()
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


def task_when(t: Task) -> tuple[str, str]:
    """(date, time) of a task: due, else scheduled, else start. Empty if unset."""
    for key, time_key in (
        ("due", "dueTime"),
        ("dueAt", "dueTime"),
        ("scheduled", "scheduledTime"),
        ("start", "startTime"),
        ("started", "startTime"),
    ):
        value = str(t.extra.get(key, ""))
        if m := DATE_VALUE_RE.match(value):
            time = _clock(value[m.end() :]) or _clock(t.extra.get(time_key, ""))
            return m.group(1), time
    return "", ""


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


def _show_status_column(tasks: list[Task]) -> bool:
    return any(t.status != "todo" for t in tasks)


def _status_cell(t: Task) -> str:
    return "" if t.status == "todo" else t.status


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


def render_simple(
    tasks: list[Task], totals: dict | None = None, show_dates: bool = False
) -> str:
    """Bare list of titles, one per line, truncated to terminal width.

    A `status  ` prefix is prepended only when some task is not plain `todo`,
    and a date column only with `show_dates` and when some task has a date.
    No header or separator — the trailing totals line summarizes the set.
    """
    show_status = _show_status_column(tasks)
    sep = "  "
    status_width = (
        max((len(_status_cell(t)) for t in tasks), default=0) if show_status else 0
    )
    prefix_width = status_width + len(sep) if show_status else 0
    dates = [" ".join(task_when(t)).strip() if show_dates else "" for t in tasks]
    date_width = max(map(len, dates), default=0)
    term_width = shutil.get_terminal_size((100, 24)).columns
    if prefix_width + date_width + len(sep) + 20 > term_width:
        date_width = 0
    if date_width:
        prefix_width += date_width + len(sep)
    title_width = max(20, term_width - prefix_width)

    out: list[str] = []
    for t, date in zip(tasks, dates):
        prefix = _status_cell(t).ljust(status_width) + sep if show_status else ""
        if date_width:
            prefix += date.ljust(date_width) + sep
        line = (prefix + _truncate(t.title, title_width)).rstrip()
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
    all_tasks = gather([r.resolve() for r in scan_roots])
    tasks = filter_tasks(all_tasks, args)
    totals = {
        "total": len(all_tasks),
        "pending": sum(1 for t in all_tasks if t.status in PENDING_STATUSES),
        "done": sum(1 for t in all_tasks if t.status == "done"),
        "cancelled": sum(1 for t in all_tasks if t.status == "cancelled"),
    }
    if output_format == "json":
        click.echo(json.dumps([asdict(t) for t in tasks], indent=2, ensure_ascii=False))
    else:
        click.echo(render_simple(tasks, totals, show_dates=args.pending))


def root_options(f):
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
    return f


def shared_options(f):
    """Options common to every listing. Live after the subcommand name."""
    f = root_options(f)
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
        help="Output format. simple is a plain title list. json carries full metadata.",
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


def rem_tasks(roots: list[Path], vault: Path) -> list[dict]:
    """Dated tasks in the shape `tasks_rems` compares.

    Open ones only from the first root (the others hold archives), undated too:
    they keep a ticked rem of the same name from being deleted.
    """
    out = []
    for t in gather([r for r in roots if r.is_relative_to(vault)]):
        date, time = task_when(t)
        archived = not Path(t.file).is_relative_to(roots[0])
        finished = t.status in COMPLETED_STATUSES
        if (finished and not date) or (archived and not finished):
            continue
        rel = Path(t.file).relative_to(vault).as_posix()
        try:
            valid = not date or Date.fromisoformat(date).year >= 1970
        except ValueError:
            valid = False
        if not valid:
            click.echo(f"no such date, skipped: {date} ({rel}:{t.line})", err=True)
            if finished:
                continue
            date = time = ""
        out.append(
            {
                "name": t.full_title or t.title,
                "date": date,
                "time": "" if time == "00:00" else time,
                "body": tasks_rems.rem_body(rel, vault.name),
                "status": t.status,
                "repeats": bool(t.extra.get("recurrence")),
                "where": f"{rel}:{t.line}",
            }
        )
    return out


@main.command(name="rems", help="Compare open dated tasks with Apple Reminders.")
@click.option("--apply", is_flag=True, help="Add missing rems, update changed ones.")
@click.option(
    "--delete-done", is_flag=True, help="Delete ticked rems whose task is finished."
)
@root_options
def cmd_rems(root, archive_root, apply, delete_done):
    roots = [r.resolve() for r in resolve_roots(root, archive_root)]
    vault = next((p for p in roots[0].parents if (p / ".obsidian").is_dir()), None)
    if vault is None:
        raise click.UsageError(f"{roots[0]} is not inside an Obsidian vault")
    prefix = roots[0].relative_to(vault).as_posix() + "/"
    if not tasks_rems.sync(
        lambda: rem_tasks(roots, vault), prefix, vault.name, apply, delete_done
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main(prog_name="tasks")
