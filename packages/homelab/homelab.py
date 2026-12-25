#!/usr/bin/env python3
"""Manage homelab machines (power on/off, Wake-on-LAN, FileVault unlock).

Machines come from ~/.config/homelab/config.json ($HOMELAB_CONFIG overrides):

    {
      "server": "nas",
      "wake": "desktop",
      "broadcast": ["192.0.2.255"],
      "gatusPort": 8080,
      "machines": {
        "nas": {"ip": "192.0.2.10", "user": "jane"},
        "desktop": {
          "ip": "192.0.2.11",
          "user": "jane",
          "mac": "00:00:5e:00:53:01",
          "powerOff": "sudo poweroff"
        }
      }
    }

"server" is the FileVault Mac that serves DNS and Gatus: `on` unlocks it, and it
is the default for `off`. "wake" is the default for `wol`.
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import click

RETRY_INTERVAL = 2  # seconds between retries
SERVICE_CHECK_TIMEOUT = 60  # max seconds to wait for services
SSH_TIMEOUT = 10  # seconds for SSH connection timeout
MAX_UNLOCK_ATTEMPTS = 3  # max FileVault unlock attempts
SKIP_AUTO_SHUTDOWN_FILE = "/tmp/skip-auto-shutdown"


def load_config() -> dict:
    """Read the machines config, or exit with a usable message."""
    path = Path(
        os.environ.get("HOMELAB_CONFIG") or Path.home() / ".config/homelab/config.json"
    )
    try:
        cfg = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"cannot read homelab config {path}: {exc}")
    machines = cfg.get("machines") if isinstance(cfg, dict) else None
    if not isinstance(machines, dict) or not machines:
        raise click.ClickException(f"no machines in homelab config {path}")
    for name, info in machines.items():
        if not isinstance(info, dict) or not info.get("ip") or not info.get("user"):
            raise click.ClickException(f"{path}: machine '{name}' needs ip and user")
    return cfg


def find_machine(cfg: dict, name: str | None, default_key: str) -> tuple[str, dict]:
    """The named machine, or the one the config's ``default_key`` points at."""
    wanted = name or cfg.get(default_key)
    if not wanted:
        raise click.ClickException(
            f"name a machine, or set '{default_key}' in the homelab config"
        )
    for known, info in cfg["machines"].items():
        if known.lower() == wanted.lower():
            return known, info
    raise click.ClickException(
        f"unknown machine '{wanted}', known: {', '.join(cfg['machines'])}"
    )


def server(cfg: dict) -> dict:
    """The machine the config's "server" key names."""
    return find_machine(cfg, None, "server")[1]


def send_wol_packet(
    mac: str, broadcast_ips: list[str] | None = None, port: int = 9
) -> None:
    """Construct and broadcast a Wake-on-LAN magic packet."""
    clean_mac = mac.replace(":", "").replace("-", "").replace(".", "")
    if len(clean_mac) != 12:
        raise ValueError(f"Invalid MAC address: {mac}")
    packet = bytes.fromhex("F" * 12 + clean_mac * 16)

    targets = broadcast_ips or ["255.255.255.255"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in targets:
            try:
                s.sendto(packet, (target, port))
            except OSError as e:
                click.echo(
                    f"  Warning: failed to send to {target}:{port}: {e}", err=True
                )


def is_host_pingable(ip: str, timeout: int = 1) -> bool:
    """Check if host responds to ICMP ping."""
    result = subprocess.run(
        ["ping", "-c", "1", "-W", str(timeout), ip],
        capture_output=True,
    )
    return result.returncode == 0


def is_ssh_accessible(user: str, ip: str, timeout: int = 3) -> bool:
    """Check if host accepts SSH connections."""
    result = subprocess.run(
        [
            "ssh",
            "-o",
            f"ConnectTimeout={timeout}",
            "-o",
            "BatchMode=yes",
            f"{user}@{ip}",
            "echo ok",
        ],
        capture_output=True,
    )
    return result.returncode == 0


def ssh_run(
    command: str,
    ip: str,
    user: str,
    timeout: int = SSH_TIMEOUT,
    batch_mode: bool = False,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run SSH command on target host with standard options."""
    ssh_args = [
        "ssh",
        "-o",
        f"ConnectTimeout={timeout}",
    ]
    if batch_mode:
        ssh_args.extend(["-o", "BatchMode=yes"])
    ssh_args.append(f"{user}@{ip}")
    ssh_args.append(command)
    return subprocess.run(
        ssh_args, capture_output=capture_output, text=True, check=False
    )


def services_to_check(cfg: dict) -> list[tuple[str, str]]:
    """The (name, command) checks for the server's DNS and, when set, Gatus."""
    ip = server(cfg)["ip"]
    checks = [("DNS", f"dig @{ip} example.com +short +timeout=2")]
    if cfg.get("gatusPort"):
        checks.append(
            (
                "Gatus",
                "curl -s -o /dev/null -w '%{http_code}' --connect-timeout 2 "
                f"http://{ip}:{cfg['gatusPort']}",
            )
        )
    return checks


def read_tty(prompt: str) -> str:
    """Read from /dev/tty to avoid stdin issues after SSH."""
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        with open("/dev/tty", "r") as tty:
            return tty.readline().strip()
    except OSError:
        return input(prompt).strip()


def print_gatus_status(ip: str, port: int) -> None:
    """Print the latest result of every Gatus endpoint on the server."""
    url = f"http://{ip}:{port}/api/v1/endpoints/statuses"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            endpoints = json.load(resp)
    except (OSError, ValueError) as exc:
        click.echo(f"  (gatus unreachable: {exc})")
        return
    for ep in sorted(endpoints, key=lambda e: (e["group"], e["name"])):
        results = ep.get("results") or []
        if not results:
            state = "WAIT"
        elif results[-1]["success"]:
            state = "UP"
        else:
            state = "DOWN"
        click.echo(f"  {state:<4} {ep['group']}/{ep['name']}")


def check_service(name: str, command: str) -> bool:
    """Check if a service is responding."""
    result = subprocess.run(command, shell=True, capture_output=True, text=True)
    if name == "DNS":
        return result.returncode == 0 and result.stdout.strip() != ""
    elif name == "Gatus":
        return result.stdout.strip() == "200"
    return result.returncode == 0


def wait_for_services(cfg: dict) -> bool:
    """Wait for all server services to be ready."""
    click.echo("Waiting for services to come up...")
    start_time = time.time()
    ready_services: set[str] = set()
    services = services_to_check(cfg)

    while time.time() - start_time < SERVICE_CHECK_TIMEOUT:
        pending = []
        for name, command in services:
            if name in ready_services:
                continue
            if check_service(name, command):
                click.echo(f"  ✓ {name} is ready")
                ready_services.add(name)
            else:
                pending.append(name)

        if not pending:
            click.echo("All services are ready!")
            return True

        click.echo(f"  Waiting for: {', '.join(pending)}...")
        time.sleep(RETRY_INTERVAL)

    click.echo("Timeout waiting for services.")
    return False


def wait_for_host(ip: str, timeout: int = 60, interval: int = 2) -> bool:
    """Poll ping until host comes online."""
    start_time = time.time()
    attempt = 1
    while time.time() - start_time < timeout:
        if is_host_pingable(ip):
            return True
        click.echo(f"  Waiting for {ip} to respond... (attempt {attempt})")
        time.sleep(interval)
        attempt += 1
    return False


def is_filevault_locked(ip: str, user: str) -> bool:
    """Check if the server is still in FileVault lock state."""
    result = ssh_run(
        "echo ok", ip, user, timeout=5, batch_mode=True, capture_output=True
    )
    if result.returncode == 0:
        return False
    combined = result.stdout + result.stderr
    return "locked" in combined.lower()


def power_on_server(cfg: dict) -> int:
    """Unlock and connect to the server."""
    name, info = find_machine(cfg, None, "server")
    ip, user = info["ip"], info["user"]
    if not wait_for_host(ip, timeout=30):
        click.echo(f"Error: {name} ({ip}) is unreachable on network.")
        return 1

    for attempt in range(1, MAX_UNLOCK_ATTEMPTS + 1):
        if attempt > 1:
            click.echo(
                f"\nRetrying unlock... (attempt {attempt}/{MAX_UNLOCK_ATTEMPTS})"
            )
        else:
            click.echo(f"Attempting to unlock {name} at {ip}...")

        ssh_run("echo 'Connected'", ip, user)
        time.sleep(2)

        if not is_filevault_locked(ip, user):
            break

        click.echo("Unlock failed (wrong password?).")
    else:
        click.echo(f"Failed to unlock after {MAX_UNLOCK_ATTEMPTS} attempts.")
        return 1

    click.echo(f"Waiting for {name} to boot...")
    time.sleep(RETRY_INTERVAL)

    attempt = 1
    while True:
        result = ssh_run(
            "echo 'Connected'", ip, user, batch_mode=True, capture_output=True
        )
        if result.returncode == 0:
            break
        click.echo(f"Waiting for SSH... (attempt {attempt})")
        time.sleep(RETRY_INTERVAL)
        attempt += 1

    click.echo(f"{name} is now unlocked and accessible.")

    response = read_tty("Open Screen Sharing? [Y/n] ")
    if response.lower() not in ("n", "no"):
        subprocess.run(
            [
                "osascript",
                "-e",
                f"""
                tell application "Screen Sharing"
                    activate
                    open location "vnc://{user}@{ip}"
                end tell

                delay 2
                tell application "System Events"
                    tell process "Screen Sharing"
                        set frontmost to true
                        key code 125
                        keystroke return
                    end tell
                end tell
                """,
            ],
            check=False,
        )
    else:
        click.echo("Skipping Screen Sharing.")

    read_tty(f"Press Enter after unlocking {name} via Screen Sharing... ")
    subprocess.run(["dns", ip], check=False)

    wait_for_services(cfg)

    if cfg.get("gatusPort"):
        click.echo("\nMonitor status:")
        print_gatus_status(ip, cfg["gatusPort"])
    return 0


def power_off_machine(cfg: dict, target: str | None) -> int:
    """Power off a homelab machine."""
    name, info = find_machine(cfg, target, "server")
    ip = info["ip"]

    if name.lower() == str(cfg.get("server", "")).lower():
        click.echo(f"Clearing local DNS settings before shutting down {name}...")
        subprocess.run(["dns", "clear"], check=False)

    click.echo(f"Shutting down {name} at {ip}...")
    ssh_run(info.get("powerOff", "sudo shutdown -h now"), ip, info["user"])
    click.echo(f"{name} shutdown initiated.")
    return 0


@click.group(invoke_without_command=True)
@click.pass_context
def main(ctx: click.Context) -> None:
    """Manage homelab machines (power on/off, Wake-on-LAN, status)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(status)


@main.command()
@click.argument("machine", required=False)
@click.option("--mac", default=None, help="Custom MAC address to send packet to.")
@click.option(
    "--broadcast", "-b", multiple=True, help="Broadcast IP addresses to send packet to."
)
@click.option(
    "--wait/--no-wait", "-w", default=True, help="Wait for host to respond to ping."
)
@click.option(
    "--timeout",
    "-t",
    default=60,
    type=int,
    help="Timeout in seconds when waiting for host.",
)
def wol(
    machine: str | None,
    mac: str | None,
    broadcast: tuple[str, ...],
    wait: bool,
    timeout: int,
) -> None:
    """Send Wake-on-LAN magic packet to wake a machine (default: "wake")."""
    cfg = load_config()
    machine, m_info = find_machine(cfg, machine, "wake")
    target_mac = mac or m_info.get("mac")
    target_ip = m_info.get("ip")

    if not target_mac:
        click.echo(f"Error: No MAC address known for machine '{machine}'. Use --mac.")
        sys.exit(1)

    click.echo(f"Sending WoL magic packet to {machine} ({target_mac})...")
    send_wol_packet(target_mac, list(broadcast) or cfg.get("broadcast"))
    click.echo("✓ Magic packet broadcasted.")

    if wait and target_ip:
        click.echo(f"Waiting for {machine} ({target_ip}) to come online...")
        if wait_for_host(target_ip, timeout=timeout):
            click.echo(f"✓ {machine} ({target_ip}) is UP and responding to ping!")
        else:
            click.echo(
                f"✗ Timeout waiting for {machine} ({target_ip}) after {timeout}s."
            )
            sys.exit(1)


@main.command()
def status() -> None:
    """Show live status of all homelab machines."""
    machines = load_config()["machines"]
    click.echo("Homelab Machines Status:")
    for name, info in machines.items():
        ip = info["ip"]
        user = info["user"]
        mac_str = f" ({info['mac']})" if info.get("mac") else ""
        ping_ok = is_host_pingable(ip)
        if ping_ok:
            ssh_ok = is_ssh_accessible(user, ip)
            ssh_str = "✓ SSH ready" if ssh_ok else "✗ SSH locked/down"
            click.echo(f"  ● {name:<6} {ip:<15}{mac_str:<22} : UP ({ssh_str})")
        else:
            click.echo(f"  ○ {name:<6} {ip:<15}{mac_str:<22} : OFFLINE")


@main.command()
def on() -> None:
    """Power on and unlock the server."""
    sys.exit(power_on_server(load_config()))


@main.command()
@click.argument("machine", required=False)
def off(machine: str | None) -> None:
    """Power off a machine (default: "server")."""
    sys.exit(power_off_machine(load_config(), machine))


@main.command()
@click.argument(
    "message", default="System is shutting down in 10 minutes", required=False
)
def notify(message: str) -> None:
    """Send a local system notification (macOS/Linux)."""
    if sys.platform == "darwin":
        subprocess.run(
            [
                "osascript",
                "-e",
                f'display notification "{message}" with title "Homelab"',
            ],
            check=False,
        )
    else:
        # On Linux, broadcast to all terminals
        subprocess.run(["wall", message], check=False)

        # Attempt KDE Plasma / Desktop notification
        try:
            import os
            import pwd

            # Find the primary user (UID 1000) dynamically
            pw = pwd.getpwuid(1000)
            uid = pw.pw_uid
            username = pw.pw_name

            if os.geteuid() == 0:
                # If running as root (systemd timer), drop to primary user and set DBUS
                cmd = [
                    "su",
                    "-",
                    username,
                    "-c",
                    f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus notify-send 'Homelab' '{message}'",
                ]
                subprocess.run(cmd, check=False, timeout=5)
            else:
                # If already running as user
                env = os.environ.copy()
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
                subprocess.run(
                    ["notify-send", "Homelab", message], env=env, check=False, timeout=5
                )
        except Exception:
            pass


@main.command()
@click.option(
    "--force",
    is_flag=True,
    help="Force immediate shutdown (skips graceful macOS/KDE dialogs).",
)
def shutdown(force: bool) -> None:
    """Safely shut down the current local machine."""
    click.echo("Initiating local shutdown...")
    if sys.platform == "darwin":
        if not force:
            click.echo("Using graceful shutdown via Apple Events...")
            try:
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        'tell application "loginwindow" to «event aevtrsdn»',
                    ],
                    check=True,
                )
            except Exception:
                click.echo(
                    "Failed to trigger macOS GUI shutdown, falling back to forceful shutdown..."
                )
                subprocess.run(["/sbin/shutdown", "-h", "now"], check=False)
        else:
            click.echo("Using forceful shutdown...")
            subprocess.run(["/sbin/shutdown", "-h", "now"], check=False)
    else:
        if not force:
            click.echo("Using graceful shutdown via KDE Plasma D-Bus...")
            try:
                import pwd

                pw = pwd.getpwuid(1000)
                uid = pw.pw_uid
                username = pw.pw_name

                if os.geteuid() == 0:
                    cmd = [
                        "su",
                        "-",
                        username,
                        "-c",
                        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus qdbus org.kde.ksmserver /KSMServer logout 0 2 2",
                    ]
                    subprocess.run(cmd, check=True)
                else:
                    env = os.environ.copy()
                    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
                    cmd = [
                        "qdbus",
                        "org.kde.ksmserver",
                        "/KSMServer",
                        "logout",
                        "0",
                        "2",
                        "2",
                    ]
                    subprocess.run(cmd, env=env, check=True)
            except Exception:
                click.echo(
                    "Failed to trigger KDE dialog, falling back to 1 minute timeout..."
                )
                try:
                    subprocess.run(
                        [
                            "shutdown",
                            "-h",
                            "+1",
                            "Graceful shutdown in 1 minute. Use 'shutdown -c' to cancel.",
                        ],
                        check=False,
                    )
                except FileNotFoundError:
                    click.echo(
                        "shutdown command not found in PATH, using systemctl poweroff..."
                    )
                    subprocess.run(["systemctl", "poweroff"], check=False)
        else:
            click.echo("Using forceful shutdown...")
            try:
                subprocess.run(["shutdown", "-h", "now"], check=False)
            except FileNotFoundError:
                subprocess.run(["systemctl", "poweroff"], check=False)


@main.command(name="auto-notify")
@click.pass_context
def auto_notify(ctx: click.Context) -> None:
    """Send auto-shutdown notification (honors skip file)."""
    if os.path.exists(SKIP_AUTO_SHUTDOWN_FILE):
        message = "Auto-shutdown is skipped for today (skip file present)."
        click.echo(
            f"Sending skip notification because {SKIP_AUTO_SHUTDOWN_FILE} exists."
        )
        ctx.invoke(notify, message=message)
    else:
        ctx.invoke(notify, message="System is shutting down in 10 minutes")


@main.command(name="auto-shutdown")
@click.option(
    "--force",
    is_flag=True,
    help="Force immediate shutdown (skips graceful macOS/KDE dialogs).",
)
@click.pass_context
def auto_shutdown(ctx: click.Context, force: bool) -> None:
    """Auto shut down the machine (honors skip file)."""
    if os.path.exists(SKIP_AUTO_SHUTDOWN_FILE):
        click.echo(f"Skipping auto-shutdown because {SKIP_AUTO_SHUTDOWN_FILE} exists.")
        try:
            os.remove(SKIP_AUTO_SHUTDOWN_FILE)
            click.echo(
                f"Removed {SKIP_AUTO_SHUTDOWN_FILE} so it doesn't skip tomorrow."
            )
        except OSError:
            pass
        return

    ctx.invoke(shutdown, force=force)


if __name__ == "__main__":
    main(prog_name="homelab")
