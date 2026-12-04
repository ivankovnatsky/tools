"""Board commands for jira-custom."""

import os
import click
from rich.console import Console
from rich.markup import escape

from ..client import get_jira_client
from ..display import render_board_table_fn


def resolve_board_by_name(jira, board_name):
    """Resolve board name to board ID"""
    boards = jira.boards()

    # Check for exact matches first
    exact_matches = [b for b in boards if b.name.lower() == board_name.lower()]
    if len(exact_matches) == 1:
        return str(exact_matches[0].id)
    elif len(exact_matches) > 1:
        names = ", ".join(f"{b.id} ({b.type})" for b in exact_matches)
        raise click.ClickException(
            f"Multiple boards named '{board_name}': {names}. Use --id instead."
        )

    # Try partial match
    matches = [b for b in boards if board_name.lower() in b.name.lower()]
    if len(matches) == 1:
        return str(matches[0].id)
    elif len(matches) > 1:
        names = ", ".join(f"'{b.name}' ({b.id}, {b.type})" for b in matches[:5])
        raise click.ClickException(
            f"Multiple boards match '{board_name}': {names}. Use --id instead."
        )

    raise click.ClickException(f"Board '{board_name}' not found")


def fetch_board_issue_keys_fn(jira, board_id, jql, limit):
    """Page through the board's issues and return up to `limit` keys.

    Uses the token-paged software API; agile/1.0/board/{id}/issue is
    deprecated (sunset 2026-12-15).
    """
    url = f"{jira._options['server']}/rest/software/1.0/board/{board_id}/issue"
    keys = []
    token = None
    while len(keys) < limit:
        params = {"maxResults": min(100, limit - len(keys)), "fields": "key"}
        if jql:
            params["jql"] = jql
        if token:
            params["nextPageToken"] = token
        response = jira._session.get(url, params=params)
        if response.status_code != 200:
            raise click.ClickException(f"{response.status_code} {response.text[:200]}")
        data = response.json()
        keys.extend(i["key"] for i in data.get("issues", []))
        token = data.get("nextPageToken")
        if not token:
            break
    return keys[:limit]


def open_issues_jql(mine_only):
    """Open issues; mine_only keeps those assigned to me or unassigned"""
    jql = "statusCategory != Done"
    if mine_only:
        jql += " AND (assignee = currentUser() OR assignee is EMPTY)"
    return jql


def fetch_board_issues_fn(jira, board_id, show_done, limit, mine_only=False):
    """Fetch issues on a board, filtered on the server so `limit` counts
    only shown issues. Open issues come first; with show_done, Done issues
    (any assignee) fill the rest of the limit.
    """
    issue_keys = fetch_board_issue_keys_fn(
        jira, board_id, open_issues_jql(mine_only), limit
    )
    if show_done and len(issue_keys) < limit:
        issue_keys += fetch_board_issue_keys_fn(
            jira, board_id, "statusCategory = Done", limit - len(issue_keys)
        )
    if not issue_keys:
        return []

    # 100 keys per search keeps the GET URL short; sort the combined list
    issues = []
    for i in range(0, len(issue_keys), 100):
        chunk = issue_keys[i : i + 100]
        issues.extend(jira.search_issues(f"key in ({','.join(chunk)})", maxResults=0))
    return sort_issues_fn(issues, [p.id for p in jira.priorities()])


def sort_issues_fn(issues, priority_order):
    """Highest priority first (Jira lists priorities in rank order; ids
    don't follow it), then most recently updated"""
    rank = {pid: n for n, pid in enumerate(priority_order)}

    def priority_rank(issue):
        priority = getattr(issue.fields, "priority", None)
        return rank.get(getattr(priority, "id", None), len(rank))

    issues = sorted(issues, key=lambda i: i.fields.updated or "", reverse=True)
    return sorted(issues, key=priority_rank)


def fetch_board_columns_fn(jira, board_id):
    """Return the board's columns as [(name, {status ids})], skipping empty ones.

    Returns None if the configuration can't be read.
    """
    url = f"{jira._options['server']}/rest/agile/1.0/board/{board_id}/configuration"
    try:
        # python-jira's session raises on HTTP errors
        config = jira._session.get(url).json()
    except Exception:
        return None
    columns = []
    names = set()
    for column in config.get("columnConfig", {}).get("columns", []):
        status_ids = {s["id"] for s in column.get("statuses", [])}
        if not status_ids:
            continue
        # Column names key the table; keep duplicates apart
        name = column["name"]
        while name in names:
            name += " "
        names.add(name)
        columns.append((name, status_ids))
    return columns or None


def group_issues_by_column_fn(issues, columns):
    """Group issues into the board's own columns, in board order"""
    issues_by_column = {name: [] for name, _ in columns}
    for issue in issues:
        status_id = str(issue.fields.status.id)
        for name, status_ids in columns:
            if status_id in status_ids:
                issues_by_column[name].append(issue)
                break
    return issues_by_column, [name for name, _ in columns]


def group_issues_by_status_fn(issues):
    """Group issues by status and return ordered columns

    Returns:
        tuple: (issues_by_status dict, all_columns list)
    """
    issues_by_status = {}
    for issue in issues:
        status = issue.fields.status.name
        if status not in issues_by_status:
            issues_by_status[status] = []
        issues_by_status[status].append(issue)

    # Kanban column order: TO DO -> BLOCKED -> IN PROGRESS
    kanban_columns = ["To Do", "Blocked", "In Progress"]

    # Merge Reopened into To Do
    if "Reopened" in issues_by_status:
        if "To Do" not in issues_by_status:
            issues_by_status["To Do"] = []
        issues_by_status["To Do"].extend(issues_by_status.pop("Reopened"))

    all_columns = kanban_columns + [
        s for s in issues_by_status.keys() if s not in kanban_columns
    ]
    return issues_by_status, all_columns


def board_list_fn(project=None, board_type=None):
    """List boards"""
    jira = get_jira_client()

    boards = jira.boards(projectKeyOrID=project, type=board_type)

    if not boards:
        click.echo("No boards found", err=True)
        return

    click.echo(f"{'ID':<10} {'TYPE':<10} {'NAME'}")
    click.echo("-" * 60)

    for board in boards:
        board_id = board.id
        btype = board.type
        name = board.name
        click.echo(f"{board_id:<10} {btype:<10} {name}")


def board_view_fn(
    board_id=None, board_name=None, show_done=False, limit=100, mine_only=True
):
    """View issues on a board with rich table formatting

    Args:
        mine_only: If True (default), show only open issues assigned to me
            OR unassigned. Done issues are not filtered.
    """
    jira = get_jira_client()

    if board_name:
        board_id = resolve_board_by_name(jira, board_name)
    elif not board_id:
        board_id = os.getenv("JIRA_BOARD_ID")
        if not board_id:
            raise click.ClickException("Set JIRA_BOARD_ID or use --id/--name")

    console = Console()

    # python-jira has no board(); software/1.0 has no board metadata (404)
    url = f"{jira._options['server']}/rest/agile/1.0/board/{board_id}"
    try:
        board_name = jira._session.get(url).json()["name"]
    except Exception:
        board_name = f"Board {board_id}"

    console.print()
    console.print(f"[bold cyan]{escape(board_name)}[/bold cyan]")

    # Fetch and process issues
    try:
        issues = fetch_board_issues_fn(jira, board_id, show_done, limit, mine_only)
    except Exception as e:
        raise click.ClickException(f"Failed to get board issues: {e}")

    if not issues:
        console.print("[dim]No issues found[/dim]")
        return

    columns = fetch_board_columns_fn(jira, board_id)
    if columns:
        issues_by_status, all_columns = group_issues_by_column_fn(issues, columns)
    else:
        issues_by_status, all_columns = group_issues_by_status_fn(issues)

    if not all_columns:
        console.print("[dim]No status columns to display[/dim]")
        return

    render_board_table_fn(console, issues_by_status, all_columns)


@click.group("board")
def board_group():
    """Manage boards"""
    pass


@board_group.command("list")
@click.option("-p", "--project", help="Filter by project")
@click.option(
    "-t",
    "--type",
    "board_type",
    type=click.Choice(["scrum", "kanban"]),
    help="Board type",
)
def board_list_cmd(project, board_type):
    """List boards"""
    board_list_fn(project, board_type)


@board_group.command("view")
@click.option("-b", "--id", "board_id", help="Board ID (or set JIRA_BOARD_ID)")
@click.option("-n", "--name", "board_name", help="Board name (partial match supported)")
@click.option(
    "-a", "--all", "show_done", is_flag=True, help="Include Done/Resolved issues"
)
@click.option(
    "--all-users",
    "all_users",
    is_flag=True,
    help="Show all issues (disable mine-only filtering)",
)
@click.option("-l", "--limit", type=int, default=100, help="Max results (default: 100)")
def board_view_cmd(board_id, board_name, show_done, all_users, limit):
    """View board issues in a table"""
    board_view_fn(board_id, board_name, show_done, limit, mine_only=not all_users)
