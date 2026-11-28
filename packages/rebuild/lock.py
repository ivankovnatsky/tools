"""flock-held lock and instance files for rebuild.

The kernel drops a flock when its holder exits, so a crashed run never leaves a
stale lock. A held file contains the holder's PID and is removed on release.
"""

import errno
import fcntl
import logging
import os
import time
from pathlib import Path

from util import format_duration


LOCK_FILE = Path("/tmp/nix-rebuild.lock")
INSTANCE_FILE = Path("/tmp/nix-rebuild.instance")

INSTANCE_RETRY_DELAY = 5
INSTANCE_MAX_RETRIES = 60

_held = {}


class LockError(RuntimeError):
    """A lock file exists that this user cannot open."""


def _try_hold(path):
    """flock path and write our PID into it. False when another process holds it."""
    while True:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        except PermissionError as e:
            raise LockError(
                f"Cannot open {path} ({e.strerror}), likely left by another user's "
                "run; remove it"
            ) from None
        except OSError as e:
            if e.errno != errno.ELOOP:
                raise
            raise LockError(
                f"{path} is a symlink, refusing to use it; remove it"
            ) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        # The previous holder may have unlinked the file between our open and flock.
        try:
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                break
        except FileNotFoundError:
            pass
        os.close(fd)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    _held[path] = fd
    return True


def _release(path):
    fd = _held.pop(path, None)
    if fd is None:
        return False
    path.unlink(missing_ok=True)
    os.close(fd)
    return True


def _holder(path):
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def check_existing_instance():
    """Hold the instance file, retrying while another watch holds it. True on timeout."""
    retries = 0
    while not _try_hold(INSTANCE_FILE):
        retries += 1
        pid = _holder(INSTANCE_FILE)
        if retries >= INSTANCE_MAX_RETRIES:
            logging.error(
                f"Another instance (PID {pid}) still running after {INSTANCE_MAX_RETRIES} retries, exiting"
            )
            return True
        logging.info(
            f"Another instance is running (PID {pid}), waiting {format_duration(INSTANCE_RETRY_DELAY)} (retry {retries}/{INSTANCE_MAX_RETRIES})..."
        )
        time.sleep(INSTANCE_RETRY_DELAY)
    logging.info(f"Holding instance file: {INSTANCE_FILE} (PID {os.getpid()})")
    return False


def cleanup_instance_file():
    """Release the instance file on exit."""
    if _release(INSTANCE_FILE):
        logging.info(f"Released instance file: {INSTANCE_FILE}")


def acquire_lock():
    """Acquire rebuild lock. Returns True if acquired, False if already locked."""
    if not _try_hold(LOCK_FILE):
        logging.info(
            f"Lock held, rebuild already in progress (PID {_holder(LOCK_FILE)}): {LOCK_FILE}"
        )
        return False
    logging.info(f"Acquired rebuild lock (PID {os.getpid()}): {LOCK_FILE}")
    return True


def release_lock():
    """Release rebuild lock."""
    if _release(LOCK_FILE):
        logging.info(f"Released rebuild lock: {LOCK_FILE}")
