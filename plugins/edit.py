"""Edit plugin: enforces read-before-edit, acquires file locks, and restores backups byte-for-byte."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from errors import BackupMissingError, EditWithoutReadError, TeardownIncompleteError


class EditPlugin:
    name = "edit"
    provides = ["edit"]
    requires = ["read", "write"]

    def setup(self, ctx: Any) -> None:
        self._edited_paths: list[str] = []

        def edit_file(path: str, find: str, replace: str, owner: str = "main") -> str:
            target = ctx.resolve_path(path)
            if str(target) not in ctx.read_files:
                raise EditWithoutReadError(f"Редагування '{path}' без попереднього read заборонено.")

            ctx.locks.acquire(target, owner=owner)
            try:
                if not target.exists():
                    raise FileNotFoundError(f"Файл не знайдено: {path}")
                raw = target.read_bytes()
                content = raw.decode("utf-8")

                if find not in content:
                    raise ValueError(f"Маркер правки не знайдено: {find}")

                if str(target) not in ctx.backups:
                    ctx.backups_bytes[str(target)] = raw
                    ctx.backups[str(target)] = content
                if str(target) not in self._edited_paths:
                    self._edited_paths.append(str(target))

                updated = content.replace(find, replace, 1)
                target.write_text(updated, encoding="utf-8")
                return f"Правку застосовано до {path} (1 входження)."
            finally:
                ctx.locks.release(target, owner=owner)

        ctx.services["edit"] = edit_file

    def teardown(self, ctx: Any) -> None:
        try:
            if ctx.rollback_on_teardown:
                for path_str in reversed(self._edited_paths):
                    if path_str not in ctx.backups_bytes and path_str not in ctx.backups:
                        raise TeardownIncompleteError(f"Відкат '{path_str}' неможливий: бекап відсутній.")
                    if path_str in ctx.backups_bytes:
                        Path(path_str).write_bytes(ctx.backups_bytes[path_str])
                    else:
                        Path(path_str).write_text(ctx.backups[path_str], encoding="utf-8")
        finally:
            ctx.services.pop("edit", None)
