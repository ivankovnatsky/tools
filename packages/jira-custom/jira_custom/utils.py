"""Utility functions for jira-custom."""

import re
import time
import click


class IssueKeyType(click.ParamType):
    """Click parameter type that accepts an issue key or a Jira browse URL."""

    name = "issue_key"

    _URL_RE = re.compile(r"(?:https?://)?[^/]+/browse/([A-Z][A-Z0-9]+-\d+)")

    def convert(self, value, param, ctx):
        if value is None:
            return value
        m = self._URL_RE.match(value)
        if m:
            return m.group(1)
        return value


ISSUE_KEY = IssueKeyType()

_JIRA_URL_RE = re.compile(r"(?:https?://)?[^/]+/browse/([A-Z][A-Z0-9]+-\d+)(?:\?(.+))?")


def parse_jira_url(value):
    """Parse a Jira URL or issue key, returning (issue_key, comment_id).

    Supports:
      PROJ-123                -> ("PROJ-123", None)
      https://.../browse/PROJ-123  -> ("PROJ-123", None)
      https://.../browse/PROJ-123?focusedCommentId=197541 -> ("PROJ-123", "197541")
    """
    from urllib.parse import parse_qs

    m = _JIRA_URL_RE.match(value)
    if m:
        issue_key = m.group(1)
        query_string = m.group(2)
        comment_id = None
        if query_string:
            params = parse_qs(query_string)
            if "focusedCommentId" in params:
                comment_id = params["focusedCommentId"][0]
        return issue_key, comment_id
    return value, None


def parse_labels(labels):
    """Parse label arguments, separating adds from removes"""
    if not labels:
        return None, None

    add = []
    remove = []

    for label in labels:
        if label.startswith("-"):
            remove.append(label[1:])
        else:
            add.append(label)

    return add or None, remove or None


def parse_fields(field_args):
    """Parse field arguments (KEY=VALUE format)"""
    if not field_args:
        return None

    fields = {}
    for f in field_args:
        if "=" not in f:
            raise click.ClickException(f"Invalid field format '{f}'. Use KEY=VALUE")
        key, value = f.split("=", 1)
        fields[key] = value
    return fields


def get_project_issue_types(jira, project_key):
    """Issue types of a project (id, name, subtask) from the createmeta endpoint"""
    url = f"{jira._options['server']}/rest/api/3/issue/createmeta/{project_key}/issuetypes"
    response = jira._session.get(url)

    if response.status_code != 200:
        raise click.ClickException(f"Failed to get issue types: {response.text}")

    data = response.json()
    return data.get("issueTypes", data.get("values", []))


def get_issue_type_id_for_project(jira, project_key, type_name):
    """Get issue type ID by name using createmeta endpoint"""
    types = get_project_issue_types(jira, project_key)
    for it in types:
        if it.get("name", "").lower() == type_name.lower():
            return it.get("id")

    available = [it.get("name") for it in types]
    raise click.ClickException(
        f"Issue type '{type_name}' not found in project {project_key}. "
        f"Available: {', '.join(available)}"
    )


def bulk_move(jira, issue, project_key, type_id, parent_id=None, timeout=60 * 5):
    """Move an issue with the Bulk Move API (async) and wait for it to finish.

    The target is "PROJECT_KEY,ISSUE_TYPE_ID" or, with a parent (sub-task
    or epic child), "PROJECT_KEY,ISSUE_TYPE_ID,PARENT_ID". Cross-project
    moves can take over a minute.
    """
    mapping_key = f"{project_key},{type_id}"
    if parent_id:
        mapping_key += f",{parent_id}"

    payload = {
        "sendBulkNotification": True,  # Must be True to avoid permission error
        "targetToSourcesMapping": {
            mapping_key: {
                "issueIdsOrKeys": [issue.key],
                "inferClassificationDefaults": True,
                "inferFieldDefaults": True,
                "inferStatusDefaults": True,
                "inferSubtaskTypeDefault": True,
            }
        },
    }

    # Submit bulk move request
    url = f"{jira._options['server']}/rest/api/3/bulk/issues/move"
    response = jira._session.post(url, json=payload)

    if response.status_code not in (200, 201, 202):
        error_msg = response.text
        try:
            error_data = response.json()
            if "errorMessages" in error_data:
                error_msg = "; ".join(error_data["errorMessages"])
            elif "errors" in error_data:
                error_msg = "; ".join(
                    f"{k}: {v}" for k, v in error_data["errors"].items()
                )
        except Exception:
            pass
        raise click.ClickException(f"Move failed ({response.status_code}): {error_msg}")

    result = response.json()
    task_id = result.get("taskId")

    if not task_id:
        raise click.ClickException(f"No taskId in response: {result}")

    # Poll for completion
    queue_url = f"{jira._options['server']}/rest/api/3/bulk/queue/{task_id}"
    start_time = time.time()

    while time.time() - start_time < timeout:
        status_response = jira._session.get(queue_url)
        if status_response.status_code != 200:
            raise click.ClickException(
                f"Failed to check task status: {status_response.text}"
            )

        status_data = status_response.json()
        status = status_data.get("status")

        if status == "COMPLETE":
            # COMPLETE also covers issues that failed or were skipped as
            # invalid; only a listed processed ID means it moved.
            processed = status_data.get("processedAccessibleIssues") or []
            if str(issue.id) not in {str(i) for i in processed}:
                raise click.ClickException(f"Move failed: {status_data}")
            return status_data
        elif status in ("FAILED", "CANCELLED", "DEAD"):
            raise click.ClickException(f"Move failed: {status_data}")

        time.sleep(2)

    raise click.ClickException(
        f"Move still running after {timeout}s (task: {task_id}); "
        f"check {queue_url}"
    )


def move_issue_type(jira, issue_key, type_name):
    """Change issue type within the same project"""
    issue = jira.issue(issue_key)
    if issue.fields.issuetype.name.lower() == type_name.lower():
        return None
    project_key = issue.fields.project.key
    type_id = get_issue_type_id_for_project(jira, project_key, type_name)
    return bulk_move(jira, issue, project_key, type_id)


def move_issue_to_project(jira, issue_key, project_key, type_name=None, parent_key=None):
    """Move an issue to another project, optionally under parent_key.

    Without type_name it keeps the current type name, or with a parent
    takes the target project's sub-task type. A non-sub-task type with a
    parent makes it a child of that parent (e.g. an epic). Returns the
    new issue key.
    """
    types = get_project_issue_types(jira, project_key)
    issue = jira.issue(issue_key, fields="issuetype,project")

    if type_name:
        matches = [t for t in types if t.get("name", "").lower() == type_name.lower()]
        if not matches:
            available = ", ".join(t.get("name") for t in types)
            raise click.ClickException(
                f"Issue type '{type_name}' not found in project {project_key}. "
                f"Available: {available}"
            )
        type_id = matches[0]["id"]
        is_subtask = matches[0].get("subtask")
    else:
        if parent_key:
            matches = [t for t in types if t.get("subtask")]
        else:
            current = issue.fields.issuetype.name.lower()
            matches = [t for t in types if t.get("name", "").lower() == current]
        if not matches:
            available = ", ".join(t.get("name") for t in types)
            raise click.ClickException(
                f"No matching issue type in {project_key}; pass -t. "
                f"Available: {available}"
            )
        type_id = matches[0]["id"]
        is_subtask = matches[0].get("subtask")

    parent_id = None
    if parent_key:
        parent = jira.issue(parent_key, fields="project")
        if parent.fields.project.key != project_key:
            raise click.ClickException(f"Parent {parent_key} is not in {project_key}")
        parent_id = parent.id
    elif is_subtask:
        raise click.ClickException("A sub-task type needs a parent (-p)")

    bulk_move(jira, issue, project_key, type_id, parent_id)
    # The old key redirects to the moved issue
    return jira.issue(issue.id, fields="summary").key


def truncate_text(text, max_len):
    """Truncate text to max_len, adding ellipsis if needed"""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def resolve_account_id(jira, user):
    """Resolve "me", an email or a display name to a Jira Cloud accountId.

    Returns None for "x" (unassign). Raises if nothing or several users match.
    """
    if user.lower() == "x":
        return None
    if user.lower() == "me":
        return jira.myself()["accountId"]

    url = f"{jira._options['server']}/rest/api/3/user/search"
    response = jira._session.get(url, params={"query": user})
    if response.status_code != 200:
        raise click.ClickException(f"User search failed: {response.text}")

    users = [u for u in response.json() if u.get("active", True)]
    # The search matches prefixes; require an exact email or name match
    # so a partial query never picks the wrong person.
    exact = [
        u
        for u in users
        if user.lower()
        in (
            (u.get("emailAddress") or "").lower(),
            (u.get("displayName") or "").lower(),
        )
    ]
    if len(exact) == 1:
        return exact[0]["accountId"]
    candidates = exact or users
    if not candidates:
        raise click.ClickException(f"No Jira user matches '{user}'")
    names = ", ".join(
        f"{u.get('displayName')} <{u.get('emailAddress', '?')}>" for u in candidates
    )
    raise click.ClickException(
        f"'{user}' is not an exact email or name of one user; candidates: {names}"
    )


def verify_assignee(jira, issue_key, account_id):
    """Read the issue back and fail if its assignee isn't account_id."""
    assignee = jira.issue(issue_key, fields="assignee").fields.assignee
    actual = getattr(assignee, "accountId", None) if assignee else None
    if actual != account_id:
        name = assignee.displayName if assignee else "Unassigned"
        raise click.ClickException(
            f"Assignee of {issue_key} is {name}, not the requested user"
        )
