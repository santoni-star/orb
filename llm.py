"""OpenAI-compatible SSE streaming LLM client (stdlib urllib only)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
from typing import Any, Callable, Iterable
import urllib.error
import urllib.request

from config import ProviderConfig
from tools import TOOL_SCHEMAS


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = "{}"
    parse_error: str = ""


@dataclass
class LLMResponse:
    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    assistant_message: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False


def _split_inline_think(text: str) -> tuple[str, str]:
    thinking_parts: list[str] = []
    clean = text
    while "<think>" in clean and "</think>" in clean:
        start = clean.find("<think>")
        end = clean.find("</think>", start)
        if end == -1:
            break
        inner = clean[start + 7 : end].strip()
        if inner:
            thinking_parts.append(inner)
        clean = (clean[:start] + clean[end + 8 :]).strip()
    return "\n".join(thinking_parts), clean


def _normalize_usage(raw: dict[str, Any] | None) -> dict[str, int]:
    u = raw or {}
    details = u.get("prompt_tokens_details") or {}
    cached = int(u.get("cached_tokens") or details.get("cached_tokens") or 0)
    prompt = int(u.get("prompt_tokens") or 0)
    completion = int(u.get("completion_tokens") or 0)
    total = int(u.get("total_tokens") or (prompt + completion))
    return {"prompt": prompt, "cached": cached, "completion": completion, "total": total}


def parse_json_response(data: dict[str, Any]) -> LLMResponse:
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Empty choices from LLM provider")
    msg = dict(choices[0].get("message") or {})
    raw_content = str(msg.get("content") or "")
    reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
    inline_think, clean_text = _split_inline_think(raw_content)
    if inline_think:
        reasoning = f"{reasoning}\n{inline_think}".strip() if reasoning else inline_think

    calls: list[ToolCall] = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        parse_err = ""
        if isinstance(raw_args, dict):
            parsed_args = raw_args
            raw_str = json.dumps(raw_args, ensure_ascii=False)
        else:
            raw_str = str(raw_args or "{}")
            try:
                loaded = json.loads(raw_str)
                parsed_args = loaded if isinstance(loaded, dict) else {}
            except json.JSONDecodeError as exc:
                parsed_args = {}
                parse_err = f"Invalid/truncated JSON arguments: {exc.msg}"
        calls.append(
            ToolCall(
                id=str(tc.get("id") or f"call_{idx + 1}"),
                name=str(fn.get("name") or ""),
                arguments=parsed_args,
                raw_arguments=raw_str,
                parse_error=parse_err,
            )
        )

    assistant_msg: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("tool_calls"):
        assistant_msg["tool_calls"] = msg["tool_calls"]
    finish_reason = str(choices[0].get("finish_reason") or "")
    return LLMResponse(
        text=clean_text.strip(),
        thinking=reasoning,
        tool_calls=calls,
        usage=_normalize_usage(data.get("usage")),
        assistant_message=assistant_msg,
        truncated=(finish_reason == "length"),
    )


def parse_sse_stream(
    lines: Iterable[bytes | str],
    on_stream: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Consume OpenAI SSE lines, stream thinking/text deltas, and fall back to JSON if non-SSE."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_acc: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    raw_non_sse: list[str] = []
    in_think_tag = False
    tag_carry = ""
    finish_reason = ""

    for raw_line in lines:
        line = (
            raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        ).rstrip("\r\n")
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
        if choices[0].get("finish_reason"):
            finish_reason = str(choices[0]["finish_reason"])
        delta = choices[0].get("delta") or {}

        r_chunk = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if r_chunk:
            reasoning_parts.append(r_chunk)
            if on_stream is not None:
                on_stream("thinking", r_chunk)

        c_chunk = delta.get("content") or ""
        if c_chunk:
            content_parts.append(c_chunk)
            if on_stream is not None:
                pending = tag_carry + c_chunk
                tag_carry = ""
                while pending:
                    open_idx = pending.find("<think>") if not in_think_tag else -1
                    close_idx = pending.find("</think>") if in_think_tag else -1
                    if not in_think_tag and open_idx != -1:
                        before = pending[:open_idx]
                        if before:
                            on_stream("text", before)
                        in_think_tag = True
                        pending = pending[open_idx + 7 :]
                    elif in_think_tag and close_idx != -1:
                        inner = pending[:close_idx]
                        if inner:
                            on_stream("thinking", inner)
                        in_think_tag = False
                        pending = pending[close_idx + 8 :]
                    else:
                        # Hold back trailing partial `<think>` / `</think>` prefix across chunk boundary
                        target_tag = "</think>" if in_think_tag else "<think>"
                        max_keep = min(len(pending), len(target_tag) - 1)
                        carry_len = 0
                        for k in range(max_keep, 0, -1):
                            if target_tag.startswith(pending[-k:]):
                                carry_len = k
                                break
                        emit = pending[:-carry_len] if carry_len else pending
                        tag_carry = pending[-carry_len:] if carry_len else ""
                        if emit:
                            on_stream("thinking" if in_think_tag else "text", emit)
                        pending = ""

        for tc in delta.get("tool_calls") or []:
            idx = int(tc.get("index", 0) or 0)
            slot = tool_calls_acc.setdefault(
                idx,
                {
                    "id": tc.get("id") or f"call_{idx + 1}",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]

    if on_stream is not None and tag_carry:
        on_stream("thinking" if in_think_tag else "text", tag_carry)

    if raw_non_sse:
        return json.loads("\n".join(raw_non_sse))

    message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_acc:
        message["tool_calls"] = [tool_calls_acc[k] for k in sorted(tool_calls_acc)]
    return {"choices": [{"message": message, "finish_reason": finish_reason}], "usage": usage}


class LLMClient:
    """Stateless-friendly OpenAI-compatible client with SSE streaming & retries."""

    def __init__(
        self,
        config: ProviderConfig,
        on_stream: Callable[[str, str], None] | None = None,
        retries: int = 2,
    ) -> None:
        self.config = config
        self.on_stream = on_stream
        self.retries = max(0, retries)

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = TOOL_SCHEMAS,
        stream: bool | None = None,
    ) -> LLMResponse:
        if not self.config.api_key:
            raise RuntimeError("API key is not configured (set orb_config.json or OPENAI_API_KEY).")
        use_stream = (self.on_stream is not None) if stream is None else bool(stream)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "stream": use_stream,
            "messages": messages,
        }
        if use_stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = self.config.base_url.rstrip("/") + "/chat/completions"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                    if use_stream:
                        raw_dict = parse_sse_stream(resp, on_stream=self.on_stream)
                    else:
                        raw_dict = json.loads(resp.read().decode("utf-8"))
                    return parse_json_response(raw_dict)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(min(2.0, 0.5 * (attempt + 1)))
                    last_exc = RuntimeError(f"HTTP {exc.code}: {err_body[:300]}")
                    continue
                raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body[:300]}") from exc
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                last_exc = RuntimeError(f"Connection failed ({url}, timeout={self.config.timeout}s): {exc}")
                if attempt < self.retries:
                    time.sleep(min(2.0, 0.5 * (attempt + 1)))
                    continue
                raise last_exc from exc
        raise last_exc or RuntimeError("LLM request failed")

    @staticmethod
    def test_connection(config: ProviderConfig, timeout: int = 5) -> dict[str, Any]:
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
