"""Minimal ORB v2 agent loop: multi-tool execution, Collapse-on-Green, Phase Handoff, Exit Fact-Check."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Callable

from config import ProviderConfig
from context import ContextManager, DEFAULT_HANDOFF_STEPS, DEFAULT_HANDOFF_TOKENS
from env_store import load_or_probe_environment
from llm import LLMClient, LLMResponse
from tools import TOOL_SCHEMAS, ToolRuntime


SERVER_INTENT_RE = re.compile(
    r"(?:порт[іу]?|port\s*\d+|\b\d{4,5}\s*порт|підніми[^\n.]{0,40}(?:порт|сервер|сайт|http|\d{4,5})|запусти\s+сервер|start\s+server|http\.server|localhost:\d+)",
    re.IGNORECASE,
)


def detect_server_intent(task: str) -> bool:
    """Return True when the user explicitly asked to start a server or bind a port."""
    return bool(SERVER_INTENT_RE.search(task or ""))


class JsonlLogger:
    """Append-only structured event logger with optional real-time callback."""

    def __init__(
        self,
        log_path: str | Path | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.log_path = Path(log_path) if log_path is not None else None
        self.on_event = on_event
        self.events: list[dict[str, Any]] = []
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(
        self,
        kind: str,
        title: str,
        detail: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "version": 2,
            "id": len(self.events) + 1,
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            "title": title,
            "detail": detail,
        }
        if data is not None:
            entry["data"] = data
        self.events.append(entry)
        if self.log_path is not None:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if self.on_event is not None:
            self.on_event(entry)
        return entry

    @staticmethod
    def read_events(log_path: str | Path) -> list[dict[str, Any]]:
        path = Path(log_path)
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out


def aggregate_summaries(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate session_summary entries from a JSONL log."""
    agg = {
        "sessions": 0,
        "steps": 0,
        "tool_calls": 0,
        "handoffs": 0,
        "collapses": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "env_from_file": False,
        "env_probed": False,
        "env_age_days": 0.0,
    }
    for ev in events:
        if ev.get("kind") != "session_summary":
            continue
        d = ev.get("data") or {}
        agg["sessions"] += 1
        for k in ("steps", "tool_calls", "handoffs", "collapses", "prompt_tokens", "cached_tokens", "completion_tokens"):
            agg[k] += int(d.get(k, 0) or 0)
        if "env_from_file" in d:
            agg["env_from_file"] = bool(d.get("env_from_file"))
        if "env_probed" in d:
            agg["env_probed"] = bool(d.get("env_probed"))
        if "env_age_days" in d:
            agg["env_age_days"] = float(d.get("env_age_days") or 0.0)
    return agg


class AgentSession:
    """Runs the minimalist 4-tool loop with Phase Handoffs and quiet factual verification."""

    def __init__(
        self,
        workdir: str | Path,
        config: ProviderConfig | None = None,
        client: Any | None = None,
        runtime: ToolRuntime | None = None,
        logger: JsonlLogger | None = None,
        handoff_steps: int = DEFAULT_HANDOFF_STEPS,
        handoff_tokens: int = DEFAULT_HANDOFF_TOKENS,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.config = config or ProviderConfig()
        self.client = client if client is not None else LLMClient(self.config)
        self.runtime = runtime if runtime is not None else ToolRuntime(self.workdir)
        self.logger = logger if logger is not None else JsonlLogger()
        self.handoff_steps = handoff_steps
        self.handoff_tokens = handoff_tokens

    def run(
        self,
        task: str,
        max_steps: int = 24,
        cancelled: Any | None = None,
        keep_bg_alive: bool = True,
        env_result: dict[str, Any] | None = None,
        prior_context: str = "",
    ) -> dict[str, Any]:
        env_info = env_result if env_result is not None else load_or_probe_environment(self.workdir)
        ctx_mgr = ContextManager(
            goal=task,
            runtime=self.runtime,
            handoff_steps=self.handoff_steps,
            handoff_tokens=self.handoff_tokens,
            env_data=env_info.get("env"),
            prior_context=prior_context,
        )
        t0 = time.monotonic()
        steps = 0
        tool_calls_count = 0
        prompt_tokens = 0
        cached_tokens = 0
        completion_tokens = 0
        last_prompt_tokens = 0
        last_sig: str | None = None
        repeat_count = 0
        fact_nudges = 0
        status = "running"
        final_text = ""
        needs_server = detect_server_intent(task)

        self.logger.log("turn_start", task[:120], task)

        try:
            while True:
                if cancelled is not None and (cancelled.is_set() if hasattr(cancelled, "is_set") else bool(cancelled())):
                    status = "cancelled"
                    final_text = "Зупинено користувачем."
                    self.logger.log("cancelled", "Зупинено", final_text)
                    break

                if max_steps > 0 and steps >= max_steps:
                    status = "budget"
                    final_text = f"Досягнуто ліміт кроків ({max_steps})."
                    self.logger.log("budget", "BUDGET_EXHAUSTED", final_text)
                    break

                if ctx_mgr.should_handoff():
                    h_info = ctx_mgr.perform_handoff()
                    self.logger.log(
                        "phase_handoff",
                        f"Фаза {h_info['phase']} (чистий контекст)",
                        f"handoffs={h_info['handoff_count']}, files={len(h_info['modified_files'])}",
                        data=h_info,
                    )

                steps += 1
                try:
                    resp: LLMResponse = self.client.complete(ctx_mgr.messages, tools=TOOL_SCHEMAS)
                except Exception as exc:
                    status = "error"
                    final_text = str(exc)
                    self.logger.log("error", "Помилка LLM", final_text)
                    break

                usage = resp.usage or {}
                p_tok = int(usage.get("prompt", 0) or 0)
                c_tok = int(usage.get("cached", 0) or 0)
                out_tok = int(usage.get("completion", 0) or 0)
                prompt_tokens += p_tok
                cached_tokens += c_tok
                completion_tokens += out_tok
                if p_tok:
                    last_prompt_tokens = p_tok

                if resp.thinking:
                    self.logger.log("thinking", "thinking", resp.thinking)

                if resp.tool_calls:
                    sig = json.dumps(
                        [(tc.name, tc.arguments) for tc in resp.tool_calls],
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    repeat_count = (repeat_count + 1) if sig == last_sig else 1
                    last_sig = sig
                    if repeat_count >= 4:
                        status = "loop_guard"
                        final_text = f"Виявлено зациклення однакових викликів ({resp.tool_calls[0].name} ×{repeat_count})."
                        self.logger.log("loop_guard", "LOOP_GUARD", final_text)
                        break

                    ctx_mgr.add_assistant(resp.assistant_message)
                    batch_results: list[tuple[str, str, dict[str, Any]]] = []

                    for tc in resp.tool_calls:
                        tool_calls_count += 1
                        args_preview = json.dumps(tc.arguments, ensure_ascii=False)
                        self.logger.log("tool_call", tc.name, args_preview)
                        t_tool0 = time.monotonic()
                        if tc.parse_error:
                            out = {"ok": False, "error": tc.parse_error}
                        else:
                            out = self.runtime.execute(tc.name, tc.arguments)
                        if resp.truncated:
                            out["response_truncated_hint"] = (
                                "Відповідь моделі обірвано за лімітом токенів; пиши коротше або дописуй частинами через edit."
                            )
                        elapsed = round(time.monotonic() - t_tool0, 2)
                        ok = bool(out.get("ok", True)) and not out.get("syntax_warning")
                        kind = "tool_result" if ok else "tool_error"
                        detail = str(out.get("output") or out.get("content") or out.get("error") or json.dumps(out, ensure_ascii=False))
                        self.logger.log(kind, tc.name, detail, data={**out, "elapsed_s": elapsed})
                        batch_results.append((tc.id, tc.name, out))

                    if repeat_count == 2 and batch_results:
                        batch_results[-1][2]["anti_loop_warning"] = (
                            f"[Anti-Loop] Ти вже 2 рази викликав однаковий `{resp.tool_calls[0].name}`. "
                            "НЕ повторюй той самий виклик втретє: якщо файл обрізався — допиши частинами через `edit` або `exec`."
                        )

                    prev_collapses = ctx_mgr.collapse_count
                    ctx_mgr.add_tool_results(batch_results)
                    if ctx_mgr.collapse_count > prev_collapses:
                        self.logger.log(
                            "collapse_on_green",
                            f"Згорнуто вдалу гілку (#{ctx_mgr.collapse_count})",
                            "Проміжні помилки прибрано з контексту.",
                        )
                    continue

                # No tool calls -> candidate final answer; run quiet factual exit-checks
                last_sig = None
                repeat_count = 0
                snap = self.runtime.status_snapshot()
                nudge_msg: str | None = None
                if fact_nudges < 2:
                    if snap["syntax_errors"]:
                        errs = "; ".join(f"{k}: {v}" for k, v in snap["syntax_errors"].items())
                        nudge_msg = f"[Fact-Check] У змінених файлах є синтаксичні помилки ({errs}). Виправ перед завершенням."
                    elif needs_server and not snap["alive_processes"]:
                        nudge_msg = (
                            "[Fact-Check] Задача вимагає запустити сервер/процес у фоні, але жодного активного "
                            "фонового процесу немає. Запусти його через `exec(cmd=..., background=True)` і перевір відповідь."
                        )
                    elif snap["dead_processes"] and not snap["alive_processes"]:
                        dead = snap["dead_processes"][-1]
                        nudge_msg = (
                            f"[Fact-Check] Фоновий процес pid={dead['pid']} ({dead['cmd']}) завершився з кодом "
                            f"{dead['returncode']}. Перевір і виправ запуск."
                        )

                if nudge_msg is not None:
                    fact_nudges += 1
                    ctx_mgr.add_assistant(resp.assistant_message)
                    ctx_mgr.add_user_nudge(nudge_msg)
                    self.logger.log("fact_check", "Потрібна перевірка факту", nudge_msg)
                    continue

                status = "done"
                final_text = resp.text or "Готово."
                self.logger.log("turn_end", "Завершено", final_text)
                break
        finally:
            if not keep_bg_alive:
                self.runtime.cleanup_processes()

        elapsed_s = round(time.monotonic() - t0, 2)
        summary = {
            "status": status,
            "steps": steps,
            "max_steps": max_steps,
            "phases": ctx_mgr.phase,
            "handoffs": ctx_mgr.handoff_count,
            "collapses": ctx_mgr.collapse_count,
            "tool_calls": tool_calls_count,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "completion_tokens": completion_tokens,
            "last_prompt_tokens": last_prompt_tokens or ctx_mgr.estimate_tokens(),
            "modified_files": list(self.runtime.modified_files),
            "alive_processes": self.runtime.alive_processes(),
            "env_from_file": bool(env_info.get("env_from_file", False)),
            "env_probed": bool(env_info.get("env_probed", False)),
            "env_age_days": float(env_info.get("env_age_days", 0.0)),
            "elapsed_s": elapsed_s,
        }
        self.logger.log(
            "session_summary",
            f"Підсумок ({status})",
            f"steps={steps}, phases={ctx_mgr.phase}, handoffs={ctx_mgr.handoff_count}, tokens={prompt_tokens}+{completion_tokens}",
            data=summary,
        )
        return {
            "status": status,
            "text": final_text,
            "steps": steps,
            "max_steps": max_steps,
            "metrics": summary,
            "events": list(self.logger.events),
        }

    def spawn_worker(self, subtask: str, max_steps: int = 8) -> dict[str, Any]:
        """Run an isolated clean-context sub-session sharing workdir without polluting parent context."""
        worker_runtime = ToolRuntime(self.workdir)
        worker_client = LLMClient(self.config, on_stream=None) if isinstance(self.client, LLMClient) else self.client
        worker = AgentSession(
            workdir=self.workdir,
            config=self.config,
            client=worker_client,
            runtime=worker_runtime,
            handoff_steps=max(2, max_steps),
        )
        res = worker.run(subtask, max_steps=max_steps, keep_bg_alive=True)
        return {
            "status": res["status"],
            "result": res["text"],
            "files_touched": list(worker_runtime.modified_files),
            "steps": res["steps"],
            "usage": {
                "prompt": res["metrics"]["prompt_tokens"],
                "completion": res["metrics"]["completion_tokens"],
            },
        }
