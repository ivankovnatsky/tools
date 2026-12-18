"""Sync logic for *arr services (Radarr, Sonarr, Lidarr, Prowlarr)."""

import copy
import os
import time

import click

from clients import ArrClient, ProwlarrClient


SECRET_KEYS = ("apiKey", "username", "password")
# Servarr APIs return secrets as this placeholder instead of their value.
MASKED = "********"

COMMAND_TIMEOUT = 120
COMMAND_POLL = 2
_COMMAND_RUNNING = {"queued", "started"}

# `sync --dry-run` exits with this when it would change something, 0 when not.
PENDING_EXIT = 10
CHANGES = []
# Problems the sync reports and goes past; any of them fails the run at its end.
ERRORS = []


def _change(message):
    CHANGES.append(message)
    click.echo(message, err=True)


def _error(message):
    ERRORS.append(message)
    click.echo(message, err=True)


def _update(name, parts):
    """An UPDATE row; one that only re-sends a masked secret is not a pending change.

    The server returns secrets masked, so they can't be compared and are re-sent
    with every apply.
    """
    message = f"  UPDATE: {name} ({', '.join(parts)})"
    if set(parts) <= {"password", "apiKey"}:
        click.echo(f"{message} [masked, re-sent on apply]", err=True)
    else:
        _change(message)


def resolve_secret_files(value):
    """Replace every `<key>File` (apiKey, username, password) with the file's contents."""
    if isinstance(value, list):
        return [resolve_secret_files(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for k, v in value.items():
        if k in {f"{s}File" for s in SECRET_KEYS}:
            if v:
                with open(os.path.expanduser(v)) as f:
                    out[k[: -len("File")]] = f.read().strip()
        else:
            out[k] = resolve_secret_files(v)
    return out


def _merge_fields(current_fields, new_fields):
    """Set our fields on the server's list; a Servarr PUT resets any field left out."""
    merged = [dict(f) for f in current_fields]
    by_name = {f.get("name"): f for f in merged}
    for field in new_fields:
        if field["name"] in by_name:
            by_name[field["name"]]["value"] = field["value"]
        else:
            merged.append(dict(field))
    return merged


def _unmasked(fields):
    """Drop fields still holding the server's masked secret placeholder."""
    return [f for f in fields if f["value"] != MASKED]


def _build_transmission_fields(config, category_field="movieCategory"):
    """Build the fields array for Transmission download client."""
    fields = [
        {"name": "host", "value": config.get("host", "localhost")},
        {"name": "port", "value": config.get("port", 9091)},
        {"name": "useSsl", "value": config.get("useSsl", False)},
        {"name": "urlBase", "value": config.get("urlBase", "/transmission/")},
        {"name": "username", "value": config["username"]},
        {"name": "password", "value": config["password"]},
        {"name": category_field, "value": config.get("category", "")},
        {"name": "addPaused", "value": config.get("addPaused", False)},
    ]
    return fields


def _sync_arr(service, config, dry_run, api_version=3):
    """Sync Radarr/Sonarr/Lidarr configuration."""
    title = service.capitalize()
    client = ArrClient(config["baseUrl"], config["apiKey"], api_version=api_version)

    click.echo("", err=True)
    click.echo(f"=== {title} Sync ===", err=True)

    # Sync host configuration (bind address, port, etc.)
    if "hostConfig" in config:
        click.echo("", err=True)
        click.echo("Syncing host configuration...", err=True)
        _sync_host_config(client, config["hostConfig"], dry_run)

    # Sync download clients
    if "downloadClients" in config:
        click.echo("", err=True)
        click.echo("Syncing download clients...", err=True)
        _sync_downloadclients(client, config["downloadClients"], service, dry_run)

    # Sync root folders (Lidarr requires name + profile IDs)
    if "rootFolders" in config:
        click.echo("", err=True)
        click.echo("Syncing root folders...", err=True)
        extra_kwargs = {}
        if service == "lidarr":
            quality_profiles = client.list_qualityprofiles()
            metadata_profiles = client.list_metadataprofiles()
            if quality_profiles:
                extra_kwargs["defaultQualityProfileId"] = quality_profiles[0]["id"]
            if metadata_profiles:
                extra_kwargs["defaultMetadataProfileId"] = metadata_profiles[0]["id"]
        _sync_rootfolders(client, config["rootFolders"], dry_run, **extra_kwargs)

    click.echo("", err=True)
    click.echo(f"{title} sync complete!", err=True)


def sync_radarr(config, dry_run=False):
    _sync_arr("radarr", config, dry_run)


def sync_lidarr(config, dry_run=False):
    _sync_arr("lidarr", config, dry_run, api_version=1)


def sync_sonarr(config, dry_run=False):
    _sync_arr("sonarr", config, dry_run)


def sync_prowlarr(config, dry_run=False):
    """Sync Prowlarr configuration."""
    client = ProwlarrClient(config["baseUrl"], config["apiKey"])

    click.echo("", err=True)
    click.echo("=== Prowlarr Sync ===", err=True)

    # Sync host configuration (bind address, port, etc.)
    if "hostConfig" in config:
        click.echo("", err=True)
        click.echo("Syncing host configuration...", err=True)
        _sync_host_config(client, config["hostConfig"], dry_run)

    # Sync indexers
    if "indexers" in config:
        click.echo("", err=True)
        click.echo("Syncing indexers...", err=True)
        _sync_indexers(client, config["indexers"], dry_run)

    # Sync applications
    if "applications" in config:
        click.echo("", err=True)
        click.echo("Syncing applications...", err=True)
        _sync_applications(client, config["applications"], dry_run)

        # Prowlarr's own sync skips app indexers whose only change is
        # Prowlarr's API key, leaving them failing with 401 after a key change.
        click.echo("", err=True)
        click.echo("Forcing app indexer sync...", err=True)
        if not dry_run:
            _wait_for_command(client, client.sync_app_indexers(), "app indexer sync")
            _check_apps_reachable(config["applications"])

    click.echo("", err=True)
    click.echo("Prowlarr sync complete!", err=True)


def _app_implementation(name):
    name_lower = name.lower()
    if "radarr" in name_lower:
        return "Radarr"
    if "lidarr" in name_lower:
        return "Lidarr"
    return "Sonarr"


def _check_apps_reachable(apps):
    """Each enabled app Prowlarr syncs to must answer its system status."""
    for app in apps:
        # Prowlarr derives an app's enablement from syncLevel alone.
        if app.get("enable", True) is False or app.get("syncLevel") == "disabled":
            continue
        name = app["name"]
        if app.get("apiKey") == MASKED:
            click.echo(f"  SKIP: {name} reachability (apiKey is the masked placeholder)", err=True)
            continue
        api_version = 1 if _app_implementation(name) == "Lidarr" else 3
        client = ArrClient(app["baseUrl"], app["apiKey"], timeout=15, api_version=api_version)
        try:
            client.system_status()
        except Exception as e:
            _error(f"  ERROR: {name} not reachable at {app['baseUrl']}: {e}")
        else:
            click.echo(f"  OK: {name} reachable", err=True)


def _wait_for_command(client, command, what):
    """Wait for a queued Prowlarr command; anything but `completed` is an error.

    Prowlarr catches an unreachable app inside the command, which still completes.
    """
    deadline = time.monotonic() + COMMAND_TIMEOUT
    status = (command or {}).get("status")
    while status in _COMMAND_RUNNING and time.monotonic() < deadline:
        time.sleep(COMMAND_POLL)
        command = client.get_command(command["id"])
        status = command.get("status")
    if status == "completed":
        return
    if status in _COMMAND_RUNNING:
        _error(f"  ERROR: {what} still {status} after {COMMAND_TIMEOUT}s")
    else:
        detail = (command or {}).get("exception") or (command or {}).get("message") or ""
        _error(f"  ERROR: {what} {status or 'not queued'}{f': {detail}' if detail else ''}")


def _sync_host_config(client, desired_config: dict, dry_run: bool):
    """Sync host configuration (bind address, port, etc.)."""
    current_config = client.get_host_config()

    # Check if update needed
    needs_update = False
    update_parts = []

    # Check bind address
    if "bindAddress" in desired_config:
        current_bind = current_config.get("bindAddress", "*")
        desired_bind = desired_config["bindAddress"]
        if current_bind != desired_bind:
            needs_update = True
            update_parts.append(f"bindAddress: {current_bind} -> {desired_bind}")

    if needs_update:
        _change(f"  UPDATE: host config ({', '.join(update_parts)})")
        if not dry_run:
            # Update only the fields we want to change, preserve rest
            update_data = current_config.copy()
            if "bindAddress" in desired_config:
                update_data["bindAddress"] = desired_config["bindAddress"]
            client.update_host_config(update_data)
    else:
        click.echo("  OK: host config (no changes)", err=True)


def _sync_downloadclients(
    client: ArrClient, desired_clients: list, service_type: str, dry_run: bool
):
    """Sync download clients for Radarr or Sonarr."""
    current_clients = {dc["name"]: dc for dc in client.list_downloadclients()}
    desired_clients_map = {dc["name"]: dc for dc in desired_clients}

    category_fields = {
        "radarr": "movieCategory",
        "sonarr": "tvCategory",
        "lidarr": "musicCategory",
    }
    category_field = category_fields.get(service_type, "movieCategory")

    for name, desired in desired_clients_map.items():
        if name in current_clients:
            current = current_clients[name]

            # Check if update needed
            needs_update = False
            update_parts = []

            # Build new fields
            new_fields = _build_transmission_fields(desired, category_field)

            # Compare fields (skip password comparison if masked)
            current_fields = {f["name"]: f for f in current.get("fields", [])}
            for field in new_fields:
                field_name = field["name"]
                if field_name == "password":
                    if desired["password"] != MASKED:
                        needs_update = True
                        update_parts.append("password")
                elif field_name in current_fields:
                    if field["value"] != current_fields[field_name].get("value"):
                        needs_update = True
                        update_parts.append(field_name)

            if needs_update:
                _update(name, update_parts)
                if not dry_run:
                    # Build full update payload
                    update_data = current.copy()
                    update_data["fields"] = _merge_fields(
                        current.get("fields", []), _unmasked(new_fields)
                    )
                    client.update_downloadclient(current["id"], update_data)
            else:
                click.echo(f"  OK: {name} (no changes)", err=True)
        else:
            _change(f"  CREATE: {name}")
            if not dry_run:
                # Build create payload
                create_data = {
                    "enable": desired.get("enable", True),
                    "protocol": "torrent",
                    "priority": desired.get("priority", 1),
                    "removeCompletedDownloads": desired.get(
                        "removeCompletedDownloads", True
                    ),
                    "removeFailedDownloads": desired.get("removeFailedDownloads", True),
                    "name": name,
                    "fields": _build_transmission_fields(desired, category_field),
                    "implementationName": "Transmission",
                    "implementation": "Transmission",
                    "configContract": "TransmissionSettings",
                    "tags": [],
                }
                client.create_downloadclient(create_data)


def _sync_rootfolders(
    client: ArrClient, desired_folders: list, dry_run: bool, **extra_kwargs
):
    """Sync root folders (declarative - delete unmanaged, create missing)."""
    current_folders = {rf["path"]: rf for rf in client.list_rootfolders()}
    desired_folders_set = set(desired_folders)

    # Delete root folders not in desired config
    for path, current in current_folders.items():
        if path not in desired_folders_set:
            _change(f"  DELETE: {path} (not in config)")
            if not dry_run:
                client.delete_rootfolder(current["id"])

    # Create missing root folders
    for desired_path in desired_folders:
        if desired_path in current_folders:
            click.echo(f"  OK: {desired_path} (already exists)", err=True)
        else:
            _change(f"  CREATE: {desired_path}")
            if not dry_run:
                if extra_kwargs:
                    name = desired_path.rstrip("/").rsplit("/", 1)[-1] or desired_path
                    client.create_rootfolder(desired_path, name=name, **extra_kwargs)
                else:
                    client.create_rootfolder(desired_path)


def _sync_applications(client: ProwlarrClient, desired_apps: list, dry_run: bool):
    """Sync Prowlarr applications."""
    current_apps = {app["name"]: app for app in client.list_applications()}
    desired_apps_map = {app["name"]: app for app in desired_apps}

    # Delete applications not in desired config
    for name, current in current_apps.items():
        if name not in desired_apps_map:
            _change(f"  DELETE: {name} (not in config)")
            if not dry_run:
                client.delete_application(current["id"])

    for name, desired in desired_apps_map.items():
        if name in current_apps:
            current = current_apps[name]

            # Check if update needed
            needs_update = False
            update_parts = []

            # Build fields
            new_fields = [
                {
                    "name": "prowlarrUrl",
                    "value": desired.get("prowlarrUrl", "http://localhost:9696"),
                },
                {"name": "baseUrl", "value": desired["baseUrl"]},
                {"name": "apiKey", "value": desired["apiKey"]},
                {"name": "syncCategories", "value": desired.get("syncCategories", [])},
            ]

            # Compare fields (skip apiKey if masked)
            current_fields = {f["name"]: f for f in current.get("fields", [])}
            for field in new_fields:
                field_name = field["name"]
                if field_name == "apiKey":
                    if desired["apiKey"] != MASKED:
                        needs_update = True
                        update_parts.append("apiKey")
                elif field_name in current_fields:
                    if field["value"] != current_fields[field_name].get("value"):
                        needs_update = True
                        update_parts.append(field_name)

            # Check syncLevel
            if desired.get("syncLevel", "fullSync") != current.get("syncLevel"):
                needs_update = True
                update_parts.append("syncLevel")

            if needs_update:
                _update(name, update_parts)
                if not dry_run:
                    update_data = current.copy()
                    update_data["syncLevel"] = desired.get("syncLevel", "fullSync")
                    update_data["fields"] = _merge_fields(
                        current.get("fields", []), _unmasked(new_fields)
                    )
                    client.update_application(current["id"], update_data)
            else:
                click.echo(f"  OK: {name} (no changes)", err=True)
        else:
            _change(f"  CREATE: {name}")
            if not dry_run:
                implementation = _app_implementation(name)
                create_data = {
                    "syncLevel": desired.get("syncLevel", "fullSync"),
                    "enable": desired.get("enable", True),
                    "name": name,
                    "fields": [
                        {
                            "name": "prowlarrUrl",
                            "value": desired.get(
                                "prowlarrUrl", "http://localhost:9696"
                            ),
                        },
                        {"name": "baseUrl", "value": desired["baseUrl"]},
                        {"name": "apiKey", "value": desired["apiKey"]},
                        {
                            "name": "syncCategories",
                            "value": desired.get("syncCategories", []),
                        },
                    ],
                    "implementationName": implementation,
                    "implementation": implementation,
                    "configContract": f"{implementation}Settings",
                    "tags": [],
                }
                client.create_application(create_data)


def _sync_indexers(client: ProwlarrClient, desired_indexers: list, dry_run: bool):
    """Sync Prowlarr indexers."""
    current_indexers = {idx["name"]: idx for idx in client.list_indexers()}
    desired_indexers_map = {idx["name"]: idx for idx in desired_indexers}

    # Build schema lookup for creating indexers from local definitions
    schema_map = {}
    if any(name not in current_indexers for name in desired_indexers_map):
        schema_map = {s["definitionName"]: s for s in client.list_indexer_schema()}

    # Delete indexers not in desired config
    for name, current in current_indexers.items():
        if name not in desired_indexers_map:
            _change(f"  DELETE: {name} (not in config)")
            if not dry_run:
                client.delete_indexer(current["id"])

    # Create or update indexers from desired config
    for name, desired in desired_indexers_map.items():
        if name in current_indexers:
            current = current_indexers[name]

            # Check if update needed
            needs_update = False
            update_parts = []

            # Check enable status
            if desired.get("enable", True) != current.get("enable"):
                needs_update = True
                update_parts.append(
                    f"enable: {current.get('enable')} -> {desired.get('enable', True)}"
                )

            # Check priority
            if desired.get("priority", 25) != current.get("priority"):
                needs_update = True
                update_parts.append(
                    f"priority: {current.get('priority')} -> {desired.get('priority', 25)}"
                )

            # Check credentials (skip masked values)
            current_fields = {f["name"]: f for f in current.get("fields", [])}
            if "username" in desired:
                current_username = current_fields.get("username", {}).get("value")
                if current_username != desired["username"]:
                    needs_update = True
                    update_parts.append("username")
            if "password" in desired and desired["password"] != MASKED:
                needs_update = True
                update_parts.append("password")

            if needs_update:
                _update(name, update_parts)
                if not dry_run:
                    update_data = current.copy()
                    update_data["enable"] = desired.get("enable", True)
                    update_data["priority"] = desired.get("priority", 25)
                    # Update credential fields if present
                    credentials = [
                        {"name": key, "value": desired[key]}
                        for key in ("username", "password")
                        if key in desired and desired[key] != MASKED
                    ]
                    if credentials:
                        update_data["fields"] = _merge_fields(
                            update_data.get("fields", []), credentials
                        )
                    client.update_indexer(current["id"], update_data)
            else:
                click.echo(f"  OK: {name} (no changes)", err=True)
        else:
            # Create new indexer
            if "definitionName" not in desired:
                _error(f"  ERROR: {name} (missing definitionName - required for creation)")
                continue

            _change(f"  CREATE: {name} (definitionName: {desired['definitionName']})")
            if not dry_run:
                # Use schema to get correct implementation for this indexer
                schema = schema_map.get(desired["definitionName"])
                if schema:
                    create_data = copy.deepcopy(schema)
                    create_data["name"] = name
                    create_data["enable"] = desired.get("enable", True)
                    create_data["priority"] = desired.get("priority", 25)
                    create_data["appProfileId"] = 1
                    # Set credential fields from desired config
                    fields_map = {f["name"]: f for f in create_data.get("fields", [])}
                    if "username" in desired and "username" in fields_map:
                        fields_map["username"]["value"] = desired["username"]
                    if "password" in desired and "password" in fields_map:
                        fields_map["password"]["value"] = desired["password"]
                    create_data["fields"] = list(fields_map.values())
                else:
                    # Fallback: Cardigann for public indexers
                    fields = [
                        {"name": "definitionFile", "value": desired["definitionName"]}
                    ]
                    if "username" in desired:
                        fields.append(
                            {"name": "username", "value": desired["username"]}
                        )
                    if "password" in desired:
                        fields.append(
                            {"name": "password", "value": desired["password"]}
                        )
                    create_data = {
                        "definitionName": desired["definitionName"],
                        "name": name,
                        "enable": desired.get("enable", True),
                        "priority": desired.get("priority", 25),
                        "appProfileId": 1,
                        "protocol": "torrent",
                        "implementationName": "Cardigann",
                        "implementation": "Cardigann",
                        "configContract": "CardigannSettings",
                        "fields": fields,
                    }
                client.create_indexer(create_data)
