"""Write plugin: writes files under file locks and records byte-exact backups."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from errors import BackupMissingError, TeardownIncompleteError


class WritePlugin:
    name = "write"
    provides = ["write"]
    requires: list[str] = []

    def setup(self, ctx: Any) -> None:
        self._overwritten: list[str] = []

        def write_file(path: str, content: str, owner: str = "main", skip_backup: bool = False) -> str:
            target = ctx.resolve_path(path)
            ctx.locks.acquire(target, owner=owner)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    if skip_backup:
                        raise BackupMissingError(f"Запис у існуючий файл '{path}' без бекапу заборонено.")
                    if str(target) not in ctx.backups:
                        raw = target.read_bytes()
                        ctx.backups_bytes[str(target)] = raw
                        ctx.backups[str(target)] = raw.decode("utf-8", errors="replace")
                    if str(target) not in self._overwritten:
                        self._overwritten.append(str(target))
                else:
                    ctx.created_files.add(str(target))
                target.write_text(content, encoding="utf-8")
                return f"Записано {len(content)} символів у {path}"
            finally:
                ctx.locks.release(target, owner=owner)

        ctx.services["write"] = write_file

    def teardown(self, ctx: Any) -> None:
        try:
            if ctx.rollback_on_teardown:
                for path_str in reversed(self._overwritten):
                    if path_str not in ctx.backups_bytes and path_str not in ctx.backups:
                        raise TeardownIncompleteError(f"Немає бекапу для відкату '{path_str}'.")
                    if path_str in ctx.backups_bytes:
                        Path(path_str).write_bytes(ctx.backups_bytes[path_str])
                    else:
                        Path(path_str).write_text(ctx.backups[path_str], encoding="utf-8")
        finally:
            ctx.services.pop("write", None)
