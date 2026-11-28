"""Persistent .orb/environment.json probe, 7-day freshness cache, and compact ОТОЧЕННЯ prompt block."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any, Callable


ENV_CACHE_MAX_AGE_DAYS = 7.0
ENV_REL_PATH = Path(".orb") / "environment.json"
REQUIRED_ENV_FIELDS = (
    "platform",
    "shell",
    "cwd",
    "has_nohup",
    "has_python",
    "python_version",
    "python3_works",
    "detected_at",
)


def _run_short(cmd: list[str] | str, cwd: Path, shell: bool = False, timeout: int = 5) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            shell=shell,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"


def _detect_shell() -> str:
    if os.name == "nt":
        if os.environ.get("PSModulePath") and ("pwsh" in (os.environ.get("ComSpec") or "").lower() or os.environ.get("WT_SESSION")):
            return "powershell"
        comspec = (os.environ.get("ComSpec") or "").lower()
        return "powershell" if "powershell" in comspec or "pwsh" in comspec else "cmd"
    sh_env = os.environ.get("SHELL") or "/bin/sh"
    return Path(sh_env).name or "sh"


def _probe_python_cmd(exe_name: str, cwd: Path) -> tuple[bool, str]:
    which_cmd = "where" if os.name == "nt" else "which"
    rc_w, out_w, _ = _run_short([which_cmd, exe_name], cwd)
    if rc_w != 0 or not out_w.strip():
        return False, ""
    rc_test, out_test, err_test = _run_short([exe_name, "-c", "print(1)"], cwd)
    # Catch Windows Store alias stubs or non-working shims cleanly
    if rc_test != 0 or out_test.strip() != "1" or "Microsoft Store" in err_test:
        return False, ""
    rc_v, out_v, err_v = _run_short([exe_name, "--version"], cwd)
    raw_ver = (out_v or err_v).replace("Python", "").strip()
    ver = raw_ver.split()[0] if raw_ver else ""
    return True, ver


def probe_environment(workdir: str | Path) -> dict[str, Any]:
    """Run minimal OS/shell/python/nohup probe commands and return normalized environment dict."""
    wd = Path(workdir).resolve()
    which_cmd = "where" if os.name == "nt" else "which"

    # Minimal probe commands requested: uname, echo OS, pwd, which nohup, which python/python3, print(1)
    rc_u, out_u, _ = _run_short(["uname"], wd)
    os_env_cmd = "echo %OS%" if os.name == "nt" else "echo OS"
    _, out_os, _ = _run_short(os_env_cmd, wd, shell=True)
    _, out_pwd, _ = _run_short(["pwd"] if os.name != "nt" else "cd", wd, shell=(os.name == "nt"))

    plat = platform.system() or (out_u if rc_u == 0 and out_u else ("Windows" if "Windows" in out_os else "Unknown"))
    if plat.lower().startswith("mingw") or plat.lower().startswith("msys"):
        plat = "Windows"

    rc_nohup, out_nohup, _ = _run_short([which_cmd, "nohup"], wd)
    has_nohup = (rc_nohup == 0 and bool(out_nohup.strip())) or bool(shutil.which("nohup"))

    py_ok, py_ver = _probe_python_cmd("python", wd)
    py3_ok, py3_ver = _probe_python_cmd("python3", wd)
    has_python = py_ok or py3_ok
    if not has_python and sys.executable:
        # Fallback if running under an explicit interpreter path not on PATH
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        has_python = True
    version_str = py_ver or py3_ver or f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    return {
        "platform": plat,
        "shell": _detect_shell(),
        "cwd": out_pwd.strip() if out_pwd and Path(out_pwd.strip()).exists() else str(wd),
        "has_nohup": bool(has_nohup),
        "has_python": bool(has_python),
        "python_version": version_str,
        "python3_works": bool(py3_ok),
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }


def _parse_age_days(detected_at: Any, now: datetime) -> float | None:
    if not detected_at or not isinstance(detected_at, str):
        return None
    try:
        dt = datetime.fromisoformat(detected_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def _core_signature(env: dict[str, Any]) -> tuple[Any, ...]:
    return (
        env.get("platform"),
        env.get("shell"),
        env.get("has_nohup"),
        env.get("has_python"),
        env.get("python_version"),
        env.get("python3_works"),
    )


def load_or_probe_environment(
    workdir: str | Path,
    max_age_days: float = ENV_CACHE_MAX_AGE_DAYS,
    probe_fn: Callable[[Path], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read .orb/environment.json first; skip probe when fresher than max_age_days."""
    wd = Path(workdir).resolve()
    env_path = wd / ENV_REL_PATH
    cur_now = now or datetime.now(timezone.utc)
    prev_data: dict[str, Any] | None = None

    if env_path.exists():
        try:
            loaded = json.loads(env_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and all(k in loaded for k in REQUIRED_ENV_FIELDS):
                prev_data = loaded
                age = _parse_age_days(loaded.get("detected_at"), cur_now)
                if age is not None and age < max_age_days:
                    # Keep live cwd accurate if directory exists while preserving cached probe
                    env_out = dict(loaded)
                    env_out["cwd"] = str(wd)
                    return {
                        "env": env_out,
                        "env_from_file": True,
                        "env_probed": False,
                        "env_age_days": round(age, 3),
                        "changed": False,
                        "path": str(env_path),
                    }
        except (json.JSONDecodeError, OSError):
            prev_data = None

    runner = probe_fn or probe_environment
    fresh = dict(runner(wd))
    fresh.setdefault("detected_at", cur_now.isoformat())
    fresh.setdefault("cwd", str(wd))
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(json.dumps(fresh, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    changed = prev_data is None or _core_signature(fresh) != _core_signature(prev_data)
    return {
        "env": fresh,
        "env_from_file": False,
        "env_probed": True,
        "env_age_days": 0.0,
        "changed": changed,
        "path": str(env_path),
    }


def format_env_block(env: dict[str, Any] | None) -> str:
    """Format compact 5-6 line ОТОЧЕННЯ block for the static system prompt."""
    if not env:
        return ""
    plat = env.get("platform") or platform.system()
    shell = env.get("shell") or "shell"
    cwd = env.get("cwd") or ""
    py_ver = env.get("python_version") or "unknown"
    py_cmd = "python3" if env.get("python3_works") else ("python" if env.get("has_python") else "none")
    nohup_lbl = "yes" if env.get("has_nohup") else "no"
    tip = (
        "\n- tip: Windows cmd — не використовуй head/tail/grep чи /dev/null; для перевірок юзай python -c"
        if str(plat).lower().startswith("win")
        else ""
    )
    return (
        "ОТОЧЕННЯ:\n"
        f"- platform: {plat} ({shell})\n"
        f"- cwd: {cwd}\n"
        f"- python: {py_cmd} {py_ver} (python3_works={bool(env.get('python3_works'))})\n"
        f"- nohup: {nohup_lbl}"
        f"{tip}"
    )


def format_env_update_line(env_result: dict[str, Any] | None) -> str:
    """Return one status line if environment.json was created or changed, else empty string."""
    if not env_result or not env_result.get("changed"):
        return ""
    env = env_result.get("env") or {}
    plat = str(env.get("platform") or platform.system())
    raw_ver = str(env.get("python_version") or "")
    parts = [p for p in raw_ver.split(".") if p]
    short_ver = ".".join(parts[:2]) if len(parts) >= 2 else (raw_ver or "—")
    py_text = f"python {short_ver}" if env.get("has_python") else "python немає"
    return f"оточення оновлено: {plat}, {py_text}"
