"""Declarative sync operations: devices, folders, local device name, and cmd_sync."""

import os
import sys
import json
import logging
import traceback

import bcrypt

from utils import hash_password, get_client


# `declarative --dry-run` exits with this when it would change something, 0 when not.
PENDING_EXIT = 10
CHANGES = []


def _change(message):
    CHANGES.append(message)
    logging.info(message)


def _read(path):
    with open(os.path.expanduser(path)) as f:
        return f.read().strip()


def resolve_config(config):
    """Expand file-based keys into the inline shape the sync functions use.

    gui.usernameFile/passwordFile become username/password. With
    deviceDefinitionsFile (a JSON {name: deviceID} registry), `devices` is a
    list of names: it and every name in a folder's devices are looked up there,
    and an unknown name is an error before any write.
    """
    config = dict(config)
    gui = config.get("gui")
    if gui:
        gui = dict(gui)
        for key in ("username", "password"):
            path = gui.pop(f"{key}File", None)
            if path:
                gui[key] = _read(path)
        config["gui"] = gui
    registry_file = config.pop("deviceDefinitionsFile", None)
    if registry_file:
        with open(os.path.expanduser(registry_file)) as f:
            registry = json.load(f)
        names = list(config.get("devices") or [])
        for folder in (config.get("folders") or {}).values():
            names += folder.get("devices") or []
        unknown = sorted({n for n in names if n not in registry})
        if unknown:
            raise ValueError(f"devices not in {registry_file}: {', '.join(unknown)}")
        resolved = {n: registry[n] for n in dict.fromkeys(names)}
        # Without a `devices` list, existing peers are left alone; the registry
        # only resolves folder device names.
        config["devices" if "devices" in config else "deviceNames"] = resolved
    return config


def _local_device_id(client):
    return (client.get_system_status() or {}).get("myID")


def sync_devices(client, devices_config, dry_run=False):
    """
    Sync devices declaratively (add, update, remove).

    Args:
        client: SyncthingClient instance
        devices_config: Dict mapping device names to device IDs
        dry_run: If True, only show what would be changed
    """
    current_devices = {
        dev["deviceID"]: dev
        for dev in client.get_devices()
        if dev and isinstance(dev, dict) and "deviceID" in dev
    }
    configured_device_ids = set(devices_config.values())

    logging.info(f"  Syncing devices ({len(devices_config)} configured)...")

    # Add or update devices that are in config
    for device_name, device_id in devices_config.items():
        if device_id in current_devices:
            current_name = current_devices[device_id].get("name", "")
            if current_name != device_name:
                _change(f"    UPDATE: {current_name} -> {device_name} ({device_id[:7]}...)")
                if not dry_run:
                    client.update_device(device_id, {"name": device_name})
                    logging.info("      ✓ Device name updated")
                else:
                    logging.info("      [DRY-RUN] Would update device name")
            else:
                logging.info(
                    f"    OK: {device_name} ({device_id[:7]}...) already configured"
                )
        else:
            _change(f"    ADD: {device_name} ({device_id[:7]}...)")
            if not dry_run:
                client.add_device(device_id, device_name)
                logging.info("      ✓ Device added")
            else:
                logging.info("      [DRY-RUN] Would add device")

    # Remove devices that are in Syncthing but not in config; never this node.
    local_id = _local_device_id(client)
    for device_id, device in current_devices.items():
        if device_id not in configured_device_ids and device_id != local_id:
            device_name = device.get("name", "Unknown")
            _change(f"    REMOVE: {device_name} ({device_id[:7]}...)")
            if not dry_run:
                client.remove_device(device_id)
                logging.info("      ✓ Device removed")
            else:
                logging.info("      [DRY-RUN] Would remove device")


def sync_folders(client, folders_config, devices_config, dry_run=False):
    """
    Sync folders declaratively (add, update, remove).

    Args:
        client: SyncthingClient instance
        folders_config: Dict mapping folder IDs to folder configurations
        devices_config: Dict mapping device names to device IDs (for resolution)
        dry_run: If True, only show what would be changed
    """
    current_folders = {
        f["id"]: f
        for f in client.get_folders()
        if f and isinstance(f, dict) and "id" in f
    }
    configured_folder_ids = set(folders_config.keys())
    # Syncthing lists this node on every folder; leaving it out never converges.
    local_id = _local_device_id(client)

    # Build device name to ID mapping for resolving device references
    device_name_to_id = {name: dev_id for name, dev_id in devices_config.items()}

    logging.info(f"  Syncing folders ({len(folders_config)} configured)...")

    # Add or update folders that are in config
    for folder_id, folder_cfg in folders_config.items():
        # Resolve device names/IDs to device IDs
        configured_devices = folder_cfg.get("devices", [])
        resolved_device_ids = []
        for dev in configured_devices:
            # Check if it's a device name (exists in mapping) or already a device ID
            if dev in device_name_to_id:
                resolved_device_ids.append(device_name_to_id[dev])
            else:
                # Assume it's already a device ID
                resolved_device_ids.append(dev)

        if folder_id in current_folders:
            current_folder = current_folders[folder_id]
            current_label = current_folder.get("label", "")
            current_path = current_folder.get("path", "")
            current_devices = set(
                d.get("deviceID")
                for d in current_folder.get("devices", [])
                if d and isinstance(d, dict)
            )

            new_label = folder_cfg.get("label", folder_id)
            new_path = folder_cfg["path"]
            new_devices = set(resolved_device_ids)
            if local_id:
                new_devices.add(local_id)

            # Check if anything changed
            if (
                current_label != new_label
                or current_path != new_path
                or current_devices != new_devices
            ):
                _change(f"    UPDATE: {folder_id}")
                if not dry_run:
                    # Keep existing entries (encryptionPassword, introducedBy).
                    existing = {
                        d.get("deviceID"): d
                        for d in current_folder.get("devices", [])
                        if d and isinstance(d, dict)
                    }
                    devices_list = [
                        existing.get(dev_id, {"deviceID": dev_id})
                        for dev_id in sorted(new_devices)
                    ]
                    update_data = {
                        "label": new_label,
                        "path": new_path,
                        "devices": devices_list,
                    }
                    client.update_folder(folder_id, update_data)
                    logging.info("      ✓ Folder updated")
                else:
                    logging.info("      [DRY-RUN] Would update folder")
            else:
                logging.info(f"    OK: {folder_id} already configured")
        else:
            _change(f"    ADD: {folder_id}")
            if not dry_run:
                # Build device list for API
                devices_list = [{"deviceID": dev_id} for dev_id in resolved_device_ids]
                add_data = {
                    "id": folder_id,
                    "label": folder_cfg.get("label", folder_id),
                    "path": folder_cfg["path"],
                    "devices": devices_list,
                }
                client.add_folder(folder_id, add_data)
                logging.info("      ✓ Folder added")
            else:
                logging.info("      [DRY-RUN] Would add folder")

        # Sync per-folder ignore patterns; absent or null means unmanaged (keep .stignore).
        desired_ignores = folder_cfg.get("ignorePatterns")
        if desired_ignores is None:
            continue
        if dry_run and folder_id not in current_folders:
            current_ignores = []
        else:
            resp = client.get_folder_ignores(folder_id)
            current_ignores = (resp or {}).get("ignore") or []
        if current_ignores != desired_ignores:
            _change(f"    SET ignores: {folder_id}")
            if not dry_run:
                client.set_folder_ignores(folder_id, desired_ignores)
                logging.info("      ✓ Folder ignores updated")
            else:
                logging.info("      [DRY-RUN] Would update folder ignores")
        else:
            logging.info(f"    OK: {folder_id} ignores already configured")

    # Remove folders that are in Syncthing but not in config
    for folder_id, folder in current_folders.items():
        if folder_id not in configured_folder_ids:
            folder_label = folder.get("label", folder_id)
            _change(f"    REMOVE: {folder_label} ({folder_id})")
            if not dry_run:
                client.remove_folder(folder_id)
                logging.info("      ✓ Folder removed")
            else:
                logging.info("      [DRY-RUN] Would remove folder")


def sync_local_device_name(client, device_name: str, dry_run=False):
    """
    Sync the local device name.

    Args:
        client: SyncthingClient instance
        device_name: Desired name for this device
        dry_run: If True, only show what would be changed
    """
    logging.info("  Syncing local device name...")

    # Get local device ID
    system_status = client.get_system_status()
    local_device_id = system_status.get("myID")
    if not local_device_id:
        logging.error("    Could not determine local device ID")
        return

    # Get current device config
    devices = client.get_devices()
    local_device = None
    for dev in devices:
        if dev and isinstance(dev, dict) and dev.get("deviceID") == local_device_id:
            local_device = dev
            break

    if not local_device:
        logging.error(
            f"    Could not find local device config for ID {local_device_id[:7]}..."
        )
        return

    current_name = local_device.get("name", "")
    if current_name == device_name:
        logging.info(f"    OK: Local device name already set to '{device_name}'")
        return

    _change(f"    UPDATE: '{current_name}' -> '{device_name}' ({local_device_id[:7]}...)")
    if not dry_run:
        client.update_device(local_device_id, {"name": device_name})
        logging.info("      ✓ Local device name updated")
    else:
        logging.info("      [DRY-RUN] Would update local device name")


def _password_matches(password, remote_hash):
    """True when the server already holds this password (plain or bcrypt hash)."""
    if not remote_hash:
        return False
    if password.startswith("$2"):
        return password == remote_hash
    try:
        return bcrypt.checkpw(password.encode("utf-8"), remote_hash.encode("utf-8"))
    except ValueError:
        return False


def cmd_sync(base_url, api_key, config_xml, config_file, dry_run=False, restart=False):
    """Sync GUI credentials and devices from configuration file."""
    CHANGES.clear()
    try:
        # Load configuration
        with open(config_file, "r") as f:
            config = resolve_config(json.load(f))

        client = get_client(
            base_url=base_url,
            api_key=api_key,
            config_xml=config_xml,
            mode="declarative",
        )

        logging.info("Syncing Syncthing configuration...")

        # Sync local device name if present
        if "localDeviceName" in config and config["localDeviceName"]:
            sync_local_device_name(client, config["localDeviceName"], dry_run=dry_run)

        # Sync GUI credentials if present
        if "gui" in config and config["gui"] is not None:
            gui_config = config["gui"]
            username = gui_config.get("username") or None
            password = gui_config.get("password") or None

            if username or password:
                logging.info("  Updating GUI credentials...")

                # Hash password if needed
                password_hash = None
                if password:
                    # Check if it's already a bcrypt hash
                    if password.startswith("$2"):
                        password_hash = password
                        logging.info("    Using pre-hashed password")
                    else:
                        password_hash = hash_password(password)
                        logging.info("    Hashed plain text password with bcrypt")

                current = client.get_gui_config() or {}
                if username and username == current.get("user"):
                    username = None
                if password and _password_matches(password, current.get("password")):
                    password_hash = None
                if username is None and password_hash is None:
                    logging.info("    OK: GUI credentials already configured")
                else:
                    _change("    UPDATE: GUI credentials")
                    if not dry_run:
                        client.update_gui_config(
                            username=username, password_hash=password_hash
                        )
                        logging.info("    ✓ GUI credentials updated")

        # Sync devices if present (fully declarative - add and remove)
        if "devices" in config:
            sync_devices(client, config["devices"], dry_run=dry_run)

        # Sync folders if present (fully declarative - add and remove)
        if "folders" in config:
            devices_config = config.get("devices") or config.get("deviceNames") or {}
            sync_folders(client, config["folders"], devices_config, dry_run=dry_run)

        if dry_run:
            logging.info("")
            logging.info("Dry-run complete - no changes made")
            if CHANGES:
                sys.exit(PENDING_EXIT)
        else:
            logging.info("")
            logging.info("Sync complete!")

            if restart and CHANGES:
                logging.info("Restarting Syncthing...")
                client.restart_syncthing()
                logging.info("Restart initiated")

    except Exception as e:
        logging.error(f"Error: {e}")
        logging.info("\nFull traceback:")
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
