"""Helpers for tests that start real processes and must know they are gone."""

from __future__ import annotations

import contextlib
import os
import signal
import time
from pathlib import Path

# Start a background child that shares the shell's output, print its pid, and
# wait on it: the shape of a shell command that leaves something running.
GROUP_COMMAND = "sleep 60 & echo $!; wait"


def process_isGone(pid: int) -> bool:
    """Report whether no live process has this pid.

    Args:
        pid: Process id to look for.

    Returns:
        True when the process is absent, or a zombie awaiting its reaper.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return False


def process_awaitGone(pid: int, limit: float = 5.0) -> bool:
    """Wait for a process to be gone.

    Args:
        pid: Process id to look for.
        limit: Seconds to wait.

    Returns:
        True when it went within the limit.
    """
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if process_isGone(pid):
            return True
        time.sleep(0.05)
    return False


def process_kill(pid: int) -> None:
    """Kill a process a test left behind on purpose.

    Args:
        pid: Process id to kill; already gone is fine.
    """
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
