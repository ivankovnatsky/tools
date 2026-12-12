import threading
from contextlib import contextmanager
from typing import Iterator, List


class Color:
    GREEN = "\033[32m"
    RED = "\033[31m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    RESET = "\033[0m"


_verbose = False
_local = threading.local()


def set_verbose(enabled: bool):
    global _verbose
    _verbose = enabled


def _emit(line: str):
    buffer = getattr(_local, "buffer", None)
    if buffer is None:
        print(line)
    else:
        buffer.append(line)


@contextmanager
def buffered(lines: List[str]) -> Iterator[None]:
    """Collect this thread's log lines into ``lines`` instead of printing them."""
    previous = getattr(_local, "buffer", None)
    _local.buffer = lines
    try:
        yield
    finally:
        _local.buffer = previous


def replay(lines: List[str]):
    for line in lines:
        _emit(line)


def log(message: str, color: str = ""):
    _emit(f"{color}{message}{Color.RESET}")


def debug(message: str, color: str = ""):
    if _verbose:
        _emit(f"{color}{message}{Color.RESET}")
