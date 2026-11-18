"""Backoff arithmetic and an interruptible sleep shared by the API client and the database."""

from __future__ import annotations

import random
import threading

# Set by the CLI's SIGINT/SIGTERM handler. Every wait in the job goes through `sleep()`, so a
# shutdown request is noticed within a second instead of after a 2-minute throttle wait.
STOP = threading.Event()


class Interrupted(Exception):
    """A shutdown was requested; the current unit stops cleanly and progress is kept."""


def backoff(attempt: int, base: float = 2.0, cap: float = 120.0, floor: float = 0.0) -> float:
    """Exponential backoff with +-20% jitter: attempt 1 -> ~base, doubling, capped."""
    delay = min(cap, max(floor, base * (2 ** (attempt - 1))))
    return delay * random.uniform(0.8, 1.2)


def sleep(seconds: float) -> None:
    """Sleep, but wake at once and raise Interrupted if a shutdown is requested."""
    if STOP.wait(max(0.0, seconds)):
        raise Interrupted("shutdown requested")


def check_stop() -> None:
    if STOP.is_set():
        raise Interrupted("shutdown requested")
