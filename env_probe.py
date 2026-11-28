"""Environment probe: captures platform, shell, cwd, nohup, and python3 details at session start."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any, Callable


PROBE_COMMANDS: tuple[str, ...] = (
    "uname -a",
    "echo OS",
    "pwd",
    "which nohup",
    "which python3",
    "python3 --version",
)


def _default_cmd_runner(cmd: str, cwd: Path, timeout: int = 5) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"


def run_env_probe(
    workdir: str | Path = ".",
    cmd_runner: Callable[[str, Path], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Run fixed probe commands and build structured `environment` dictionary."""
    cwd = Path(workdir).resolve()
    runner = cmd_runner or _default_cmd_runner
    outputs: dict[str, dict[str, Any]] = {}
    for cmd in PROBE_COMMANDS:
        rc, out, err = runner(cmd, cwd)
        outputs[cmd] = {"rc": rc, "stdout": out, "stderr": err}

    uname_out = outputs["uname -a"]["stdout"]
    plat = uname_out if (outputs["uname -a"]["rc"] == 0 and uname_out) else f"{platform.system()} {platform.release()} ({platform.machine()})"

    echo_out = outputs["echo OS"]["stdout"]
    shell_val = os.environ.get("SHELL") or os.environ.get("ComSpec") or (echo_out if echo_out and echo_out != "OS" else platform.system())

    pwd_out = outputs["pwd"]["stdout"]
    cwd_val = pwd_out if (outputs["pwd"]["rc"] == 0 and pwd_out) else str(cwd)

    nohup_out = outputs["which nohup"]["stdout"]
    has_nohup = bool((outputs["which nohup"]["rc"] == 0 and nohup_out) or shutil.which("nohup"))

    py_which = outputs["which python3"]["stdout"]
    py_ver_out = outputs["python3 --version"]["stdout"] or outputs["python3 --version"]["stderr"]
    has_python = bool(
        (outputs["which python3"]["rc"] == 0 and py_which)
        or (outputs["python3 --version"]["rc"] == 0 and "python" in py_ver_out.lower())
        or shutil.which("python3")
        or shutil.which("python")
        or sys.executable
    )
    if outputs["python3 --version"]["rc"] == 0 and py_ver_out:
        python_version = py_ver_out.replace("Python", "").strip() or platform.python_version()
    else:
        python_version = platform.python_version()

    return {
        "platform": plat,
        "shell": shell_val,
        "cwd": cwd_val,
        "has_nohup": has_nohup,
        "has_python": has_python,
        "python_version": python_version,
        "valid": True,
        "commands": outputs,
    }


def format_env_block(environment: dict[str, Any]) -> str:
    """Format environment dict for injection into model system prompt as `ОТОЧЕННЯ: ...`."""
    compact = {
        "platform": environment.get("platform", ""),
        "shell": environment.get("shell", ""),
        "cwd": environment.get("cwd", ""),
        "has_nohup": bool(environment.get("has_nohup", False)),
        "has_python": bool(environment.get("has_python", False)),
        "python_version": environment.get("python_version", ""),
    }
    if environment.get("valid") is False:
        return f"ОТОЧЕННЯ: оточення невизначене ({json.dumps(compact, ensure_ascii=False)})"
    return f"ОТОЧЕННЯ: {json.dumps(compact, ensure_ascii=False)}"
