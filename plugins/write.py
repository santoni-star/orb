"""Write plugin: writes files and records backups for rollback."""

from __future__ import annotations

from pathlib import Path
from typing import Any


class WritePlugin:
    name = "write"
    provides = ["write"]
    requires: list[str] = []

    def setup(self, ctx: Any) -> None:
        def write_file(path: str, content: str) -> str:
            target = ctx.resolve_path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if str(target) not in ctx.backups:
                    ctx.backups[str(target)] = target.read_text(encoding="utf-8")
            else:
                ctx.created_files.add(str(target))
            target.write_text(content, encoding="utf-8")
            return f"Записано {len(content)} символів у {path}"

        ctx.services["write"] = write_file

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("write", None)
