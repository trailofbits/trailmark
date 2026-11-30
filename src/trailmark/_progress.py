"""Optional terminal feedback for analysis; library calls stay silent."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock, Thread
from time import monotonic
from typing import TextIO

_REPORTER: ContextVar[Callable[[str], None] | None] = ContextVar("_REPORTER", default=None)


def report_progress(message: str) -> None:
    """Report the current work only when a caller has enabled feedback."""
    reporter = _REPORTER.get()
    if reporter is not None:
        reporter(message)


class _ProgressDisplay:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.stopped = Event()
        self._lock = Lock()
        self._message = "Discovering source files"
        self._started = monotonic()
        self._frame = 0
        self._width = 0

    def update(self, message: str) -> None:
        with self._lock:
            self._message = "".join(char if char.isprintable() else "?" for char in message)

    def render(self) -> None:
        try:
            columns = os.get_terminal_size(self.stream.fileno()).columns
        except (OSError, ValueError):
            columns = 80
        with self._lock:
            spinner = "|/-\\"[self._frame % 4]
            elapsed = monotonic() - self._started
            line = f"{spinner} {elapsed:.1f}s {self._message}"
            available = max(0, columns - 1)
            line = line[:available]
            self.stream.write("\r" + line.ljust(min(self._width, available)))
            self.stream.flush()
            self._width = len(line)
            self._frame += 1

    def run(self) -> None:
        while not self.stopped.wait(0.1):
            self.render()

    def clear(self) -> None:
        self.stream.write("\r" + " " * self._width + "\r")
        self.stream.flush()


@contextmanager
def analysis_progress(*, enabled: bool = True) -> Generator[None]:
    """Animate stderr during analysis and clear it on success or failure."""
    if not enabled or not sys.stderr.isatty() or os.environ.get("TERM") == "dumb":
        yield
        return
    display = _ProgressDisplay(sys.stderr)
    worker = Thread(target=display.run, name="trailmark-progress", daemon=True)
    display.render()
    worker.start()
    token = _REPORTER.set(display.update)
    try:
        yield
    finally:
        _REPORTER.reset(token)
        display.stopped.set()
        worker.join()
        display.clear()
