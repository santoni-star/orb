"""Bash plugin: registers run_command with net allowlist enforcement."""

from __future__ import annotations

import subprocess
from typing import Any


class BashPlugin:
    name = "bash"
    provides = ["bash"]
    requires = ["net"]

    def setup(self, ctx: Any) -> None:
        def run_command(cmd: str) -> str:
            net = ctx.services["net"]
            host = net["extract_host"](cmd)
            if host is not None and not net["is_allowed"](host):
                raise PermissionError(f"мережу заборонено: {host} немає в allowlist")

            # If a simulated command handler is provided in context, use it
            if ctx.command_runner is not None:
                return ctx.command_runner(cmd)

            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(ctx.workdir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                err = proc.stderr.strip() or f"exit code {proc.returncode}"
                raise RuntimeError(err)
            return proc.stdout.strip()

        ctx.services["bash"] = run_command

    def teardown(self, ctx: Any) -> None:
        # Bash has no persistent state to roll back; only unregister service.
        ctx.services.pop("bash", None)
