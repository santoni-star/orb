"""Stage 3: Per-file lock manager (`ctx.locks`) with guaranteed teardown release."""

from __future__ import annotations

from pathlib import Path
import threading
import time

from errors import FileLockError


class FileLockManager:
    """Thread-safe per-file lock registry attached to `ctx.locks`."""

    def __init__(self, default_timeout: float = 0.2) -> None:
        self._guard = threading.Lock()
        self._held: dict[str, str] = {}
        self.default_timeout = default_timeout

    @staticmethod
    def _norm(path: str | Path) -> str:
        return str(Path(path).resolve())

    def acquire(self, path: str | Path, owner: str = "main", timeout: float | None = None) -> None:
        key = self._norm(path)
        wait_for = self.default_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait_for)
        while True:
            with self._guard:
                holder = self._held.get(key)
                if holder is None or holder == owner:
                    self._held[key] = owner
                    return
            if time.monotonic() >= deadline:
                raise FileLockError(f"Файл '{path}' заблоковано іншим процесом ({holder}).")
            time.sleep(0.01)

    def release(self, path: str | Path, owner: str | None = None) -> None:
        key = self._norm(path)
        with self._guard:
            holder = self._held.get(key)
            if holder is not None and (owner is None or holder == owner):
                del self._held[key]

    def release_all(self, owner: str | None = None) -> int:
        with self._guard:
            if owner is None:
                count = len(self._held)
                self._held.clear()
                return count
            keys = [k for k, h in self._held.items() if h == owner]
            for k in keys:
                del self._held[k]
            return len(keys)

    def active_locks(self) -> dict[str, str]:
        with self._guard:
            return dict(self._held)
