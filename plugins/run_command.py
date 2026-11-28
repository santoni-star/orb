"""RunCommand plugin: executes generated executable artifacts with a 30s timeout and verifies stdout/stderr."""

from __future__ import annotations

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
        def run_artifact(
            path: str,
            rules: list[dict[str, Any]] | None = None,
            timeout: int = DEFAULT_RUN_TIMEOUT_S,
        ) -> dict[str, Any]:
            target = ctx.resolve_path(path)
            cmd = ArtifactType.build_command(target)
            if cmd is None:
                # HTML, CSS, JSON and static files do not execute — keep static check.
                return {
                    "ok": True,
                    "executed": False,
                    "stdout": "",
                    "stderr": "",
                    "returncode": 0,
                    "summary": "статична перевірка (не виконуваний файл)",
                    "failed_rules": [],
                    "details": [],
                }

            if not target.exists():
                fr = FailedRule(
                    rule={"type": "output_contains", "target": path, "expected": ""},
                    expected="існуючий файл",
                    actual="файл не знайдено",
                    fix_instruction=f"Спочатку створи виконуваний файл {path} через write.",
                )
                return {
                    "ok": False,
                    "executed": False,
                    "stdout": "",
                    "stderr": f"FileNotFoundError: {path}",
                    "returncode": -1,
                    "summary": f"файл не знайдено: {path}",
                    "failed_rules": [fr.to_dict()],
                    "details": [{"name": "file_exists", "ok": False, "detail": f"файл не знайдено: {path}"}],
                }

            try:
                proc = subprocess.run(
                    cmd,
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
                "stdout": stdout,
                "stderr": stderr,
                "returncode": rc,
                "summary": summary,
                "failed_rules": failed_rules,
                "details": details,
            }

        ctx.services["run_command"] = run_artifact

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("run_command", None)
