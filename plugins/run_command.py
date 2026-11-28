"""RunCommand plugin: executes generated executable artifacts with a 30s timeout and verifies stdout/stderr."""

from __future__ import annotations

import os
import subprocess
from typing import Any

from task_spec import ArtifactType
from validators import FailedRule


DEFAULT_RUN_TIMEOUT_S = 30


class RunCommandPlugin:
    name = "run_command"
    provides = ["run_command"]
    requires = ["write"]

    def setup(self, ctx: Any) -> None:
        self._bg_procs: list[subprocess.Popen[Any]] = []
        plugin_self = self
        def run_artifact(
            path: str = "",
            rules: list[dict[str, Any]] | None = None,
            timeout: int = DEFAULT_RUN_TIMEOUT_S,
            cmd: str = "",
            background: bool = False,
        ) -> dict[str, Any]:
            # Direct shell command path (e.g., `echo hello` fallback probe or `background=True` command)
            if background:
                if cmd and not path:
                    proc_res = self._spawn_background(cmd, ctx)
                    self._bg_procs.append(proc_res.pop("_proc"))
                    return proc_res
                try:
                    proc = subprocess.run(
                        cmd,
                        shell=True,
                        cwd=str(ctx.workdir),
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                    )
                    stdout = proc.stdout or ""
                    stderr = proc.stderr or ""
                    rc = proc.returncode
                    return {
                        "ok": rc == 0,
                        "executed": True,
                        "background": False,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": rc,
                        "summary": stdout.strip() or stderr.strip() or f"exit={rc}",
                        "failed_rules": [],
                        "details": [],
                    }
                except subprocess.TimeoutExpired:
                    return {
                        "ok": False,
                        "executed": True,
                        "background": False,
                        "stdout": "",
                        "stderr": f"TimeoutExpired after {timeout}s",
                        "returncode": -1,
                        "summary": f"Timeout {timeout}s",
                        "failed_rules": [],
                        "details": [],
                    }

            target = ctx.resolve_path(path)
            built_cmd = ArtifactType.build_command(target)
            if built_cmd is None and not cmd:
                # HTML, CSS, JSON and static files do not execute — keep static check.
                return {
                    "ok": True,
                    "executed": False,
                    "background": False,
                    "stdout": "",
                    "stderr": "",
                    "returncode": 0,
                    "summary": "статична перевірка (не виконуваний файл)",
                    "failed_rules": [],
                    "details": [],
                }

            if path and not target.exists():
                fr = FailedRule(
                    rule={"type": "output_contains", "target": path, "expected": ""},
                    expected="існуючий файл",
                    actual="файл не знайдено",
                    fix_instruction=f"Спочатку створи виконуваний файл {path} через write.",
                )
                return {
                    "ok": False,
                    "executed": False,
                    "background": False,
                    "stdout": "",
                    "stderr": f"FileNotFoundError: {path}",
                    "returncode": -1,
                    "summary": f"файл не знайдено: {path}",
                    "failed_rules": [fr.to_dict()],
                    "details": [{"name": "file_exists", "ok": False, "detail": f"файл не знайдено: {path}"}],
                }

            if background:
                launch_cmd = cmd or subprocess.list2cmdline(built_cmd or [str(target)])
                proc_res = self._spawn_background(launch_cmd, ctx)
                self._bg_procs.append(proc_res.pop("_proc"))
                return proc_res

            try:
                proc = subprocess.run(
                    cmd if cmd else built_cmd,
                    shell=bool(cmd),
                    cwd=str(ctx.workdir),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                rc = proc.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
                stderr = f"TimeoutExpired after {timeout}s"
                fr = FailedRule(
                    rule={"type": "run_timeout", "target": path, "expected": f"<{timeout}s"},
                    expected=f"завершення до {timeout}s",
                    actual=stderr,
                    fix_instruction=f"Оптимізуй {path} через edit (таймаут {timeout}s). Фактичний вивід: {stdout!r}; {stderr}",
                )
                return {
                    "ok": False,
                    "executed": True,
                    "stdout": stdout,
                    "stderr": stderr,
                    "returncode": -1,
                    "summary": f"Timeout {timeout}s при запуску {path}",
                    "failed_rules": [fr.to_dict()],
                    "details": [{"name": "run_timeout", "ok": False, "detail": stderr}],
                }

            combined = (stdout + ("\n" + stderr if stderr else "")).strip()
            details: list[dict[str, Any]] = []
            failed_rules: list[dict[str, Any]] = []

            if rc != 0:
                msg = f"Fail run_exit({path}): очікувалось 0, отримано {rc}; stderr={stderr.strip()!r}"
                fr = FailedRule(
                    rule={"type": "run_exit", "target": path, "expected": "0"},
                    expected="exit code 0",
                    actual=f"exit={rc}, stdout={stdout.strip()!r}, stderr={stderr.strip()!r}",
                    fix_instruction=(
                        f"Виправ помилку виконання у {path} через edit (target={path}). "
                        f"Фактичний вивід: stdout={stdout.strip()[:160]!r}, stderr={stderr.strip()[:160]!r}"
                    ),
                )
                details.append({"name": f"run_exit:{path}", "ok": False, "detail": msg})
                failed_rules.append(fr.to_dict())
            else:
                details.append({"name": f"run_exit:{path}", "ok": True, "detail": f"exit=0 stdout={stdout.strip()[:80]!r}"})

            for r in rules or []:
                rtype = str(r.get("type", ""))
                exp = str(r.get("expected", ""))
                label = f"{rtype}:{path}"
                if rtype == "output_contains":
                    if exp in combined:
                        details.append({"name": label, "ok": True, "detail": f"stdout/stderr містить {exp!r}"})
                    else:
                        msg = f"Fail output_contains({path}): очікувалось {exp!r}, отримано {combined[:160]!r}"
                        fr = FailedRule(
                            rule=dict(r),
                            expected=exp,
                            actual=combined[:200],
                            fix_instruction=(
                                f"Онови {path} через edit (rule={label}), щоб вивід містив {exp!r}. "
                                f"Фактичний вивід: {combined[:160]!r}"
                            ),
                        )
                        details.append({"name": label, "ok": False, "detail": msg})
                        failed_rules.append(fr.to_dict())
                elif rtype == "output_equals":
                    actual_out = stdout.strip()
                    if actual_out == exp.strip():
                        details.append({"name": label, "ok": True, "detail": f"stdout == {exp!r}"})
                    else:
                        msg = f"Fail output_equals({path}): очікувалось {exp!r}, отримано {actual_out!r}"
                        fr = FailedRule(
                            rule=dict(r),
                            expected=exp.strip(),
                            actual=actual_out,
                            fix_instruction=(
                                f"Онови {path} через edit (rule={label}), щоб вивід дорівнював {exp.strip()!r}. "
                                f"Фактичний вивід: {actual_out!r}"
                            ),
                        )
                        details.append({"name": label, "ok": False, "detail": msg})
                        failed_rules.append(fr.to_dict())

            ok = len(failed_rules) == 0
            summary = "виконання успішне" if ok else "; ".join(d["detail"] for d in details if not d["ok"])
            return {
                "ok": ok,
                "executed": True,
                "background": False,
                "stdout": stdout,
                "stderr": stderr,
                "returncode": rc,
                "summary": summary,
                "failed_rules": failed_rules,
                "details": details,
            }

        ctx.services["run_command"] = run_artifact

    @staticmethod
    def _spawn_background(command: str, ctx: Any) -> dict[str, Any]:
        """Launch a background process (start /B style on Windows, nohup style on POSIX/Termux) and return pid."""
        if os.name == "nt":
            # Keep direct child PID alive for os.kill(pid, 0) while recording the Windows `start /B` form.
            recorded_cmd = f"start /B {command}"
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=str(ctx.workdir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            pid = proc.pid
        else:
            recorded_cmd = f"nohup {command} >/dev/null 2>&1 &"
            proc = subprocess.Popen(
                recorded_cmd,
                shell=True,
                cwd=str(ctx.workdir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            pid = proc.pid

        return {
            "ok": True,
            "executed": True,
            "background": True,
            "pid": pid,
            "command": recorded_cmd,
            "status": "started",
            "summary": f"started pid={pid}: {recorded_cmd}",
            "failed_rules": [],
            "details": [],
            "_proc": proc,
        }

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("run_command", None)
