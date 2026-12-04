"""Platform helpers for running on a Windows PC (they also work on Linux, used in development).

* ``install_stop_handlers``: asyncio's ``loop.add_signal_handler`` does not exist on Windows;
  fall back to ``signal.signal`` (Ctrl+C everywhere, Ctrl+Break on Windows, SIGTERM where
  available) and hand the stop to the loop thread-safely.
* ``SingleInstanceLock``: an OS-level file lock (fcntl / msvcrt) so two engines can never
  trade against the same database. The lock is released by the OS if the process dies.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import IO

IS_WINDOWS = sys.platform == "win32"


def install_stop_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> list[str]:
    """Make Ctrl+C / termination set ``stop`` so the engine shuts down cleanly. Returns the
    names of the signals that were hooked."""
    names = ["SIGINT", "SIGTERM", "SIGBREAK"]  # SIGBREAK = Ctrl+Break on Windows
    hooked: list[str] = []
    for name in names:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
            except (ValueError, OSError):  # not in main thread / not supported
                continue
        hooked.append(name)
    return hooked


class AlreadyRunning(RuntimeError):
    pass


class SingleInstanceLock:
    """Exclusive, non-blocking lock on ``path``. Raises AlreadyRunning if held elsewhere.
    Keep a reference to the acquired object: if it is garbage-collected the file closes and
    the OS releases the lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: IO[str] | None = None

    def acquire(self) -> SingleInstanceLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # noqa: SIM115 - kept open for the lock's lifetime
        try:
            if IS_WINDOWS:
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise AlreadyRunning(f"another instance holds {self.path}") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return self

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if IS_WINDOWS:
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> SingleInstanceLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def sqlite_path(database_url: str) -> Path | None:
    """Filesystem path of a SQLite URL, or None for other databases / in-memory."""
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if database_url.startswith(prefix):
            raw = database_url[len(prefix):]
            if not raw or raw == ":memory:":
                return None
            return Path(raw).expanduser().resolve()
    return None


async def wait_for_lock(path: Path, timeout_s: float = 60.0, poll_s: float = 0.05) -> SingleInstanceLock:
    """Acquire ``path`` exclusively, waiting (asynchronously) while another process holds it."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        try:
            return SingleInstanceLock(path).acquire()
        except AlreadyRunning:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(poll_s)
