"""One run at a time, enforced with a lock file next to the run state.

Two runs at once interleave their clicks and keystrokes into the same
application: duplicate records, and interleaved actions on one window. The lock is a file that holds the owner's process id;
a lock whose process is gone was left behind by a crash and is taken over.
An OS lock serializes ownership changes, including the creation and reading
of the PID file.
"""

from __future__ import annotations

import errno
import json
import os
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from core.config import project_root

DEFAULT_RUN_LOCK = project_root() / "data" / "state" / "run.lock"

# Windows: a process that is still running reports this exit code.
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class RunLockError(RuntimeError):
    """Another run is already using this application."""


def _pid_alive(pid: int) -> bool:
    """True when *pid* is a running process; False when it is gone."""
    if pid <= 0:
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            # Access denied means the process exists but is not ours to query.
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return int(code.value) == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # pragma: no cover - non-Windows
        return False


class RunLock:
    """Hold ``run.lock`` for the length of a run."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_RUN_LOCK
        self._guard: BinaryIO | None = None

    def _take_guard(self) -> BinaryIO:
        # Keep this file in place. Deleting it would let two callers lock
        # different files while each thinks it owns the same path.
        try:
            guard = self.path.with_suffix(self.path.suffix + ".guard").open("a+b")
        except OSError as exc:
            raise RunLockError(f"cannot open the run lock at {self.path}: {exc}") from exc
        try:
            guard.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            guard.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise RunLockError("another run is already active") from None
            raise RunLockError(f"cannot take the run lock at {self.path}: {exc}") from exc
        return guard

    def acquire(self, note: str = "") -> None:
        """Take the lock, or raise when a live run already holds it."""
        if self._guard is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RunLockError(f"cannot prepare the run lock at {self.path}: {exc}") from exc
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "started_at": datetime.now().astimezone().isoformat(
                    timespec="seconds"
                ),
                "note": note,
            }
        )

        guard = self._take_guard()
        try:
            self._write_owner(payload)
        except BaseException:
            guard.close()
            raise
        self._guard = guard

    def _write_owner(self, payload: str) -> None:
        for _attempt in (1, 2):
            try:
                handle = os.open(
                    self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
            except FileExistsError:
                owner = self._owner()
                if owner is not None and _pid_alive(owner):
                    raise RunLockError(
                        f"another run is already active (pid {owner}) - finish "
                        f"it or press Alt+T there first; if it has crashed, "
                        f"delete {self.path}"
                    ) from None
                # The owner is gone: a crash left this behind.
                self._remove()
                continue
            except OSError as exc:
                raise RunLockError(f"cannot create the run lock at {self.path}: {exc}") from exc
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as file:
                    file.write(payload)
            except OSError as exc:
                raise RunLockError(f"cannot record the run lock owner at {self.path}: {exc}") from exc
            return

        raise RunLockError(f"could not take the run lock at {self.path}")

    def release(self) -> None:
        """Drop the lock if this process holds it."""
        if self._guard is None:
            return
        guard, self._guard = self._guard, None
        try:
            if self._owner() == os.getpid():
                self._remove()
        finally:
            guard.close()

    def _owner(self) -> int | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pid = data.get("pid") if isinstance(data, dict) else None
        return int(pid) if isinstance(pid, int) else None

    def _remove(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RunLockError(f"cannot remove {self.path}: {exc}") from exc

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()


__all__ = ["DEFAULT_RUN_LOCK", "RunLock", "RunLockError"]
