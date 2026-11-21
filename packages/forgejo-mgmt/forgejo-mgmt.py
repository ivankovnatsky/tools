#!/usr/bin/env python3
"""
Forgejo management tool.
Declarative user and repository configuration via sync command.
"""

import base64
import os
import secrets
import sys
import json
import subprocess
import time

import click
import requests


# `sync --dry-run` exits with this when it would change something, 0 when not.
PENDING_EXIT = 10
CHANGES = []
FAILURES = []


def _change(message):
    CHANGES.append(message)
    click.echo(message, err=True)


class ForgejoClient:
    def __init__(self, base_url: str, token: str, timeout: int = 30, basic=None):
        """`basic` (username, password) authenticates instead of `token`."""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        if basic:
            pair = base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
            authorization = f"Basic {pair}"
        else:
            authorization = f"token {token}"
        self.headers = {
            "Authorization": authorization,
            "Content-Type": "application/json",
        }

    def _api_call(self, method: str, endpoint: str, data=None):
        url = f"{self.base_url}/api/v1{endpoint}"
        try:
            response = requests.request(
                method=method,
                url=url,
                json=data,
                headers=self.headers,
                timeout=self.timeout,
            )
            if response.status_code == 204:
                return None
            if response.status_code == 409:
                return {"conflict": True}
            if response.status_code not in (200, 201):
                try:
                    error_data = response.json()
                    message = error_data.get("message", "Unknown error")
                except ValueError:
                    message = response.text
                raise Exception(
                    f"API error: {message} (Status: {response.status_code})"
                )
            return response.json()
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error: {e}")

    def user_exists(self, username: str) -> bool:
        url = f"{self.base_url}/api/v1/users/{username}"
        try:
            response = requests.get(url, headers=self.headers, timeout=self.timeout)
            return response.status_code == 200
        except requests.exceptions.RequestException:
            return False

    def create_user(self, username: str, email: str, password: str):
        return self._api_call(
            "POST",
            "/admin/users",
            {
                "username": username,
                "email": email,
                "password": password,
                "must_change_password": False,
                "visibility": "private",
            },
        )

    def get_repo(self, owner: str, name: str):
        """Return the repo dict if it exists, otherwise None."""
        url = f"{self.base_url}/api/v1/repos/{owner}/{name}"
        try:
            response = requests.get(url, headers=self.headers, timeout=self.timeout)
            if response.status_code == 200:
                return response.json()
            return None
        except requests.exceptions.RequestException:
            return None

    def repo_exists(self, owner: str, name: str) -> bool:
        return self.get_repo(owner, name) is not None

    def edit_repo(self, owner: str, name: str, fields: dict):
        return self._api_call("PATCH", f"/repos/{owner}/{name}", fields)

    def create_repo_for_user(
        self,
        owner: str,
        name: str,
        description: str = "",
        private: bool = True,
        auto_init: bool = False,
    ):
        return self._api_call(
            "POST",
            f"/admin/users/{owner}/repos",
            {
                "name": name,
                "description": description,
                "private": private,
                "auto_init": auto_init,
            },
        )

    def list_repos(self):
        return self._api_call("GET", "/user/repos")

    def list_gpg_keys(self, username: str):
        return self._api_call("GET", f"/users/{username}/gpg_keys") or []

    def create_gpg_key(self, armored_key: str):
        return self._api_call(
            "POST",
            "/user/gpg_keys",
            {
                "armored_public_key": armored_key,
            },
        )


def wait_for_api(base_url: str, max_retries: int = 30, delay: int = 2):
    click.echo(f"Waiting for Forgejo API at {base_url}...", err=True)
    for i in range(1, max_retries + 1):
        try:
            response = requests.get(f"{base_url}/api/v1/settings/api", timeout=5)
            if response.status_code == 200:
                click.echo(
                    f"Forgejo API is ready (attempt {i}/{max_retries})", err=True
                )
                return
        except requests.exceptions.RequestException:
            pass
        if i == max_retries:
            click.echo(
                f"ERROR: Forgejo API not ready after {max_retries} attempts",
                err=True,
            )
            sys.exit(1)
        click.echo(f"Waiting... (attempt {i}/{max_retries})", err=True)
        time.sleep(delay)


def read_file(path: str) -> str:
    with open(path) as f:
        return f.read().strip()


def write_private(path: str, value: str):
    """Write a secret 0600 from the first byte, replacing the file atomically."""
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _revoke_token(base_url: str, username: str, password: str, token_id, name: str):
    """Best-effort revocation of a newly minted token when writing it fails."""
    try:
        if token_id is None:
            listed = requests.get(
                f"{base_url}/api/v1/users/{username}/tokens",
                auth=(username, password),
                params={"limit": 50},
                timeout=10,
            )
            if listed.status_code == 200:
                for item in listed.json() or []:
                    if item.get("name") == name:
                        token_id = item.get("id")
                        break
        if token_id is not None:
            requests.delete(
                f"{base_url}/api/v1/users/{username}/tokens/{token_id}",
                auth=(username, password),
                timeout=10,
            )
    except (requests.exceptions.RequestException, ValueError):
        pass


def read_optional(path: str) -> str:
    """A file's stripped contents, or "" when it does not exist."""
    try:
        return read_file(path)
    except FileNotFoundError:
        return ""


def rotate_token(base_url: str, username: str, password: str, prefix: str, token_file: str):
    """Create a uniquely named token, store it, then delete older `prefix` tokens.

    A fixed name is refused by Forgejo once it exists ("has been used already").
    """
    name = f"{prefix}-{secrets.token_hex(4)}"
    response = requests.post(
        f"{base_url}/api/v1/users/{username}/tokens",
        auth=(username, password),
        json={"name": name, "scopes": ["all"]},
        timeout=10,
    )
    if response.status_code not in (200, 201):
        raise RuntimeError(
            f"failed to create token for {username} (HTTP {response.status_code})"
        )
    data = response.json()
    token = data.get("sha1")
    if not token:
        raise RuntimeError(f"no token in response for {username}")
    if token_file:
        try:
            write_private(token_file, token)
        except BaseException:
            _revoke_token(base_url, username, password, data.get("id"), name)
            raise
    listed = requests.get(
        f"{base_url}/api/v1/users/{username}/tokens",
        auth=(username, password),
        params={"limit": 50},
        timeout=10,
    )
    if listed.status_code == 200:
        for old in listed.json() or []:
            old_name = old.get("name", "")
            if old_name != name and (old_name == prefix or old_name.startswith(f"{prefix}-")):
                requests.delete(
                    f"{base_url}/api/v1/users/{username}/tokens/{old.get('id')}",
                    auth=(username, password),
                    timeout=10,
                )
    return token


def resolve_username(user: dict) -> str:
    """Resolve username from usernameFile or username field."""
    if user.get("usernameFile"):
        return read_file(user["usernameFile"])
    return user["username"]


def resolve_owner(repo: dict) -> str:
    """Resolve owner from ownerFile or owner field."""
    if repo.get("ownerFile"):
        return read_file(repo["ownerFile"])
    return repo["owner"]


def ensure_admin_user(
    forgejo_bin: str,
    config_file: str,
    work_path: str,
    username: str,
    email: str,
    password: str,
    dry_run: bool = False,
):
    """Create the first admin user via CLI (works without API auth)."""
    result = subprocess.run(
        [
            forgejo_bin,
            "admin",
            "user",
            "list",
            "--config",
            config_file,
            "--work-path",
            work_path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        click.echo(f"ERROR: Failed to list users: {detail}", err=True)
        sys.exit(1)
    lines = [
        line
        for line in result.stdout.strip().split("\n")
        if line and not line.startswith("ID")
    ]
    if lines:
        click.echo(
            f"Users already exist ({len(lines)} found), skipping admin user creation",
            err=True,
        )
        return

    _change(f"  CREATE: admin user {username}")
    if dry_run:
        return
    result = subprocess.run(
        [
            forgejo_bin,
            "admin",
            "user",
            "create",
            "--config",
            config_file,
            "--work-path",
            work_path,
            "--username",
            username,
            "--email",
            email,
            "--password",
            password,
            "--admin",
            "--must-change-password=false",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        click.echo(f"ERROR: Failed to create admin user: {result.stderr}", err=True)
        sys.exit(1)
    click.echo("Admin user created", err=True)


def ensure_token(
    base_url: str,
    username: str,
    password: str,
    token_file: str,
    dry_run: bool = False,
):
    """A working admin token; None in a dry run that would have to create one."""
    if token_file:
        try:
            token = read_file(token_file)
            if token:
                try:
                    response = requests.get(
                        f"{base_url}/api/v1/user",
                        headers={"Authorization": f"token {token}"},
                        timeout=10,
                    )
                    if response.status_code == 200:
                        click.echo("Using existing API token", err=True)
                        return token
                except requests.exceptions.RequestException:
                    pass
                click.echo("Stored token is invalid, regenerating...", err=True)
        except FileNotFoundError:
            pass

    if token_file:
        _change("  CREATE: admin API token")
    else:
        # Nowhere to keep it, so every run mints one; not a pending change.
        click.echo("  Minting an admin API token (no tokenFile)", err=True)
    if dry_run:
        return None
    try:
        token = rotate_token(base_url, username, password, "forgejo-mgmt", token_file)
    except (RuntimeError, OSError, requests.exceptions.RequestException) as e:
        click.echo(f"ERROR: Failed to create API token: {e}", err=True)
        sys.exit(1)

    click.echo("API token created", err=True)
    return token


def has_token(base_url: str, username: str, password: str, name: str) -> bool:
    """Whether the user already has a token called `name` (False when unknown)."""
    try:
        response = requests.get(
            f"{base_url}/api/v1/users/{username}/tokens",
            auth=(username, password),
            params={"limit": 50},
            timeout=10,
        )
    except requests.exceptions.RequestException:
        return False
    if response.status_code != 200:
        return False
    return any(t.get("name") == name for t in response.json() or [])


def create_user_token(
    base_url: str, username: str, password: str, token_name: str = "forgejo-mgmt"
) -> str:
    """Create an access token for a user using basic auth."""
    response = requests.post(
        f"{base_url}/api/v1/users/{username}/tokens",
        auth=(username, password),
        json={"name": token_name, "scopes": ["all"]},
        timeout=10,
    )
    if response.status_code not in (200, 201):
        if "has been used already" in response.text:
            click.echo(f"  Token already exists for {username}, skipping", err=True)
        else:
            click.echo(
                f"  ERROR: Failed to create token for {username} (HTTP {response.status_code}): {response.text}",
                err=True,
            )
        return ""
    return response.json().get("sha1", "")


def get_key_id_from_armored(armored_key: str) -> str:
    """Extract the primary key ID from an armored GPG public key using gpg."""
    try:
        result = subprocess.run(
            ["gpg", "--with-colons", "--import-options", "show-only", "--import"],
            input=armored_key,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return ""
    if result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        fields = line.split(":")
        if fields[0] == "pub" and len(fields) > 4:
            return fields[4]  # long key ID
    return ""


def upload_gpg_key(
    base_url: str, username: str, password: str, armored_key: str, dry_run: bool = False
):
    """Upload a GPG public key for a user using basic auth."""
    wanted_key_id = get_key_id_from_armored(armored_key)

    # Check existing GPG keys using authenticated endpoint
    try:
        response = requests.get(
            f"{base_url}/api/v1/user/gpg_keys",
            auth=(username, password),
            timeout=10,
        )
        if response.status_code == 200:
            existing_keys = response.json()
            for key in existing_keys:
                existing_id = key.get("primary_key_id") or key.get("key_id", "")
                if (
                    wanted_key_id
                    and len(wanted_key_id) >= 16
                    and existing_id
                    and existing_id.endswith(wanted_key_id[-16:])
                ):
                    click.echo(
                        f"  GPG key already exists for {username} (key ID: {existing_id}), skipping",
                        err=True,
                    )
                    return
            if not wanted_key_id and existing_keys:
                click.echo(
                    f"  GPG key already exists for {username} ({len(existing_keys)} key(s)), skipping",
                    err=True,
                )
                return
    except requests.exceptions.RequestException as e:
        click.echo(
            f"  WARNING: Could not check existing GPG keys for {username}: {e}",
            err=True,
        )

    _change(f"  CREATE: GPG key for {username}")
    if dry_run:
        return
    response = requests.post(
        f"{base_url}/api/v1/user/gpg_keys",
        auth=(username, password),
        json={"armored_public_key": armored_key},
        timeout=10,
    )
    if response.status_code in (200, 201):
        key_data = response.json()
        key_id = key_data.get("primary_key_id") or key_data.get("key_id", "unknown")
        click.echo(f"  GPG key uploaded for {username} (key ID: {key_id})", err=True)
    elif response.status_code == 422:
        click.echo(
            f"  GPG key already exists for {username} (server rejected duplicate): {response.text}",
            err=True,
        )
    else:
        click.echo(
            f"  WARNING: Failed to upload GPG key for {username}: {response.text}",
            err=True,
        )


def sync_users(client: ForgejoClient, users: list, base_url: str, dry_run: bool = False):
    click.echo("", err=True)
    click.echo("=== User Sync ===", err=True)
    for user in users:
        username = resolve_username(user)
        if user.get("admin"):
            click.echo(f"  OK: {username} (admin, created via CLI)", err=True)
            continue
        if client.user_exists(username):
            click.echo(f"  OK: {username} (exists)", err=True)
        else:
            _change(f"  CREATE: {username}")
            if not dry_run:
                email = read_file(user["emailFile"])
                password = read_file(user["passwordFile"])
                client.create_user(username, email, password)
                click.echo(f"  Created: {username}", err=True)

        token_file = user.get("tokenFile")
        if token_file:
            if not read_optional(token_file):
                _change(f"  CREATE: token for {username} -> {token_file}")
                if not dry_run:
                    password = read_file(user["passwordFile"])
                    try:
                        rotate_token(
                            base_url, username, password, "forgejo-user-token", token_file
                        )
                        click.echo(f"  TOKEN for {username} written to {token_file}", err=True)
                    except (RuntimeError, OSError, requests.exceptions.RequestException) as e:
                        FAILURES.append(username)
                        click.echo(f"  ERROR: token for {username}: {e}", err=True)
        elif user.get("createToken"):
            password = read_file(user["passwordFile"])
            if has_token(base_url, username, password, "forgejo-mgmt"):
                click.echo(f"  OK: token for {username} (exists)", err=True)
                token = ""
            else:
                _change(f"  CREATE: token for {username}")
                token = "" if dry_run else create_user_token(base_url, username, password)
            if token:
                click.echo(f"  TOKEN for {username}: {token}", err=True)
                click.echo(
                    "  Save this token to sops — it will not be shown again",
                    err=True,
                )

        gpg_key_file = user.get("gpgKeyFile")
        if gpg_key_file:
            password = read_file(user["passwordFile"])
            armored_key = read_file(gpg_key_file)
            upload_gpg_key(base_url, username, password, armored_key, dry_run)


def sync_repos(client: ForgejoClient, repos: list, dry_run: bool = False):
    click.echo("", err=True)
    click.echo("=== Repository Sync ===", err=True)
    for repo in repos:
        name = repo["name"]
        owner = resolve_owner(repo)
        desired_description = repo.get("description", "")
        desired_private = repo.get("private", True)
        existing = client.get_repo(owner, name)
        if existing is not None:
            # Reconcile mutable settings on the existing repo.
            updates = {}
            if existing.get("description", "") != desired_description:
                updates["description"] = desired_description
            if existing.get("private", True) != desired_private:
                updates["private"] = desired_private
            if updates:
                _change(f"  UPDATE: {owner}/{name} ({', '.join(sorted(updates))})")
                if not dry_run:
                    client.edit_repo(owner, name, updates)
                    click.echo(f"  Updated: {owner}/{name}", err=True)
            else:
                click.echo(f"  OK: {owner}/{name} (exists)", err=True)
        else:
            _change(f"  CREATE: {owner}/{name}")
            if dry_run:
                continue
            client.create_repo_for_user(
                owner=owner,
                name=name,
                description=desired_description,
                private=desired_private,
                auto_init=repo.get("autoInit", False),
            )
            click.echo(f"  Created: {owner}/{name}", err=True)
    click.echo("", err=True)
    click.echo("Repository sync complete!", err=True)


@click.group()
def cli():
    """Forgejo management tool."""


@cli.command()
@click.option(
    "--config-file",
    required=True,
    help="JSON configuration file",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be changed without making changes",
)
def sync(config_file, dry_run):
    """Sync users and repositories."""
    CHANGES.clear()
    FAILURES.clear()
    with open(config_file) as f:
        config = json.load(f)

    base_url = config["baseUrl"]
    forgejo_bin = config["forgejoBin"]
    config_path = config["configFile"]
    work_path = config["workPath"]
    token_file = config.get("tokenFile", "")
    users = config.get("users", [])

    # Find the admin user
    admin = next((u for u in users if u.get("admin")), None)
    if not admin:
        click.echo("ERROR: No admin user defined", err=True)
        sys.exit(1)

    admin_username = resolve_username(admin)
    admin_email = read_file(admin["emailFile"])
    admin_password = read_file(admin["passwordFile"])

    wait_for_api(base_url, max_retries=1 if dry_run else 30)
    ensure_admin_user(
        forgejo_bin,
        config_path,
        work_path,
        admin_username,
        admin_email,
        admin_password,
        dry_run,
    )
    token = ensure_token(base_url, admin_username, admin_password, token_file, dry_run)

    if token:
        client = ForgejoClient(base_url, token)
    else:
        client = ForgejoClient(base_url, "", basic=(admin_username, admin_password))

    # Create non-admin users via API
    non_admin_users = [u for u in users if not u.get("admin")]
    if non_admin_users:
        sync_users(client, non_admin_users, base_url, dry_run)

    repos = config.get("repositories", [])
    if repos:
        sync_repos(client, repos, dry_run)

    if dry_run:
        click.echo("Dry-run complete - no changes made.", err=True)
        if CHANGES:
            sys.exit(PENDING_EXIT)
        return
    if FAILURES:
        click.echo(f"ERROR: failed for {', '.join(FAILURES)}", err=True)
        sys.exit(1)
    click.echo("Forgejo management completed", err=True)


@cli.command("list")
@click.option(
    "--config-file",
    required=True,
    help="JSON configuration file",
)
@click.option(
    "--output-format",
    type=click.Choice(["table", "json"]),
    default="table",
)
def list_cmd(config_file, output_format):
    """List repositories."""
    with open(config_file) as f:
        config = json.load(f)

    token_file = config.get("tokenFile", "")
    try:
        token = read_file(token_file)
    except FileNotFoundError:
        click.echo("ERROR: No token file found. Run sync first.", err=True)
        sys.exit(1)

    client = ForgejoClient(config["baseUrl"], token)
    repos = client.list_repos()
    if output_format == "json":
        click.echo(json.dumps(repos, indent=2))
    else:
        click.echo("Repositories:")
        for repo in repos:
            visibility = "private" if repo.get("private") else "public"
            click.echo(f"  {repo['full_name']} ({visibility})")


if __name__ == "__main__":
    cli(prog_name="forgejo-mgmt")
