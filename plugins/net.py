"""Net plugin: manages domain allowlist checks."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse


class NetPlugin:
    name = "net"
    provides = ["net"]
    requires: list[str] = []

    def setup(self, ctx: Any) -> None:
        def extract_host(cmd: str) -> str | None:
            match = re.search(r"curl\s+(\S+)", cmd)
            if not match:
                return None
            raw = match.group(1).strip("\"'")
            if "://" not in raw:
                raw = f"https://{raw}"
            parsed = urlparse(raw)
            return parsed.hostname

        def is_allowed(host: str | None) -> bool:
            if not host:
                return False
            if "*" in ctx.allowlist:
                return True
            return host in ctx.allowlist

        ctx.services["net"] = {
            "extract_host": extract_host,
            "is_allowed": is_allowed,
        }

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("net", None)
