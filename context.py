"""3-zone ContextManager: stable prefix cache, Workspace Snapshot, Collapse-on-Green, Phase Handoff."""

from __future__ import annotations

import json
import platform
from typing import Any

from env_store import format_env_block
from tools import ToolRuntime


DEFAULT_HANDOFF_STEPS = 8
DEFAULT_HANDOFF_TOKENS = 14000


def build_system_prompt(workdir: str, env_data: dict[str, Any] | None = None) -> str:
    """Compact static system prompt kept immutable within each phase."""
    os_name = platform.system()
    base = (
        f"ORB agent ({os_name}, cwd={workdir}). Tools: read, write, edit, exec.\n"
        "Principles:\n"
        "- For multi-file inspection or batch checks, use CodeAct: run one concise Python/shell script via `exec`.\n"
        "- Batch independent tool calls in one response.\n"
        "- Start long-running servers via `exec(cmd=..., background=True)` and verify they respond.\n"
        "- Reply directly when the task is complete and verified."
    )
    env_block = format_env_block(env_data)
    return f"{base}\n\n{env_block}" if env_block else base


class ContextManager:
    """Maintains prefix stability while preventing context rot via Collapse-on-Green & Phase Handoffs."""

    def __init__(
        self,
        goal: str,
        runtime: ToolRuntime,
        handoff_steps: int = DEFAULT_HANDOFF_STEPS,
        handoff_tokens: int = DEFAULT_HANDOFF_TOKENS,
        env_data: dict[str, Any] | None = None,
        prior_context: str = "",
    ) -> None:
        self.goal = goal
        self.runtime = runtime
        self.handoff_steps = max(2, handoff_steps)
        self.handoff_tokens = max(2000, handoff_tokens)

        self.phase = 1
        self.steps_in_phase = 0
        self.handoff_count = 0
        self.collapse_count = 0
        self.milestones: list[str] = []
        self._attempt_start_idx: int | None = None
        self._attempt_errors: int = 0

        self.system_msg = {"role": "system", "content": build_system_prompt(str(runtime.workdir), env_data=env_data)}
        user_start = f"{prior_context}\n\n[Поточний запит]\n{goal}" if prior_context else goal
        self.messages: list[dict[str, Any]] = [
            self.system_msg,
            {"role": "user", "content": user_start},
        ]

    def estimate_tokens(self) -> int:
        return max(1, len(json.dumps(self.messages, ensure_ascii=False)) // 4)

    def add_assistant(self, assistant_msg: dict[str, Any]) -> None:
        if self._attempt_start_idx is None:
            self._attempt_start_idx = len(self.messages)
        msg = dict(assistant_msg)
        if not msg.get("tool_calls") and not str(msg.get("content") or "").strip():
            msg["content"] = "(відповідь)"
        self.messages.append(msg)
        self.steps_in_phase += 1

    def add_tool_results(self, results: list[tuple[str, str, dict[str, Any]]]) -> None:
        """Append tool responses, track failure streaks, and Collapse-on-Green once fixed."""
        had_error = False
        had_success = False
        summary_bits: list[str] = []

        for call_id, name, out in results:
            ok = bool(out.get("ok", True)) and not out.get("syntax_warning")
            if ok:
                had_success = True
            else:
                had_error = True

            if name in ("write", "edit") and out.get("ok"):
                summary_bits.append(f"{name} {out.get('path', '')}")
            elif name == "exec" and out.get("ok"):
                if out.get("background"):
                    summary_bits.append(f"bg pid={out.get('pid')} ({out.get('cmd', '')[:40]})")
                else:
                    summary_bits.append("exec ok")

            self.messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": json.dumps(out, ensure_ascii=False),
            })

        if had_error:
            self._attempt_errors += 1
        elif had_success:
            if summary_bits:
                milestone = ", ".join(summary_bits)
                if milestone not in self.milestones:
                    self.milestones.append(milestone)
            # Collapse-on-Green: preserve strict role alternation (assistant -> user) without user-after-user or tool-after-user
            if self._attempt_errors > 0 and self._attempt_start_idx is not None and self._attempt_start_idx >= 2:
                preserved_prefix = self.messages[: self._attempt_start_idx]
                summary_text = "; ".join(summary_bits) or "помилки виправлено"
                self.messages = [
                    *preserved_prefix,
                    {"role": "assistant", "content": f"Зроблено: {summary_text}."},
                    {
                        "role": "user",
                        "content": "[Collapse-on-Green] Проміжні помилки прибрано. Якщо за початковою задачею ще є незавершені кроки — виконай їх; якщо все готово — дай фінальну відповідь.",
                    },
                ]
                self.collapse_count += 1
            self._attempt_start_idx = None
            self._attempt_errors = 0

    def add_user_nudge(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def should_handoff(self) -> bool:
        return self.steps_in_phase >= self.handoff_steps or self.estimate_tokens() >= self.handoff_tokens

    def perform_handoff(self) -> dict[str, Any]:
        """Reset conversation to fresh Step-1 context carrying only Goal + Workspace Snapshot."""
        snap = self.runtime.status_snapshot()
        blocks = [self.goal, "", "[Workspace Snapshot — нова чиста фаза]"]
        if self.milestones:
            blocks.append("Виконані віхи:\n" + "\n".join(f"- [✓] {m}" for m in self.milestones[-10:]))
        if snap["modified_files"]:
            blocks.append("Змінені файли: " + ", ".join(snap["modified_files"]))
        if snap["alive_processes"]:
            procs = ", ".join(f"pid={p['pid']} ({p['cmd']})" for p in snap["alive_processes"])
            blocks.append("Активні фонові процеси: " + procs)
        if snap["syntax_errors"]:
            errs = "; ".join(f"{k}: {v}" for k, v in snap["syntax_errors"].items())
            blocks.append("Помилки синтаксису: " + errs)
        ws = self.runtime.working_set.render()
        if ws:
            blocks.append("Актуальний вміст активних файлів:\n" + ws)

        self.phase += 1
        self.steps_in_phase = 0
        self.handoff_count += 1
        self._attempt_start_idx = None
        self._attempt_errors = 0
        self.messages = [
            self.system_msg,
            {"role": "user", "content": "\n\n".join(blocks)},
        ]
        return {
            "phase": self.phase,
            "handoff_count": self.handoff_count,
            "modified_files": snap["modified_files"],
            "alive_processes": snap["alive_processes"],
        }
