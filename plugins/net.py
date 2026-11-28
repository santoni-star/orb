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
            if not re.search(r"\bcurl\b", cmd):
                return None
            # Find an explicit URL first (ignores flags like `curl -s` or `-H "..."`)
            url_match = re.search(r"https?://[^\s\"']+", cmd)
            if url_match:
                return urlparse(url_match.group(0)).hostname
            # Fallback for bare host like `curl wttr.in` skipping `-flags`
            tokens = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', cmd)
            seen_curl = False
            skip_next = False
            for tok in tokens:
                clean = tok.strip("\"'")
                if not seen_curl:
                    if clean == "curl":
                        seen_curl = True
                    continue
                if skip_next:
                    skip_next = False
                    continue
                if clean.startswith("-"):
                    if clean in ("-H", "-A", "-X", "-d", "-o", "--header", "--data", "--output", "--user-agent"):
                        skip_next = True
                    continue
                parsed = urlparse(f"https://{clean}" if "://" not in clean else clean)
                return parsed.hostname
            return None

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
