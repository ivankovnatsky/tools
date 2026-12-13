#!/usr/bin/env python3
"""
NextDNS profile management tool.
Supports sync (declarative) and export operations.
"""

import os
import sys
import ipaddress
import json
import socket
import requests
import click

API_HOST = "api.nextdns.io"
API_BASE = f"https://{API_HOST}"
USER_AGENT = "nextdns-mgmt/1.0.0"


TOOLS_SECRETS_DIR = "~/.local/state/tools/secrets"
SOPS_NIX_SECRETS_DIR = "~/.config/sops-nix/secrets"


def secret_path(name: str) -> str:
    """The tools-rendered secret ``name`` unless only the sops-nix one exists."""
    tools_path = f"{TOOLS_SECRETS_DIR}/{name}"
    sops_path = f"{SOPS_NIX_SECRETS_DIR}/{name}"
    if os.path.exists(os.path.expanduser(tools_path)):
        return tools_path
    try:
        os.stat(os.path.expanduser(sops_path))
    except FileNotFoundError:
        return tools_path
    except OSError:
        pass
    return sops_path


DEFAULT_API_KEY_PATH = secret_path("nextdns-api-key")


def _read_file(path: str) -> str | None:
    """Read and strip a file's contents, or return None if the file is absent.

    Distinguishes FileNotFoundError (silently fall through) from other OSError
    (re-raise) so a permissions glitch can't be misinterpreted as 'not configured'.
    """
    try:
        return open(os.path.expanduser(path)).read().strip()
    except FileNotFoundError:
        return None


def parse_vars(variables, var_files) -> dict:
    """{KEY: value} from --var KEY=VALUE and --var-file KEY=PATH (contents, newlines dropped)."""
    out = {}
    for item, from_file in [(v, False) for v in variables] + [(v, True) for v in var_files]:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"expected KEY=VALUE, got {item!r}")
        if from_file:
            with open(os.path.expanduser(value)) as f:
                value = f.read().replace("\n", "")
        out[key] = value
    return out


def substitute(value, variables: dict):
    """Replace @KEY@ inside every JSON string (never in the raw text, so no JSON injection)."""
    if isinstance(value, str):
        for key, replacement in variables.items():
            value = value.replace(f"@{key}@", replacement)
        return value
    if isinstance(value, list):
        return [substitute(v, variables) for v in value]
    if isinstance(value, dict):
        return {substitute(k, variables): substitute(v, variables) for k, v in value.items()}
    return value


# `update --dry-run` exits with this when it would change something, 0 when not.
PENDING_EXIT = 10
BLOCKLIST_METADATA = {"name", "website", "description", "entries", "updatedOn"}


def covers(current, desired) -> bool:
    """True when writing `desired` over `current` would change nothing.

    Dicts: every desired key matches. Lists of {"id": ...} objects: the same
    ids, each desired object covered by its current one. Other values: equal.
    """
    if isinstance(desired, dict):
        return isinstance(current, dict) and all(
            k in current and covers(current[k], v) for k, v in desired.items()
        )
    if isinstance(desired, list):
        if not isinstance(current, list):
            return False
        if all(isinstance(d, dict) and "id" in d for d in desired):
            by_id = {c.get("id"): c for c in current if isinstance(c, dict)}
            return set(by_id) == {d["id"] for d in desired} and all(
                covers(by_id[d["id"]], d) for d in desired
            )
        return sorted(map(json.dumps, current)) == sorted(map(json.dumps, desired))
    return current == desired


def check_no_security_tlds(profile: dict) -> None:
    """Reject the deprecated security.tlds: NextDNS blocks TLDs as denylist entries."""
    security = profile.get("security") or {}
    if "tlds" in security:
        ids = sorted(t["id"] if isinstance(t, dict) else str(t) for t in security["tlds"] or [])
        raise ValueError(
            f"security.tlds is deprecated by NextDNS; add {ids} to the full denylist "
            '(bare entries such as {"id": "zip", "active": true}) and drop security.tlds'
        )


def plan_profile(current: dict, profile: dict) -> list:
    """What `update` would change on a profile whose GET /profiles/<id> data is `current`."""
    changes = []
    for section in ("security", "privacy", "parentalControl", "settings"):
        if section not in profile:
            continue
        desired = json.loads(json.dumps(profile[section]))
        for blocklist in desired.get("blocklists", []) if section == "privacy" else []:
            for key in BLOCKLIST_METADATA:
                blocklist.pop(key, None)
        if not covers(current.get(section), desired):
            changes.append(f"  Would update {section}")
    for section in ("denylist", "allowlist"):
        if section not in profile:
            continue
        desired = {e["id"] for e in profile[section] if e.get("active", True)}
        have = {e["id"] for e in current.get(section) or []}
        inactive = {e["id"] for e in current.get(section) or [] if not e.get("active", True)}
        if desired & inactive:
            changes.append(f"  Would activate in {section}: {sorted(desired & inactive)}")
        if desired != have:
            changes.append(
                f"  Would sync {section}: +{sorted(desired - have)} -{sorted(have - desired)}"
            )
    if "rewrites" in profile:
        desired = {(r["name"], r["content"]) for r in profile["rewrites"]}
        have = {(r["name"], r["content"]) for r in current.get("rewrites") or []}
        if desired != have:
            changes.append(
                f"  Would sync rewrites: +{sorted(desired - have)} -{sorted(have - desired)}"
            )
    return changes


def pin_dns(hostname: str, resolver_ip: str) -> None:
    """Resolve hostname via resolver_ip and pin socket.getaddrinfo for it.

    Used at boot before systemd-resolved is configured: resolving the API
    host through the system stub resolver would fail, but querying a public
    resolver directly (e.g. 1.1.1.1) works as long as the link is up.

    The patch replaces the answer for `hostname` only. TLS SNI keeps working
    because requests still sees the original hostname; we just hand it the IP
    we resolved out-of-band. The patch is process-global and intentionally
    not restored — this CLI exits right after.

    IPv4-only by design: the typical caller pins to 1.1.1.1 over IPv4 anyway.
    """
    import dns.resolver

    try:
        ipaddress.IPv4Address(resolver_ip)
    except ValueError as e:
        raise ValueError(
            f"--resolver must be an IPv4 address, got {resolver_ip!r}"
        ) from e

    r = dns.resolver.Resolver(configure=False)
    r.nameservers = [resolver_ip]
    r.timeout = 5
    r.lifetime = 5
    try:
        answer = r.resolve(hostname, "A")
    except Exception as e:
        raise RuntimeError(
            f"Could not resolve {hostname} via {resolver_ip}: {e}"
        ) from e

    addrs = [rr.address for rr in answer]
    if not addrs:
        raise RuntimeError(f"No A records for {hostname} via {resolver_ip}")

    real_getaddrinfo = socket.getaddrinfo

    def patched(host, port=None, family=0, type=0, proto=0, flags=0):
        if host == hostname:
            # Synthesize results directly so callers asking for AF_INET6
            # don't get an EAI_ADDRFAMILY mismatch against our IPv4 pin.
            # Return one entry per resolved address so urllib3 keeps its
            # connection-fallback behavior across multiple records.
            sock_type = type or socket.SOCK_STREAM
            sock_proto = proto or socket.IPPROTO_TCP
            port_val = port or 0
            if isinstance(port_val, str):
                port_val = socket.getservbyname(port_val, "tcp")
            return [
                (socket.AF_INET, sock_type, sock_proto, "", (ip, port_val))
                for ip in addrs
            ]
        return real_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = patched


class NextDNSClient:
    def __init__(self, api_key: str, timeout: int = 120):
        self.api_key = api_key
        self.timeout = timeout
        self.headers = {"X-Api-Key": api_key, "User-Agent": USER_AGENT}

    def _api_call(self, method: str, endpoint: str, data=None):
        """Make API request with error handling."""
        url = f"{API_BASE}{endpoint}"
        try:
            response = requests.request(
                method, url, json=data, headers=self.headers, timeout=self.timeout
            )

            if response.status_code == 429:
                raise Exception("API rate limit exceeded. Please wait before retrying.")

            if response.status_code == 204:
                return None

            if response.status_code not in (200, 201):
                try:
                    error_data = response.json()
                    click.echo(f"DEBUG: Error response: {error_data}", err=True)
                    errors = error_data.get("errors", [{"detail": "Unknown error"}])
                    detail = (
                        errors[0].get("detail", "Unknown error")
                        if errors
                        else "Unknown error"
                    )
                    raise Exception(
                        f"API error: {detail} (Status: {response.status_code})"
                    )
                except ValueError:
                    click.echo(f"DEBUG: Response text: {response.text}", err=True)
                    raise Exception(
                        f"API request failed with status {response.status_code}"
                    )

            return response.json()
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error: {e}")

    def get_profiles(self):
        """Get all profiles."""
        data = self._api_call("GET", "/profiles")
        return data.get("data", [])

    def create_profile(self, name=None):
        """Create a new profile. Returns the new profile ID."""
        body = {"name": name} if name else {}
        data = self._api_call("POST", "/profiles", data=body)
        return data["data"]["id"]

    def get_profile(self, profile_id: str):
        """Get single profile details."""
        return self._api_call("GET", f"/profiles/{profile_id}")

    def export_profile_raw(self, profile_id: str):
        """Export complete profile configuration (raw API response)."""
        profile_response = self.get_profile(profile_id)
        return json.dumps(profile_response, indent=2)

    def export_profile_filtered(self, profile_id: str):
        """Export profile with sensitive/machine-specific data removed."""
        profile_response = self.get_profile(profile_id)

        if "data" not in profile_response:
            raise ValueError("Invalid profile response format")

        data = profile_response["data"].copy()

        # Remove machine-specific identity/setup fields
        data.pop("id", None)
        data.pop("fingerprint", None)
        data.pop("name", None)
        data.pop("setup", None)

        # Remove rewrites (contain server-assigned IDs not suitable for export)
        data.pop("rewrites", None)

        # Clean privacy blocklists metadata (keep only id)
        if "privacy" in data and "blocklists" in data["privacy"]:
            for blocklist in data["privacy"]["blocklists"]:
                blocklist.pop("name", None)
                blocklist.pop("website", None)
                blocklist.pop("description", None)
                blocklist.pop("entries", None)
                blocklist.pop("updatedOn", None)

        # Sort all arrays alphabetically for consistent output
        if "denylist" in data:
            data["denylist"] = sorted(data["denylist"], key=lambda x: x.get("id", ""))

        if "allowlist" in data:
            data["allowlist"] = sorted(data["allowlist"], key=lambda x: x.get("id", ""))

        # Legacy mirror of TLD denylist entries; `update` rejects it.
        if "security" in data:
            data["security"].pop("tlds", None)

        if "privacy" in data:
            if "blocklists" in data["privacy"]:
                data["privacy"]["blocklists"] = sorted(
                    data["privacy"]["blocklists"], key=lambda x: x.get("id", "")
                )
            if "natives" in data["privacy"]:
                data["privacy"]["natives"] = sorted(
                    data["privacy"]["natives"], key=lambda x: x.get("id", "")
                )

        if "parentalControl" in data:
            if "categories" in data["parentalControl"]:
                data["parentalControl"]["categories"] = sorted(
                    data["parentalControl"]["categories"], key=lambda x: x.get("id", "")
                )
            if "services" in data["parentalControl"]:
                data["parentalControl"]["services"] = sorted(
                    data["parentalControl"]["services"], key=lambda x: x.get("id", "")
                )

        return json.dumps({"data": data}, indent=2)


@click.group()
def cli():
    """NextDNS profile management tool."""
    pass


@cli.command()
@click.option("--api-key", required=True, help="NextDNS API key")
@click.option("--profile-id", required=True, help="Profile ID to sync")
@click.option(
    "--profile-file",
    required=True,
    help="NextDNS profile JSON file (profile.json)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be changed without making changes",
)
def sync(api_key, profile_id, profile_file, dry_run):
    """Send raw unfiltered PATCH request (for testing read-only fields)."""
    client = NextDNSClient(api_key)
    try:
        # Load profile JSON
        with open(profile_file, "r") as f:
            profile_data = json.load(f)

        # Support raw API response {"data": {...}} format only
        if "data" in profile_data:
            profile = profile_data["data"]
        else:
            raise ValueError('Invalid profile JSON format - expected {"data": {...}}')
        check_no_security_tlds(profile)

        click.echo(f"Syncing profile {profile_id} (RAW PATCH - NO FILTERING)...")
        click.echo(f"DEBUG: Sending all fields: {list(profile.keys())}", err=True)
    except Exception as e:
        click.echo(f"Error loading profile file: {e}", err=True)
        sys.exit(1)

    if dry_run:
        click.echo("Dry-run complete - no changes made.")
        sys.exit(0)

    try:
        # Send raw PATCH request with UNFILTERED profile data
        # This will help identify which fields cause errors
        click.echo(f"DEBUG: Sending PATCH to /profiles/{profile_id}", err=True)
        response = client._api_call("PATCH", f"/profiles/{profile_id}", data=profile)
        click.echo("Profile synced successfully!")
        click.echo(f"Response: {json.dumps(response, indent=2)}")
    except Exception as e:
        click.echo(f"Error syncing profile {profile_id}: {e}", err=True)
        sys.exit(1)


@cli.command()
@click.option(
    "--name",
    default=None,
    help="Profile name to look up (or create) when no profile-id file is present",
)
@click.option("--profile-file", required=True, help="NextDNS profile JSON file")
@click.option(
    "--api-key-file",
    default=DEFAULT_API_KEY_PATH,
    show_default=True,
    help="File containing the NextDNS API key",
)
@click.option(
    "--profile-id-file",
    default=None,
    help="File containing the profile id; required to exist when given "
    "(default: per-name file under the secrets dir)",
)
@click.option(
    "--var",
    "variables",
    multiple=True,
    help="KEY=VALUE: replace @KEY@ in the profile's strings",
)
@click.option(
    "--var-file",
    "var_files",
    multiple=True,
    help="KEY=PATH: replace @KEY@ in the profile's strings with the file's contents",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be updated without making changes",
)
def update(name, profile_file, api_key_file, profile_id_file, variables, var_files, dry_run):
    """Update profile using nested endpoints (section by section).

    Reads the API key from --api-key-file (default <secrets>/nextdns-api-key,
    where <secrets> is ~/.local/state/tools/secrets unless only
    ~/.config/sops-nix/secrets holds the file). The profile id comes from --profile-id-file,
    which must exist when given; otherwise, with --name,
    <secrets>/nextdns-profile-<name> is tried and a missing file falls back
    to name-based lookup.
    """
    api_key = _read_file(api_key_file)
    if not api_key:
        click.echo(
            f"Error: missing NextDNS API key (expected file at {api_key_file})",
            err=True,
        )
        sys.exit(1)
    profile_id = None
    if profile_id_file:
        # An explicit file must exist: falling back to name lookup could
        # create a duplicate remote profile.
        profile_id = _read_file(profile_id_file)
        if not profile_id:
            click.echo(
                f"Error: missing NextDNS profile id (expected file at {profile_id_file})",
                err=True,
            )
            sys.exit(1)
        click.echo(f"Using profile id from {profile_id_file}", err=True)
    elif name:
        id_path = secret_path(f"nextdns-profile-{name}")
        profile_id = _read_file(id_path)
        if profile_id:
            click.echo(f"Using profile id from {id_path}", err=True)
        else:
            click.echo(
                f"No profile id file for '{name}' "
                f"({id_path}); "
                f"falling back to remote name-based lookup",
                err=True,
            )
    client = NextDNSClient(api_key)
    failures = []

    def fail(message):
        failures.append(message)
        click.echo(message, err=True)

    try:
        # Load and validate profile JSON BEFORE touching the remote API,
        # so a malformed file can never leak an empty bootstrap profile.
        with open(profile_file, "r") as f:
            profile_data = substitute(json.load(f), parse_vars(variables, var_files))

        # Support both raw API response {"data": {...}} and wrapped {"profile": {"data": {...}}}
        if "data" in profile_data:
            profile = profile_data["data"]
        elif "profile" in profile_data and "data" in profile_data["profile"]:
            profile = profile_data["profile"]["data"]
        else:
            raise ValueError("Invalid profile JSON format")
        check_no_security_tlds(profile)

        if not profile_id:
            if not name:
                raise ValueError("--name must be provided")
            for p in client.get_profiles():
                if p.get("name") == name:
                    profile_id = p["id"]
                    click.echo(f"Resolved profile '{name}' → {profile_id}", err=True)
                    break
            if not profile_id:
                if dry_run:
                    click.echo(
                        f"Would create profile '{name}' (skipped due to --dry-run)",
                        err=True,
                    )
                    sys.exit(PENDING_EXIT)
                profile_id = client.create_profile(name=name)
                click.echo(f"Created profile '{name}' → {profile_id}", err=True)

        if dry_run:
            current = client.get_profile(profile_id).get("data") or {}
            changes = plan_profile(current, profile)
            for line in changes:
                click.echo(line)
            click.echo("Dry-run complete - no changes made.")
            if changes:
                sys.exit(PENDING_EXIT)
            return

        click.echo(f"Updating profile {profile_id} using nested endpoints...")

        # Update sections using nested endpoints (in order)
        sections = ["security", "privacy", "parentalControl"]

        for section in sections:
            if section in profile:
                try:
                    section_data = profile[section].copy()

                    # Clean privacy blocklists metadata
                    if section == "privacy" and "blocklists" in section_data:
                        for blocklist in section_data["blocklists"]:
                            blocklist.pop("name", None)
                            blocklist.pop("website", None)
                            blocklist.pop("description", None)
                            blocklist.pop("entries", None)
                            blocklist.pop("updatedOn", None)

                    # ParentalControl: remove arrays, handle separately below
                    parental_services = None
                    parental_categories = None
                    if section == "parentalControl":
                        parental_services = section_data.pop("services", None)
                        parental_categories = section_data.pop("categories", None)

                    client._api_call(
                        "PATCH",
                        f"/profiles/{profile_id}/{section}",
                        data=section_data,
                    )
                    click.echo(f"  ✓ Updated {section}")

                    # Update parentalControl arrays using dedicated endpoints
                    if section == "parentalControl":
                        if parental_categories is not None:
                            try:
                                client._api_call(
                                    "PUT",
                                    f"/profiles/{profile_id}/parentalControl/categories",
                                    data=parental_categories,
                                )
                                click.echo("  ✓ Updated parentalControl/categories")
                            except Exception as e:
                                fail(f"  ✗ Failed to update parentalControl/categories: {e}")
                        if parental_services is not None:
                            try:
                                client._api_call(
                                    "PUT",
                                    f"/profiles/{profile_id}/parentalControl/services",
                                    data=parental_services,
                                )
                                click.echo("  ✓ Updated parentalControl/services")
                            except Exception as e:
                                fail(f"  ✗ Failed to update parentalControl/services: {e}")
                except Exception as e:
                    fail(f"  ✗ Failed to update {section}: {e}")

        # Update denylist
        if "denylist" in profile:
            desired_denylist = {
                entry["id"]
                for entry in profile["denylist"]
                if entry.get("active", True)
            }
            try:
                current_data = client._api_call(
                    "GET", f"/profiles/{profile_id}/denylist"
                )
                current_denylist = {
                    entry["id"] for entry in current_data.get("data", [])
                }
                inactive = {
                    entry["id"]
                    for entry in current_data.get("data", [])
                    if not entry.get("active", True)
                }

                to_add = desired_denylist - current_denylist
                to_activate = desired_denylist & inactive
                to_remove = current_denylist - desired_denylist

                if to_add or to_activate or to_remove:
                    click.echo("  Denylist changes:", err=True)
                    if to_add:
                        click.echo(f"    Adding: {sorted(to_add)}", err=True)
                    if to_activate:
                        click.echo(f"    Activating: {sorted(to_activate)}", err=True)
                    if to_remove:
                        click.echo(f"    Removing: {sorted(to_remove)}", err=True)

                for domain in to_add:
                    client._api_call(
                        "POST",
                        f"/profiles/{profile_id}/denylist",
                        data={"id": domain, "active": True},
                    )

                for domain in to_activate:
                    client._api_call(
                        "PATCH",
                        f"/profiles/{profile_id}/denylist/{domain}",
                        data={"active": True},
                    )

                for domain in to_remove:
                    client._api_call(
                        "DELETE", f"/profiles/{profile_id}/denylist/{domain}"
                    )

                click.echo(
                    f"  ✓ Updated denylist (+{len(to_add)} ~{len(to_activate)} -{len(to_remove)})"
                )
            except Exception as e:
                fail(f"  ✗ Failed to update denylist: {e}")

        # Update allowlist
        if "allowlist" in profile:
            desired_allowlist = {
                entry["id"]
                for entry in profile["allowlist"]
                if entry.get("active", True)
            }
            try:
                current_data = client._api_call(
                    "GET", f"/profiles/{profile_id}/allowlist"
                )
                current_allowlist = {
                    entry["id"] for entry in current_data.get("data", [])
                }
                inactive = {
                    entry["id"]
                    for entry in current_data.get("data", [])
                    if not entry.get("active", True)
                }

                to_add = desired_allowlist - current_allowlist
                to_activate = desired_allowlist & inactive
                to_remove = current_allowlist - desired_allowlist

                if to_add or to_activate or to_remove:
                    click.echo("  Allowlist changes:", err=True)
                    if to_add:
                        click.echo(f"    Adding: {sorted(to_add)}", err=True)
                    if to_activate:
                        click.echo(f"    Activating: {sorted(to_activate)}", err=True)
                    if to_remove:
                        click.echo(f"    Removing: {sorted(to_remove)}", err=True)

                for domain in to_add:
                    client._api_call(
                        "POST",
                        f"/profiles/{profile_id}/allowlist",
                        data={"id": domain, "active": True},
                    )

                for domain in to_activate:
                    client._api_call(
                        "PATCH",
                        f"/profiles/{profile_id}/allowlist/{domain}",
                        data={"active": True},
                    )

                for domain in to_remove:
                    client._api_call(
                        "DELETE", f"/profiles/{profile_id}/allowlist/{domain}"
                    )

                click.echo(
                    f"  ✓ Updated allowlist (+{len(to_add)} ~{len(to_activate)} -{len(to_remove)})"
                )
            except Exception as e:
                fail(f"  ✗ Failed to update allowlist: {e}")

        # Update rewrites
        if "rewrites" in profile:
            desired_rewrites = [
                {"name": r["name"], "content": r["content"]}
                for r in profile["rewrites"]
            ]

            try:
                current_data = client._api_call(
                    "GET", f"/profiles/{profile_id}/rewrites"
                )
                current_rewrites = current_data.get("data", [])
                current_set = {(r["name"], r["content"]) for r in current_rewrites}
                desired_set = {(r["name"], r["content"]) for r in desired_rewrites}

                to_add = desired_set - current_set
                to_remove = current_set - desired_set

                # Build id lookup for removals
                id_lookup = {
                    (r["name"], r["content"]): r["id"] for r in current_rewrites
                }

                if to_add or to_remove:
                    click.echo("  Rewrite changes:", err=True)
                    if to_add:
                        click.echo(
                            f"    Adding: {sorted(to_add)}",
                            err=True,
                        )
                    if to_remove:
                        click.echo(
                            f"    Removing: {sorted(to_remove)}",
                            err=True,
                        )

                for name, content in to_add:
                    client._api_call(
                        "POST",
                        f"/profiles/{profile_id}/rewrites",
                        data={"name": name, "content": content},
                    )

                for name, content in to_remove:
                    rewrite_id = id_lookup.get((name, content))
                    if rewrite_id:
                        client._api_call(
                            "DELETE",
                            f"/profiles/{profile_id}/rewrites/{rewrite_id}",
                        )

                click.echo(
                    f"  ✓ Updated rewrites (+{len(to_add)} -{len(to_remove)})"
                )
            except Exception as e:
                fail(f"  ✗ Failed to update rewrites: {e}")

        # Update settings last
        if "settings" in profile:
            try:
                client._api_call(
                    "PATCH",
                    f"/profiles/{profile_id}/settings",
                    data=profile["settings"],
                )
                click.echo("  ✓ Updated settings")
            except Exception as e:
                fail(f"  ✗ Failed to update settings: {e}")

        if failures:
            click.echo(f"Error: {len(failures)} section(s) failed", err=True)
            sys.exit(1)
        else:
            click.echo("Profile updated successfully!")

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.command(name="export")
@click.option("--api-key", required=True, help="NextDNS API key")
@click.option(
    "--profile-id",
    default=None,
    help="Profile ID to export (required unless using --list-profiles)",
)
@click.option("--output", default=None, help="Output file (default: stdout)")
@click.option(
    "--list-profiles", is_flag=True, default=False, help="List all profiles and exit"
)
def export(api_key, profile_id, output, list_profiles):
    """Export profile configuration (filtered - no sensitive data)."""
    client = NextDNSClient(api_key)
    try:
        if list_profiles:
            profiles = client.get_profiles()
            click.echo("Available profiles:")
            for profile in profiles:
                click.echo(f"  {profile['id']}: {profile['name']}")
            sys.exit(0)

        if not profile_id:
            click.echo(
                "Error: --profile-id is required when not using --list-profiles",
                err=True,
            )
            sys.exit(1)

        out = client.export_profile_filtered(profile_id)

        if output:
            with open(output, "w") as f:
                f.write(out)
            click.echo(f"Exported filtered profile to {output}")
        else:
            click.echo(out)

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.command(name="export-raw")
@click.option("--api-key", required=True, help="NextDNS API key")
@click.option(
    "--profile-id",
    default=None,
    help="Profile ID to export (required unless using --list-profiles)",
)
@click.option("--output", default=None, help="Output file (default: stdout)")
@click.option(
    "--list-profiles", is_flag=True, default=False, help="List all profiles and exit"
)
def export_raw(api_key, profile_id, output, list_profiles):
    """Export complete profile configuration (raw API response)."""
    client = NextDNSClient(api_key)
    try:
        if list_profiles:
            profiles = client.get_profiles()
            click.echo("Available profiles:")
            for profile in profiles:
                click.echo(f"  {profile['id']}: {profile['name']}")
            sys.exit(0)

        if not profile_id:
            click.echo(
                "Error: --profile-id is required when not using --list-profiles",
                err=True,
            )
            sys.exit(1)

        out = client.export_profile_raw(profile_id)

        if output:
            with open(output, "w") as f:
                f.write(out)
            click.echo(f"Exported to {output}")
        else:
            click.echo(out)

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _resolve_profile_id(client: "NextDNSClient", name: str) -> str:
    for p in client.get_profiles():
        if p.get("name") == name:
            return p["id"]
    raise ValueError(f"No NextDNS profile named '{name}' found")


@cli.command(name="resolved-config")
@click.option("--api-key", required=True, help="NextDNS API key")
@click.option("--name", required=True, help="Profile name to look up")
@click.option(
    "--resolver",
    default=None,
    help=(
        "DNS resolver IP to use for the API host lookup (e.g. 1.1.1.1). "
        "Bypasses the system resolver — useful at boot before "
        "systemd-resolved is configured."
    ),
)
def resolved_config(api_key, name, resolver):
    """Print a systemd-resolved drop-in for the named profile."""
    if resolver:
        pin_dns(API_HOST, resolver)
    client = NextDNSClient(api_key)
    try:
        profile_id = _resolve_profile_id(client, name)
        host = f"{profile_id}.dns.nextdns.io"
        click.echo(
            "[Resolve]\n"
            f"DNS=45.90.28.0#{host}\n"
            f"DNS=2a07:a8c0::#{host}\n"
            f"DNS=45.90.30.0#{host}\n"
            f"DNS=2a07:a8c1::#{host}\n"
            "DNSOverTLS=yes"
        )
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.command(name="lookup-id")
@click.option("--api-key", required=True, help="NextDNS API key")
@click.option("--name", required=True, help="Profile name to look up")
@click.option(
    "--resolver",
    default=None,
    help=(
        "DNS resolver IP to use for the API host lookup (e.g. 1.1.1.1). "
        "Bypasses the system resolver — useful at boot before "
        "systemd-resolved is configured."
    ),
)
def lookup_id(api_key, name, resolver):
    """Print just the profile id for the named profile."""
    if resolver:
        pin_dns(API_HOST, resolver)
    client = NextDNSClient(api_key)
    try:
        click.echo(_resolve_profile_id(client, name))
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def main():
    cli(prog_name="nextdns-mgmt")


if __name__ == "__main__":
    main()
