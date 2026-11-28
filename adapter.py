"""Deterministic model adapters and calculator HTML template ported from the Obert prototype."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import platform
from typing import Any, Callable
import urllib.error
import urllib.request


@dataclass
class ProviderConfig:
    """OpenAI-compatible provider settings."""

    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    temperature: float = 0.2
    timeout: int = 60

    @classmethod
    def load(cls, path: str | Path = "obert_config.json") -> "ProviderConfig":
        cfg_path = Path(path)
        data: dict[str, Any] = {}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        return cls(
            base_url=str(data.get("base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"),
            api_key=str(data.get("api_key") or os.environ.get("OPENAI_API_KEY") or ""),
            model=str(data.get("model") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"),
            temperature=float(data.get("temperature", 0.2)),
            timeout=int(data.get("timeout", 60)),
        )

    def save(self, path: str | Path = "obert_config.json") -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")

    def masked_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d["api_key"]:
            key = d["api_key"]
            d["api_key_masked"] = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
        else:
            d["api_key_masked"] = ""
        d.pop("api_key", None)
        d["has_api_key"] = bool(self.api_key)
        return d


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file from the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write full content to a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Replace a target substring in an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "find": {"type": "string"},
                    "replace": {"type": "string"},
                },
                "required": ["path", "find", "replace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command (network hosts are restricted by allowlist).",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a runnable artifact/command (set background=true for non-blocking start with pid).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "cmd": {"type": "string"},
                    "background": {"type": "boolean", "default": False},
                    "timeout": {"type": "integer", "default": 30},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check",
            "description": "Run structural, behavioral, or process_running validators.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "profile": {"type": "string"},
                    "pid": {"type": "integer"},
                    "behavioral": {"type": "boolean", "description": "ONLY set true for calculator pages with #d and #keys"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_subagent",
            "description": "делегує вузол окремому виклику моделі з ізольованим контекстом, ліміт п'ять тисяч токенів",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "max_tokens": {"type": "integer"},
                },
                "required": ["node_id"],
            },
        },
    },
]


_RULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": ["exists", "contains", "equals", "click_equals"],
            "description": "Use exists/contains/equals for HTML pages (click_equals is ONLY for #d/#keys calculator)",
        },
        "target": {"type": "string", "description": "CSS-селектор (#id, .class, tag, tag#id)"},
        "expected": {"type": "string"},
    },
    "required": ["type", "target"],
}

_SIGNATURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Сигнатура вузла-функції: вхідні параметри, очікуваний вихід, побічні ефекти",
    "properties": {
        "inputs": {"type": "array", "items": {"type": "string"}},
        "outputs": {"type": "string"},
        "side_effects": {"type": "array", "items": {"type": "string"}},
    },
}

_PLAN_NODE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "signature": _SIGNATURE_SCHEMA,
        "validation_rules": {"type": "array", "items": _RULE_SCHEMA},
    },
    "required": ["id", "title"],
}

# Virtual tools: let a live model drive the plan tree (they are mapped to orchestrator actions, never executed).
PLAN_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "plan_tree",
            "description": "Створити підзадачі кореня плану (викликай один раз, коли поточний вузол — root без дітей).",
            "parameters": {
                "type": "object",
                "properties": {"children": {"type": "array", "items": _PLAN_NODE_SCHEMA}},
                "required": ["children"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_children",
            "description": "Розбити поточний вузол на дочірні підзадачі.",
            "parameters": {
                "type": "object",
                "properties": {"children": {"type": "array", "items": _PLAN_NODE_SCHEMA}},
                "required": ["children"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rewrite_node",
            "description": "Переписати поточний вузол: нова назва/опис/validation_rules (якщо правила слабкі або вузол не вдався).",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "validation_rules": {"type": "array", "items": _RULE_SCHEMA},
                },
            },
        },
    },
]
PLAN_TOOL_ACTIONS = {"plan_tree": "plan", "add_children": "add_children", "rewrite_node": "rewrite"}

PLAN_INSTRUCTION = (
    "\n[Інструкція] Якщо поточний вузол — root без дітей, виклич plan_tree (children з id, title, description, "
    "validation_rules). Для незалежних підзадач/файлів делегуй виконання через run_subagent(node_id). "
    "Інакше виконуй вузол інструментами. Якщо є [Потрібно виправити] або активні правила — "
    "роби edit з посиланням на id/селектор із правила (спершу read файлу), а не повторний write."
)


class OpenAICompatibleAdapter:
    """Calls any OpenAI-compatible /chat/completions endpoint using stdlib urllib."""

    def __init__(
        self,
        config: ProviderConfig,
        on_stream: Callable[[str, str], None] | None = None,
    ) -> None:
        self.config = config
        self.on_stream = on_stream
        self._last_tool_call_id: str | None = None
        self._last_tool_name: str | None = None
        self._last_tool_args: dict[str, Any] = {}
        self._last_assistant_content: str | None = None
        self._messages: list[dict[str, Any]] = []
        self._progress: list[str] = []
        self._sub_adapters: dict[str, "OpenAICompatibleAdapter"] = {}

    def reset_turn(self, task: str) -> None:
        system_prompt = (
            f"ORB agent ({platform.system()}). Workdir has `obert_config.json` & `mcp.json`. "
            "Use minimum tool calls (1-2 max); never repeat steps listed in [Виконано]. "
            "On Windows use `dir`/Python, not `ls`/`pwd`. `*` in allowlist = all hosts allowed."
        )
        self._messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": task},
        ]
        self._last_tool_call_id = None
        self._last_tool_name = None
        self._last_tool_args = {}
        self._last_assistant_content = None
        self._progress = []
        self._sub_adapters = {}

    MAX_TOOL_RESULT_CHARS = 1200
    MAX_TOOL_DESC_CHARS = 120

    def _collapse_previous_tool_turns(self) -> None:
        """Keep only system + user(task + [Виконано] checklist) + latest tool turn to avoid context bloat."""
        if len(self._messages) <= 4:
            return
        # Messages structure: [system, user, ...(older assistant/tool pairs)..., latest_assistant, latest_tool]
        system_msg = self._messages[0]
        base_task = self._messages[1]["content"].split("\n\n[Виконано]")[0]
        progress_block = "\n".join(f"- [✓] {item}" for item in self._progress)
        updated_user = {
            "role": "user",
            "content": f"{base_task}\n\n[Виконано]\n{progress_block}" if progress_block else base_task,
        }
        self._messages = [system_msg, updated_user, *self._messages[-2:]]

    def build_payload(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if not self._messages:
            self.reset_turn(str(ctx.get("task", "")))
            if ctx.get("env_block"):
                self._messages[0]["content"] += "\n\n" + str(ctx["env_block"])
            if ctx.get("plan"):
                self._messages[1]["content"] += "\n\n[План]\n" + json.dumps(ctx["plan"], ensure_ascii=False) + PLAN_INSTRUCTION
            elif ctx.get("expected_selectors"):
                self._messages[1]["content"] += "\n[Очікувані селектори]: " + ", ".join(ctx["expected_selectors"])
        elif self._last_tool_call_id is not None:
            report = str(ctx.get("report", ""))
            short_summary = report.splitlines()[0][:120] if report else "ok"
            args_preview = json.dumps(self._last_tool_args, ensure_ascii=False)[:80]
            self._progress.append(f"{self._last_tool_name}({args_preview}) -> {short_summary}")

            if len(report) > self.MAX_TOOL_RESULT_CHARS:
                dropped = len(report) - self.MAX_TOOL_RESULT_CHARS
                report = f"{report[:self.MAX_TOOL_RESULT_CHARS]}\n[... обрізано {dropped} символів для економії токенів]"
            hints = ctx.get("hints") or []
            plan_note = ""
            if ctx.get("plan") and ctx["plan"].get("current"):
                c = ctx["plan"]["current"]
                plan_note = f"\n[Поточний вузол: {c.get('id')} ({c.get('status')}) — {c.get('title')}]"
            fixes = ctx.get("потрібно виправити") or []
            if fixes:
                fix_lines = "\n".join(f"- {f.get('fix_instruction', '')}" for f in fixes[:6])
                plan_note += f"\n[Потрібно виправити]\n{fix_lines}"
            tool_content = (report if not hints else f"{report}\nHints: {'; '.join(hints)}") + plan_note
            self._messages.append({
                "role": "tool",
                "tool_call_id": self._last_tool_call_id,
                "name": self._last_tool_name or "tool",
                "content": tool_content,
            })
            self._last_tool_call_id = None
            self._collapse_previous_tool_turns()
        elif self._last_assistant_content is not None or ctx.get("report"):
            if self._last_assistant_content is not None:
                self._messages.append({"role": "assistant", "content": self._last_assistant_content})
                self._last_assistant_content = None
            report = str(ctx.get("report", "") or "Продовжуй виконання поточного вузла інструментами.")
            hints = ctx.get("hints") or []
            plan_note = ""
            if ctx.get("plan") and ctx["plan"].get("current"):
                c = ctx["plan"]["current"]
                plan_note = f"\n[Поточний вузол: {c.get('id')} ({c.get('status')}) — {c.get('title')}]"
            fixes = ctx.get("потрібно виправити") or []
            if fixes:
                fix_lines = "\n".join(f"- {f.get('fix_instruction', '')}" for f in fixes[:6])
                plan_note += f"\n[Потрібно виправити]\n{fix_lines}"
            user_note = (report if not hints else f"{report}\nHints: {'; '.join(hints)}") + plan_note
            self._messages.append({"role": "user", "content": user_note})

        available = set(ctx.get("tools", []))
        tools = [t for t in TOOL_SCHEMAS if t["function"]["name"] in available]
        dynamic_schemas = ctx.get("tool_schemas") or {}
        for name, spec in dynamic_schemas.items():
            if name in available:
                desc = str(spec.get("description", ""))
                if len(desc) > self.MAX_TOOL_DESC_CHARS:
                    desc = desc[: self.MAX_TOOL_DESC_CHARS - 3] + "..."
                tools.append({
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": spec.get("parameters", {"type": "object", "properties": {}}),
                    },
                })
        payload: dict[str, Any] = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "stream": bool(self.on_stream),
            "messages": self._messages,
        }
        if ctx.get("plan"):
            tools.extend(PLAN_TOOL_SCHEMAS)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    @staticmethod
    def test_connection(config: ProviderConfig, timeout: int = 5) -> dict[str, Any]:
        """Probe GET /models on the configured OpenAI-compatible provider."""
        url = config.base_url.rstrip("/") + "/models"
        headers = {"Accept": "application/json"}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict)]
                return {"ok": True, "url": url, "models": models[:20]}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return {"ok": False, "url": url, "error": f"HTTP {exc.code}: {err_body[:200]}"}
        except Exception as exc:
            return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _extract_thinking(message: dict[str, Any], content: str) -> tuple[str, str]:
        thinking = str(message.get("reasoning_content") or message.get("reasoning") or "").strip()
        clean = content
        if "<think>" in clean and "</think>" in clean:
            start = clean.find("<think>")
            end = clean.find("</think>", start)
            if end != -1:
                inner = clean[start + 7 : end].strip()
                thinking = f"{thinking}\n{inner}".strip() if thinking else inner
                clean = (clean[:start] + clean[end + 8 :]).strip()
        return thinking, clean

    def parse_response(self, data: dict[str, Any]) -> dict[str, Any]:
        choices = data.get("choices") or []
        if not choices:
            return {"action": "error", "error": "Empty choices from provider"}
        message = choices[0].get("message") or {}
        raw_content = (message.get("content") or "").strip()
        thinking, content = self._extract_thinking(message, raw_content)
        raw_usage = data.get("usage") or {}
        usage = {
            "prompt": int(raw_usage.get("prompt_tokens", 0) or 0),
            "completion": int(raw_usage.get("completion_tokens", 0) or 0),
            "total": int(raw_usage.get("total_tokens", 0) or 0),
        }
        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            call = tool_calls[0]
            # Only the first call is executed, so keep only it in history (every tool_call id needs a tool reply).
            kept = dict(message)
            kept["tool_calls"] = [call]
            self._messages.append(kept)
            self._last_tool_call_id = call.get("id") or "call_1"
            fn = call.get("function") or {}
            name = fn.get("name", "")
            self._last_tool_name = name
            raw_args = fn.get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            self._last_tool_args = args
            if name in PLAN_TOOL_ACTIONS:
                res: dict[str, Any] = {"action": PLAN_TOOL_ACTIONS[name], **args, "usage": usage}
            else:
                res = {"action": "tool_call", "tool": name, "args": args, "usage": usage}
            if thinking:
                res["thinking"] = thinking
            elif content:
                res["thinking"] = content
            return res
        self._last_assistant_content = content or "Задачу завершено."
        res = {"action": "done", "summary": content or "Задачу завершено.", "usage": usage}
        if thinking:
            res["thinking"] = thinking
        return res

    def _parse_sse_stream(self, resp: Any) -> dict[str, Any]:
        """Consume an OpenAI-compatible SSE stream, invoking `on_stream(kind, delta)`, and return a standard completion dict."""
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        raw_non_sse: list[str] = []
        in_think_tag = False

        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            if not line.startswith("data:") and not content_parts and not reasoning_parts and not tool_calls_acc:
                raw_non_sse.append(line)
                continue
            if raw_non_sse:
                raw_non_sse.append(line)
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if chunk.get("usage"):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            r_chunk = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if r_chunk:
                reasoning_parts.append(r_chunk)
                if self.on_stream is not None:
                    self.on_stream("thinking", r_chunk)

            c_chunk = delta.get("content") or ""
            if c_chunk:
                content_parts.append(c_chunk)
                if self.on_stream is not None:
                    # Route inline <think>...</think> tokens as thinking stream
                    pending = c_chunk
                    while pending:
                        if not in_think_tag and "<think>" in pending:
                            before, rest = pending.split("<think>", 1)
                            if before:
                                self.on_stream("text", before)
                            in_think_tag = True
                            pending = rest
                        elif in_think_tag and "</think>" in pending:
                            inner, rest = pending.split("</think>", 1)
                            if inner:
                                self.on_stream("thinking", inner)
                            in_think_tag = False
                            pending = rest
                        else:
                            self.on_stream("thinking" if in_think_tag else "text", pending)
                            pending = ""

            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0) or 0)
                slot = tool_calls_acc.setdefault(
                    idx, {"id": tc.get("id") or f"call_{idx + 1}", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]

        if raw_non_sse:
            return json.loads("\n".join(raw_non_sse))

        message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if tool_calls_acc:
            message["tool_calls"] = [tool_calls_acc[k] for k in sorted(tool_calls_acc)]
        return {"choices": [{"message": message}], "usage": usage}

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                if payload.get("stream"):
                    return self._parse_sse_stream(resp)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} від {url}: {err_body[:300]}") from exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            raise RuntimeError(
                f"Немає відповіді від {url} (timeout={self.config.timeout}s): {exc}"
            ) from exc

    def _one_shot(self, system: str, user: str) -> tuple[str, dict[str, int]]:
        """Stateless side question (does not touch the main conversation history)."""
        body = self._post({
            "model": self.config.model,
            "temperature": self.config.temperature,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user[:4000]},
            ],
        })
        choices = body.get("choices") or [{}]
        text = str((choices[0].get("message") or {}).get("content") or "").strip()
        _, text = self._extract_thinking({}, text)
        raw = body.get("usage") or {}
        usage = {
            "prompt": int(raw.get("prompt_tokens", 0) or 0),
            "completion": int(raw.get("completion_tokens", 0) or 0),
            "total": int(raw.get("total_tokens", 0) or 0),
        }
        return text, usage

    def _handle_action_request(self, request: str, ctx: dict[str, Any]) -> dict[str, Any]:
        node = ctx.get("node") or {}
        if request == "node_analysis":
            fixes = [
                {"expected": f.get("expected"), "actual": f.get("actual"), "fix": f.get("fix_instruction")}
                for f in (ctx.get("failed_rules") or [])[:8]
            ]
            user = json.dumps(
                {
                    "node": {k: node.get(k) for k in ("id", "title", "description", "validation_rules")},
                    "failed_rules": fixes,
                    "history": ctx.get("history", [])[-5:],
                },
                ensure_ascii=False,
            )
            text, usage = self._one_shot(
                "Ти аналізуєш провал вузла плану. Коротко (2-3 речення, українською) поясни, чому вузол не вдався "
                "і що зробити інакше. Без markdown.",
                user,
            )
            return {"action": "done", "analysis": text or "Причину не визначено.", "usage": usage}

        # review_validation_rules
        user = json.dumps(
            {"node": {"id": node.get("id"), "title": node.get("title")}, "validation_rules": ctx.get("validation_rules")},
            ensure_ascii=False,
        )
        text, usage = self._one_shot(
            'Відповідай лише JSON: {"accept": true|false, "reason": "..."}. accept=true якщо правила перевіряють '
            "конкретні функціональні елементи (#id, текст, click_equals) і не є порожніми або тривіальними (лише body/html).",
            user,
        )
        accept = True
        reason = text
        try:
            start, end = text.find("{"), text.rfind("}")
            parsed = json.loads(text[start : end + 1]) if start != -1 and end > start else {}
            if "accept" in parsed:
                accept = bool(parsed["accept"])
                reason = str(parsed.get("reason", ""))
        except json.JSONDecodeError:
            accept = not text.lower().lstrip().startswith(("ні", "no", "false"))
        return {"action": "done", "accept": accept, "reason": reason, "usage": usage}

    def _call_subagent(self, ctx: dict[str, Any]) -> dict[str, Any]:
        node = ctx.get("node") or {}
        sub_key = str(ctx.get("sub_session_id") or node.get("id") or "sub")
        sub_adapter = self._sub_adapters.get(sub_key)
        if sub_adapter is None:
            sub_adapter = OpenAICompatibleAdapter(self.config)
            self._sub_adapters[sub_key] = sub_adapter
            tf = ctx.get("target_file") or ""
            focus_rule = (
                f"Цільовий файл: `{tf}`. Одразу створи його через `write(path='{tf}', content=...)` і заверши.\n"
                if tf
                else ""
            )
            task_text = (
                f"Subagent завдання [{node.get('id', '')}]: {node.get('title', '')}\n"
                f"{focus_rule}"
                f"{node.get('description', '')}\n"
                f"Контекст: {json.dumps(ctx.get('parent_context') or [], ensure_ascii=False)}"
            )
            sub_ctx = {
                "task": task_text,
                "step": int(ctx.get("step", 0) or 0),
                "max_steps": int(ctx.get("max_steps", 4) or 4),
                "tools": list(ctx.get("tools") or []),
                "tool_schemas": {},
                "allow": [],
                "report": "",
                "hints": [],
                "history": [],
            }
        else:
            sub_ctx = {
                "task": "",
                "step": int(ctx.get("step", 0) or 0),
                "max_steps": int(ctx.get("max_steps", 4) or 4),
                "tools": list(ctx.get("tools") or []),
                "tool_schemas": {},
                "allow": [],
                "report": str(ctx.get("report", "")),
                "hints": [],
                "history": [],
            }
        return sub_adapter.parse_response(sub_adapter._post(sub_adapter.build_payload(sub_ctx)))

    def __call__(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if not self.config.api_key:
            raise RuntimeError("Не задано API ключ для OpenAI-сумісного провайдера.")
        request = ctx.get("action_request")
        if request in ("node_analysis", "review_validation_rules"):
            return self._handle_action_request(request, ctx)
        if "node" in ctx and "parent_context" in ctx and "plan" not in ctx:
            return self._call_subagent(ctx)
        return self.parse_response(self._post(self.build_payload(ctx)))


class AutoDemoAdapter:
    """Fallback adapter when no OpenAI API key is configured: routes greetings vs demo tasks."""

    def __init__(self) -> None:
        self._calc = CalculatorAdapter("index.html")
        self._weather = WeatherAdapter()

    def __call__(self, ctx: dict[str, Any]) -> dict[str, Any]:
        task = str(ctx.get("task", "")).strip().lower()
        if any(w in task for w in ("калькулятор", "calculator", "html")):
            return self._calc(ctx)
        if any(w in task for w in ("погода", "weather", "wttr")):
            return self._weather(ctx)
        return {
            "action": "done",
            "summary": (
                "Привіт! Я агентний харнес Оберт. Зараз працює локальний демо-режим без API-ключа. "
                "Налаштуй OpenAI-сумісний провайдер через /provider (або у веб-UI), "
                "або запусти демо-сценарій: /calc, /weather, /stall."
            ),
        }


SEVEN_MARKER = "<!--DIGIT7-->"
SEVEN_BUTTON = '<button class="d" data-digit="7" type="button">7</button>'


def calculator_page(seven: bool = True) -> str:
    """Self-contained macOS-style calculator HTML page."""
    seven_cell = SEVEN_BUTTON if seven else SEVEN_MARKER
    return f"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Калькулятор</title>
<style>
  html, body {{ margin: 0; height: 100%; background: #000; color: #fff; }}
  body {{ display: grid; place-items: center; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  .calc {{ width: min(100%, 320px); padding: 16px; box-sizing: border-box; }}
  .screen {{
    min-height: 84px; display: flex; align-items: flex-end; justify-content: flex-end;
    font-size: 56px; font-weight: 300; letter-spacing: -1px; padding: 8px 6px 18px;
    font-variant-numeric: tabular-nums; overflow: hidden;
  }}
  .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }}
  button {{
    height: 64px; border: 0; border-radius: 32px; font-size: 24px; font-weight: 450;
  }}
  button:active {{ filter: brightness(1.25); }}
  .g {{ background: #a5a5a5; color: #000; }}
  .d {{ background: #333; color: #fff; }}
  .o {{ background: #ff9f0a; color: #fff; }}
  .zero {{ grid-column: span 2; text-align: left; padding-left: 26px; }}
</style>
</head>
<body>
<div class="calc">
  <div class="screen" id="d">0</div>
  <div class="grid" id="keys">
    <button class="g" data-k="c" type="button">C</button>
    <button class="g" data-k="pm" type="button">±</button>
    <button class="g" data-k="%" type="button">%</button>
    <button class="o" data-k="÷" type="button">÷</button>
    {seven_cell}
    <button class="d" data-digit="8" type="button">8</button>
    <button class="d" data-digit="9" type="button">9</button>
    <button class="o" data-k="×" type="button">×</button>
    <button class="d" data-digit="4" type="button">4</button>
    <button class="d" data-digit="5" type="button">5</button>
    <button class="d" data-digit="6" type="button">6</button>
    <button class="o" data-k="−" type="button">−</button>
    <button class="d" data-digit="1" type="button">1</button>
    <button class="d" data-digit="2" type="button">2</button>
    <button class="d" data-digit="3" type="button">3</button>
    <button class="o" data-k="+" type="button">+</button>
    <button class="d zero" data-digit="0" type="button">0</button>
    <button class="d" data-k="." type="button">,</button>
    <button class="o" data-k="=" type="button">=</button>
  </div>
</div>
</body>
</html>"""


class CalculatorAdapter:
    """Deterministic adapter for the calculator scenario (write -> read -> edit -> done)."""

    def __init__(self, target_file: str = "index.html") -> None:
        self.target_file = target_file
        self._wrote = False
        self._read = False

    def __call__(self, ctx: dict[str, Any]) -> dict[str, Any]:
        report = ctx.get("report", "")
        if not self._wrote:
            self._wrote = True
            return {
                "action": "tool_call",
                "tool": "write",
                "args": {"path": self.target_file, "content": calculator_page(seven=False)},
            }
        if not self._read:
            self._read = True
            return {
                "action": "tool_call",
                "tool": "read",
                "args": {"path": self.target_file},
            }
        if "усі перевірки зелені" in report:
            return {"action": "done", "summary": "Сторінка зібрана, структура та поведінка зелені."}
        return {
            "action": "tool_call",
            "tool": "edit",
            "args": {"path": self.target_file, "find": SEVEN_MARKER, "replace": SEVEN_BUTTON},
        }


class WeatherAdapter:
    """Deterministic adapter for the weather scenario (tests allowlist + stall detector)."""

    WEATHER_CMD = "curl https://wttr.in/Berlin?format=3"

    def __call__(self, ctx: dict[str, Any]) -> dict[str, Any]:
        report = ctx.get("report", "")
        if "Berlin:" in report:
            return {"action": "done", "summary": "Погода отримана одним успішним викликом."}
        return {
            "action": "tool_call",
            "tool": "bash",
            "args": {"cmd": self.WEATHER_CMD},
        }
