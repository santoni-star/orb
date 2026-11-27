"""Edit plugin: performs targeted edits and restores backups on teardown."""

from __future__ import annotations

from typing import Any


class EditPlugin:
    name = "edit"
    provides = ["edit"]
    requires = ["read", "write"]

    def setup(self, ctx: Any) -> None:
        self._edited_paths: list[str] = []

        def edit_file(path: str, find: str, replace: str) -> str:
            target = ctx.resolve_path(path)
            read_fn = ctx.services["read"]
            content = read_fn(path)

            if find not in content:
                raise ValueError(f"Маркер правки не знайдено: {find}")

            # Save backup before modifying so teardown can restore if rollback is enabled
            if str(target) not in ctx.backups:
                ctx.backups[str(target)] = content
            if str(target) not in self._edited_paths:
                self._edited_paths.append(str(target))

            updated = content.replace(find, replace, 1)
            target.write_text(updated, encoding="utf-8")
            return f"Правку застосовано до {path} (1 входження)."

        ctx.services["edit"] = edit_file

    def teardown(self, ctx: Any) -> None:
        if ctx.rollback_on_teardown:
            for path_str in reversed(self._edited_paths):
                if path_str in ctx.backups:
                    from pathlib import Path
                    Path(path_str).write_text(ctx.backups[path_str], encoding="utf-8")
        ctx.services.pop("edit", None)
