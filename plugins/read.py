"""Read plugin: reads files from the workspace."""

from __future__ import annotations

from pathlib import Path
from typing import Any


class ReadPlugin:
    name = "read"
    provides = ["read"]
    requires: list[str] = []

    def setup(self, ctx: Any) -> None:
        def read_file(path: str) -> str:
            target = ctx.resolve_path(path)
            if not target.exists():
                raise FileNotFoundError(f"Файл не знайдено: {path}")
            ctx.read_files.add(str(target))
            return target.read_text(encoding="utf-8")

        ctx.services["read"] = read_file

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("read", None)
