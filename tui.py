"""Minimalist thread-safe TUI for ORB v2 with live SSE streaming and non-blocking input."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import select
import shutil
import sys
import textwrap
import threading
import time
from typing import Any

from agent import AgentSession, JsonlLogger, aggregate_summaries
from config import DEFAULT_CONFIG_PATH, ProviderConfig
from env_store import format_env_update_line, load_or_probe_environment
from llm import LLMClient
from tools import ToolRuntime


def _enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


_enable_windows_ansi()

RESET = "\033[0m"
BOLD = "\033[1m"
ITALIC = "\033[3m"

FG_TEXT = "\033[38;2;230;233;239m"
FG_THINK = "\033[38;2;156;163;175m"
FG_MUTED = "\033[38;2;120;128;145m"
FG_CYAN = "\033[38;2;122;162;247m"
FG_GREEN = "\033[38;2;158;206;106m"
FG_AMBER = "\033[38;2;224;175;104m"
FG_RED = "\033[38;2;247;118;142m"

BG_USER = "\033[48;2;28;43;75m"
BG_TOOL_OK = "\033[48;2;21;37;21m"
BG_TOOL_ERR = "\033[48;2;48;20;24m"

DOCK_HEIGHT = 4
_TERM_LOCK = threading.RLock()

SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/provider", "налаштувати OpenAI-сумісний провайдер"),
    ("/test", "перевірити з'єднання з API (/models)"),
    ("/steps", "ліміт кроків (/steps 24 або /steps 0 = без ліміту)"),
    ("/stop", "зупинити поточний хід"),
    ("/ps", "показати активні фонові процеси"),
    ("/stat", "статистика токенів, кешу, фаз і handoff-ів"),
    ("/verbose", "увімкнути/вимкнути докладні системні події"),
    ("/new", "почати нову чисту сесію (скинути пам'ять діалогу)"),
    ("/reset", "прибрати запущені фонові процеси сесії"),
    ("/help", "показати довідку"),
    ("/quit", "вийти з ORB"),
]


def match_slash_commands(prefix: str) -> list[tuple[str, str]]:
    if not prefix.startswith("/"):
        return []
    q = prefix.split()[0].lower()
    return [(cmd, desc) for cmd, desc in SLASH_COMMANDS if cmd.startswith(q)]


def parse_steps_arg(raw: str) -> int:
    token = raw.strip().lower()
    if token in ("0", "inf", "unlimited", "off", "none", "∞"):
        return 0
    val = int(token)
    if val < 0:
        raise ValueError("steps must be >= 0")
    return val


def format_step_status(steps: int, limit: int) -> str:
    if limit <= 0:
        return f"кроки: {steps}/∞"
    remaining = max(0, limit - steps)
    return f"кроки: {steps}/{limit} (залиш. {remaining})"


def _fmt_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _term_size() -> tuple[int, int]:
    size = shutil.get_terminal_size((80, 24))
    return max(20, size.columns), max(10, size.lines)


def _setup_scroll_region() -> None:
    _, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    print(f"\033[1;{scroll_bottom}r\033[1;1H", end="", flush=True)


def _reset_scroll_region() -> None:
    _, rows = _term_size()
    print(f"\033[r\033[{rows};1H", flush=True)


def _focus_scroll_region() -> None:
    _, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    print(f"\033[{scroll_bottom};1H", end="", flush=True)


_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _render_block(lines: list[str], bg: str, fg: str = FG_TEXT, bold_first: bool = False) -> None:
    width, _ = _term_size()
    inner = max(20, width - 4)
    print()
    print(f"{bg}{' ' * width}{RESET}")
    for idx, raw_line in enumerate(lines):
        clean_line = _ANSI_STRIP_RE.sub("", str(raw_line)).replace("\r", "").expandtabs(4)
        wrapped = (
            textwrap.wrap(
                clean_line,
                width=inner,
                replace_whitespace=False,
                break_long_words=True,
                break_on_hyphens=False,
            )
            or [""]
        )
        for w_idx, chunk in enumerate(wrapped):
            style = BOLD if (bold_first and idx == 0 and w_idx == 0) else ""
            pad = " " * max(0, width - 2 - len(chunk))
            print(f"{bg}{fg}{style}  {chunk}{pad}{RESET}")
    print(f"{bg}{' ' * width}{RESET}")


def render_tool_block(header: str, output_lines: list[str], ok: bool = True, elapsed_s: float | None = None) -> None:
    lines = [header]
    if output_lines:
        lines.append("")
        if len(output_lines) > 10:
            lines.append(f"... ({len(output_lines) - 10} earlier lines)")
            lines.extend(output_lines[-10:])
        else:
            lines.extend(output_lines)
    if elapsed_s is not None:
        lines.append("")
        lines.append(f"Took {elapsed_s:.2f}s")
    _render_block(lines, bg=BG_TOOL_OK if ok else BG_TOOL_ERR, fg=FG_TEXT if ok else FG_RED, bold_first=True)


class _WinConsoleReader:
    """Non-blocking Win32 ReadConsoleInputW reader (avoids CRT kbhit/getwch Unicode & focus hangs)."""

    def __init__(self) -> None:
        self._available = False
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class KEY_EVENT_RECORD(ctypes.Structure):
                _fields_ = [
                    ("bKeyDown", wintypes.BOOL),
                    ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD),
                    ("wVirtualScanCode", wintypes.WORD),
                    ("UnicodeChar", wintypes.WCHAR),
                    ("dwControlKeyState", wintypes.DWORD),
                ]

            class EVENT_UNION(ctypes.Union):
                _fields_ = [("KeyEvent", KEY_EVENT_RECORD), ("_pad", ctypes.c_byte * 16)]

            class INPUT_RECORD(ctypes.Structure):
                _fields_ = [("EventType", wintypes.WORD), ("Event", EVENT_UNION)]

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h_in = k32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = wintypes.DWORD()
            if h_in and k32.GetConsoleMode(h_in, ctypes.byref(mode)):
                self._k32 = k32
                self._h_in = h_in
                self._ctypes = ctypes
                self._wintypes = wintypes
                self._INPUT_RECORD = INPUT_RECORD
                self._available = True
        except Exception:
            self._available = False

    def poll(self, timeout: float = 0.05) -> str | None:
        if not self._available:
            return _poll_msvcrt(timeout)
        cnt = self._wintypes.DWORD(0)
        if not self._k32.GetNumberOfConsoleInputEvents(self._h_in, self._ctypes.byref(cnt)):
            return _poll_msvcrt(timeout)
        if cnt.value == 0:
            if timeout > 0:
                time.sleep(timeout)
            return None

        vk_nav = {
            0x26: "UP",
            0x28: "DOWN",
            0x25: "LEFT",
            0x27: "RIGHT",
            0x24: "HOME",
            0x23: "END",
            0x2E: "DEL",
        }
        rec = self._INPUT_RECORD()
        read_cnt = self._wintypes.DWORD(0)
        for _ in range(min(32, int(cnt.value))):
            if not self._k32.ReadConsoleInputW(self._h_in, self._ctypes.byref(rec), 1, self._ctypes.byref(read_cnt)) or read_cnt.value == 0:
                break
            if rec.EventType != 0x0001:  # KEY_EVENT
                continue
            ke = rec.Event.KeyEvent
            if not ke.bKeyDown:
                continue
            vk = int(ke.wVirtualKeyCode)
            ch = str(ke.UnicodeChar or "")
            ctrl_state = int(ke.dwControlKeyState)
            ctrl_held = bool(ctrl_state & 0x000C) and not bool(ctrl_state & 0x0001)  # Ctrl without AltGr
            if vk == 0x25 and ctrl_held:
                return "CTRL_LEFT"
            if vk == 0x27 and ctrl_held:
                return "CTRL_RIGHT"
            if vk in vk_nav:
                return vk_nav[vk]
            if vk == 0x08:
                return "CTRL_BACKSPACE" if ctrl_held else "BACKSPACE"
            if vk == 0x09:
                return "TAB"
            if vk == 0x0D:
                return "ENTER"
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x04":
                raise EOFError
            if ch == "\x17":
                return "CTRL_BACKSPACE"
            if ch and ch != "\x00" and ch.isprintable():
                return ch
        return None


_WIN_READER: _WinConsoleReader | None = None


def _read_key_windows() -> str:
    import msvcrt

    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        if not msvcrt.kbhit():
            time.sleep(0.01)
            if not msvcrt.kbhit():
                return ""
        code = msvcrt.getwch()
        return {
            "H": "UP",
            "P": "DOWN",
            "K": "LEFT",
            "M": "RIGHT",
            "G": "HOME",
            "O": "END",
            "S": "DEL",
            "s": "CTRL_LEFT",
            "t": "CTRL_RIGHT",
        }.get(code, "")
    if ch == "\x1b":
        if msvcrt.kbhit():
            nxt = msvcrt.getwch()
            if nxt == "O" and msvcrt.kbhit():
                code = msvcrt.getwch()
                return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END"}.get(code, "")
            if nxt == "[" and msvcrt.kbhit():
                seq = []
                for _ in range(6):
                    c = msvcrt.getwch()
                    seq.append(c)
                    if c.isalpha() or c == "~" or not msvcrt.kbhit():
                        break
                tail = "".join(seq)
                vt_map = {
                    "A": "UP",
                    "B": "DOWN",
                    "C": "RIGHT",
                    "D": "LEFT",
                    "H": "HOME",
                    "F": "END",
                    "1~": "HOME",
                    "4~": "END",
                    "3~": "DEL",
                    "1;5C": "CTRL_RIGHT",
                    "1;5D": "CTRL_LEFT",
                }
                return vt_map.get(tail, "")
        return ""
    if ch == "\r":
        return "ENTER"
    if ch in ("\x08", "\x7f"):
        return "BACKSPACE"
    if ch == "\x17":
        return "CTRL_BACKSPACE"
    if ch == "\t":
        return "TAB"
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch == "\x04":
        raise EOFError
    return ch


def _poll_msvcrt(timeout: float = 0.05) -> str | None:
    import msvcrt

    if msvcrt.kbhit():
        return _read_key_windows()
    if timeout > 0:
        time.sleep(timeout)
    return None


def _read_key_posix() -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            if not select.select([sys.stdin], [], [], 0.02)[0]:
                return ""
            nxt = sys.stdin.read(1)
            if nxt == "O" and select.select([sys.stdin], [], [], 0.02)[0]:
                code = sys.stdin.read(1)
                return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END"}.get(code, "")
            if nxt == "[" and select.select([sys.stdin], [], [], 0.02)[0]:
                seq = []
                for _ in range(6):
                    c = sys.stdin.read(1)
                    seq.append(c)
                    if c.isalpha() or c == "~" or not select.select([sys.stdin], [], [], 0.01)[0]:
                        break
                tail = "".join(seq)
                return {
                    "A": "UP",
                    "B": "DOWN",
                    "C": "RIGHT",
                    "D": "LEFT",
                    "H": "HOME",
                    "F": "END",
                    "1~": "HOME",
                    "4~": "END",
                    "3~": "DEL",
                    "1;5C": "CTRL_RIGHT",
                    "1;5D": "CTRL_LEFT",
                }.get(tail, "")
            return ""
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\x17":
            return "CTRL_BACKSPACE"
        if ch == "\t":
            return "TAB"
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch == "\x04":
            raise EOFError
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _poll_key_nonblocking(timeout: float = 0.05) -> str | None:
    global _WIN_READER
    if os.name == "nt":
        if _WIN_READER is None:
            _WIN_READER = _WinConsoleReader()
        return _WIN_READER.poll(timeout)
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if ready:
        return _read_key_posix()
    return None


class _LiveInputState:
    """Shared non-blocking line editor state with horizontal cursor scrolling."""

    def __init__(self, prompt_text: str, history: list[str]) -> None:
        self.prompt_text = prompt_text
        self.history = history
        self.buf: list[str] = []
        self.cursor = 0
        self.view_start = 0
        self.hist_idx = len(history)
        self.draft = ""
        self.showing_hints = False

    def _window(self) -> tuple[str, int, int, int]:
        width, rows = _term_size()
        dock_row = rows - 2
        visible_prompt_len = 5  # "orb> "
        max_buf = max(10, width - visible_prompt_len - 1)
        if self.cursor < self.view_start:
            self.view_start = self.cursor
        elif self.cursor > self.view_start + max_buf:
            self.view_start = self.cursor - max_buf
        text = "".join(self.buf)
        if self.view_start > len(text):
            self.view_start = max(0, len(text) - max_buf)
        shown = text[self.view_start : self.view_start + max_buf]
        cur_col = visible_prompt_len + max(0, self.cursor - self.view_start) + 1
        return shown, dock_row, cur_col, width

    def cursor_pos(self) -> tuple[int, int]:
        _, dock_row, cur_col, _ = self._window()
        return dock_row, cur_col

    def redraw(self, on_clear_hints: Any | None = None) -> None:
        shown, dock_row, cur_col, width = self._window()
        _, rows = _term_size()
        text = "".join(self.buf)
        matches = match_slash_commands(text)
        if matches:
            self.showing_hints = True
            hint = "Tab: " + "  ".join(f"{c} ({d})" for c, d in matches[:3])
            print(f"\033[{rows};1H\033[K{FG_CYAN}{hint[:width]}{RESET}", end="")
        elif self.showing_hints:
            self.showing_hints = False
            if on_clear_hints is not None:
                on_clear_hints()
        print(f"\033[{dock_row};1H\033[K{self.prompt_text}{shown}\033[{dock_row};{cur_col}H", end="", flush=True)

    def handle_key(self, key: str) -> str | None:
        if key == "ENTER":
            submitted = "".join(self.buf).strip().strip("\ufeff").strip()
            self.buf.clear()
            self.cursor = 0
            self.view_start = 0
            self.hist_idx = len(self.history)
            self.draft = ""
            self.showing_hints = False
            return submitted
        if key == "BACKSPACE":
            if self.cursor > 0:
                self.buf.pop(self.cursor - 1)
                self.cursor -= 1
        elif key == "CTRL_BACKSPACE":
            if self.cursor > 0:
                pos = self.cursor
                while pos > 0 and self.buf[pos - 1].isspace():
                    pos -= 1
                while pos > 0 and not self.buf[pos - 1].isspace():
                    pos -= 1
                del self.buf[pos : self.cursor]
                self.cursor = pos
        elif key == "DEL":
            if self.cursor < len(self.buf):
                self.buf.pop(self.cursor)
        elif key == "LEFT" and self.cursor > 0:
            self.cursor -= 1
        elif key == "RIGHT" and self.cursor < len(self.buf):
            self.cursor += 1
        elif key == "CTRL_LEFT":
            pos = self.cursor
            while pos > 0 and self.buf[pos - 1].isspace():
                pos -= 1
            while pos > 0 and not self.buf[pos - 1].isspace():
                pos -= 1
            self.cursor = pos
        elif key == "CTRL_RIGHT":
            pos = self.cursor
            n = len(self.buf)
            while pos < n and not self.buf[pos].isspace():
                pos += 1
            while pos < n and self.buf[pos].isspace():
                pos += 1
            self.cursor = pos
        elif key == "HOME":
            self.cursor = 0
        elif key == "END":
            self.cursor = len(self.buf)
        elif key == "UP" and self.history and self.hist_idx > 0:
            if self.hist_idx == len(self.history):
                self.draft = "".join(self.buf)
            self.hist_idx -= 1
            self.buf = list(self.history[self.hist_idx])
            self.cursor = len(self.buf)
        elif key == "DOWN" and self.hist_idx < len(self.history):
            self.hist_idx += 1
            nxt = self.draft if self.hist_idx == len(self.history) else self.history[self.hist_idx]
            self.buf = list(nxt)
            self.cursor = len(self.buf)
        elif key == "TAB":
            matches = match_slash_commands("".join(self.buf))
            if matches:
                completed = matches[0][0] + " "
                self.buf = list(completed)
                self.cursor = len(self.buf)
        elif len(key) == 1 and key.isprintable():
            self.buf.insert(self.cursor, key)
            self.cursor += 1
        return None


def format_self_update_line(update_info: dict[str, Any] | None) -> str:
    """Format a single TUI status line describing the self_update result."""
    if not update_info:
        return "версія актуальна"
    status = update_info.get("status")
    old_sha = str(update_info.get("old_sha") or "")
    new_sha = str(update_info.get("new_sha") or update_info.get("version_sha") or "")
    if status == "updated" and old_sha and new_sha:
        return f"ORB оновлено з {old_sha} на {new_sha}"
    if status == "up_to_date":
        return f"версія актуальна ({new_sha})" if new_sha else "версія актуальна"
    return str(update_info.get("message") or "оновлення пропущено, локальні зміни")


def format_stat_lines(log_path: Path, last_metrics: dict[str, Any], last_elapsed_s: float = 0.0) -> list[str]:
    events = JsonlLogger.read_events(log_path)
    agg = aggregate_summaries(events)
    prompt_t = agg["prompt_tokens"]
    cached_t = agg["cached_tokens"]
    cache_pct = round((cached_t / prompt_t) * 100, 1) if prompt_t else 0.0
    bg_cnt = len(last_metrics.get("alive_processes") or [])
    e_file = bool(last_metrics["env_from_file"]) if "env_from_file" in last_metrics else bool(agg.get("env_from_file"))
    e_probe = bool(last_metrics["env_probed"]) if "env_probed" in last_metrics else bool(agg.get("env_probed"))
    e_age = float(last_metrics["env_age_days"]) if "env_age_days" in last_metrics else float(agg.get("env_age_days", 0.0))
    return [
        f"1. Сесій      : {agg['sessions']} | останній час={last_elapsed_s:.2f}s",
        f"2. Кроки      : total={agg['steps']} | tool_calls={agg['tool_calls']}",
        f"3. Фази       : current={last_metrics.get('phases', 1)} | handoffs={agg['handoffs']} | collapses={agg['collapses']}",
        f"4. Токени     : prompt={prompt_t} (cached={cached_t}, {cache_pct}%) | completion={agg['completion_tokens']}",
        f"5. Фонові PID : активних={bg_cnt} | змінених файлів={len(last_metrics.get('modified_files') or [])}",
        f"6. Оточення   : env_from_file={e_file}, env_probed={e_probe}, env_age_days={e_age}",
    ]


def _format_tool_header(tool_name: str, raw_args: str) -> str:
    try:
        args = json.loads(raw_args)
    except Exception:
        return f"$ {tool_name} {raw_args}"
    if tool_name == "exec":
        bg = " [bg]" if args.get("background") else ""
        return f"$ {args.get('cmd', '')}{bg}"
    if tool_name in ("read", "write", "edit"):
        return f"{tool_name} {args.get('path', '')}"
    return f"{tool_name} {raw_args}"


def print_single_event(ev: dict[str, Any], state: dict[str, Any], verbose: bool = False, skip_thinking: bool = False) -> None:
    kind = ev.get("kind", "")
    if kind == "thinking":
        if not skip_thinking and ev.get("detail"):
            width, _ = _term_size()
            print()
            for para in ev["detail"].splitlines():
                for chunk in (textwrap.wrap(para, width=max(20, width - 2)) or [""]):
                    print(f"{ITALIC}{FG_THINK}{chunk}{RESET}")
        return
    if kind == "tool_call":
        state["pending_header"] = _format_tool_header(ev.get("title", ""), ev.get("detail", ""))
        return
    if kind in ("tool_result", "tool_error"):
        header = state.get("pending_header") or ev.get("title", "")
        state["pending_header"] = None
        elapsed = (ev.get("data") or {}).get("elapsed_s")
        detail = ev.get("detail", "")
        render_tool_block(header, detail.splitlines() if detail else [], ok=(kind == "tool_result"), elapsed_s=elapsed)
        return
    if kind in ("phase_handoff", "collapse_on_green", "fact_check"):
        print(f"  {FG_AMBER}↻ {ev.get('title', '')}{RESET} {FG_MUTED}— {ev.get('detail', '')}{RESET}")
        return
    if kind in ("error", "budget", "cancelled", "loop_guard"):
        render_tool_block(f"[{kind}] {ev.get('title', '')}", ev.get("detail", "").splitlines(), ok=False)
        return
    if kind == "turn_end":
        state["reply"] = ev.get("detail", "")
        return
    if verbose and kind in ("turn_start", "session_summary"):
        print(f"  {FG_MUTED}[{kind}] {ev.get('title', '')}{RESET}")


def print_events(
    res: dict[str, Any],
    verbose: bool = False,
    elapsed_s: float = 0.0,
    already_streamed: bool = False,
    events_printed_live: bool = False,
) -> None:
    state: dict[str, Any] = {"pending_header": None, "reply": ""}
    if not events_printed_live:
        for ev in res.get("events", []):
            print_single_event(ev, state, verbose=verbose, skip_thinking=already_streamed)
    else:
        for ev in res.get("events", []):
            if ev.get("kind") == "turn_end":
                state["reply"] = ev.get("detail", "")

    reply = state["reply"] or res.get("text", "")
    if reply and not already_streamed:
        width, _ = _term_size()
        print()
        for para in reply.splitlines():
            for chunk in (textwrap.wrap(para, width=max(20, width - 2)) or [""]):
                print(f"{FG_TEXT}{chunk}{RESET}")

    m = res.get("metrics") or {}
    tools_n = int(m.get("tool_calls", 0) or 0)
    now_str = datetime.now().strftime("%I:%M %p")
    print(f"\n{FG_MUTED}─ {elapsed_s:.1f}s · steps={res.get('steps', 0)} · tools={tools_n} · {now_str}{RESET}")


_LAST_SCROLL_BOTTOM: int = 0


def draw_bottom_dock(
    cfg: ProviderConfig,
    steps: int,
    max_steps: int,
    last_prompt_tokens: int,
    prompt_tokens: int,
    completion_tokens: int,
    running: bool = False,
    queue_len: int = 0,
) -> None:
    global _LAST_SCROLL_BOTTOM
    width, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    decstbm = f"\033[1;{scroll_bottom}r" if scroll_bottom != _LAST_SCROLL_BOTTOM else ""
    _LAST_SCROLL_BOTTOM = scroll_bottom
    tok_str = f"ctx:{_fmt_tokens(last_prompt_tokens)} Σ↑{_fmt_tokens(prompt_tokens)} ↓{_fmt_tokens(completion_tokens)}"
    step_str = format_step_status(steps, max_steps)
    badges = ("● running · " if running else "") + (f"q:{queue_len} · " if queue_len else "")
    left = f"~  {tok_str} · {step_str}"
    right = f"{badges}{cfg.model}"
    gap = max(2, width - len(left) - len(right))
    rule = "─" * width
    status = f"{left}{' ' * gap}{right}"[:width]
    print(
        f"{decstbm}"
        f"\033[{rows - 3};1H\033[K{FG_MUTED}{rule}{RESET}"
        f"\033[{rows - 2};1H\033[K"
        f"\033[{rows - 1};1H\033[K{FG_MUTED}{rule}{RESET}"
        f"\033[{rows};1H\033[K{FG_MUTED}{status}{RESET}"
        f"\033[{rows - 2};1H",
        end="",
        flush=True,
    )


def print_header(cfg: ProviderConfig, max_steps: int, verbose: bool) -> None:
    key_state = "key:ok" if cfg.api_key else "key:none"
    limit_lbl = "∞" if max_steps <= 0 else str(max_steps)
    print(f"\n{BOLD}{FG_CYAN}orb v2{RESET} {FG_MUTED}· 4 tools + CodeAct + Handoff{RESET}  [{cfg.model} · {key_state}] [max_steps:{limit_lbl}] [verbose:{'on' if verbose else 'off'}]")
    print(f"{FG_MUTED}Команди: /provider, /test, /steps <n|0>, /stop, /ps, /stat, /verbose, /reset, /help, /quit{RESET}")


def configure_provider(cfg: ProviderConfig) -> None:
    print(f"\n{BOLD}Налаштування провайдера{RESET} {FG_MUTED}(Enter = лишити поточне){RESET}")
    base = input(f"  base_url [{cfg.base_url}]: ").strip()
    if base:
        cfg.base_url = base
    model = input(f"  model [{cfg.model}]: ").strip()
    if model:
        cfg.model = model
    api_key = input(f"  api_key [{'****' if cfg.api_key else 'none'}]: ").strip()
    if api_key:
        cfg.api_key = api_key
    cfg.save(DEFAULT_CONFIG_PATH)
    print(f"{FG_GREEN}Збережено в {DEFAULT_CONFIG_PATH.name}{RESET}")


def run_tui(workdir: Path | None = None) -> None:
    cfg = ProviderConfig.load(DEFAULT_CONFIG_PATH)
    wd = (workdir or Path.cwd()).resolve()
    runtime = ToolRuntime(wd)
    log_path = wd / ".orb" / "run.jsonl"
    configured_max_steps = 24
    verbose = False
    last_steps = 0
    last_prompt_tokens = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    last_elapsed_s = 0.0
    last_metrics: dict[str, Any] = {}

    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    if is_tty:
        print("\033[2J\033[H", end="")
        _setup_scroll_region()
    print_header(cfg, configured_max_steps, verbose)
    from orb import self_update as _orb_self_update

    su_info = _orb_self_update(Path(__file__).resolve().parent)
    print(f"  {FG_CYAN}{format_self_update_line(su_info)}{RESET}")
    startup_env_res: dict[str, Any] | None = load_or_probe_environment(wd)
    env_update_line = format_env_update_line(startup_env_res)
    if env_update_line:
        print(f"  {FG_MUTED}{env_update_line}{RESET}")

    cmd_history: list[str] = []
    prompt_queue: deque[str] = deque()
    session_turns: list[str] = []
    input_state = _LiveInputState(f"{FG_CYAN}orb>{RESET} ", cmd_history)
    active_thread: threading.Thread | None = None
    cancel_event = threading.Event()
    last_term_size = _term_size()

    def _draw_status_only(is_running: bool | None = None) -> None:
        if not is_tty:
            return
        flag = is_running if is_running is not None else (active_thread is not None and active_thread.is_alive())
        draw_bottom_dock(
            cfg,
            last_steps,
            configured_max_steps,
            last_prompt_tokens,
            total_prompt_tokens,
            total_completion_tokens,
            running=flag,
            queue_len=len(prompt_queue),
        )

    def _refresh_dock(is_running: bool | None = None) -> None:
        if not is_tty:
            return
        with _TERM_LOCK:
            _draw_status_only(is_running=is_running)
            input_state.redraw(on_clear_hints=_draw_status_only)

    def _start_task(line: str) -> None:
        nonlocal active_thread
        with _TERM_LOCK:
            _focus_scroll_region()
            _render_block([line], bg=BG_USER, fg=FG_TEXT)
            if is_tty:
                input_state.redraw()

        cancel_event.clear()
        stream_state: dict[str, Any] = {"kind": None, "has_streamed": False, "has_streamed_text": False, "col": 1}
        ev_state: dict[str, Any] = {"pending_header": None, "reply": ""}

        def _on_stream(s_kind: str, chunk: str) -> None:
            with _TERM_LOCK:
                width, rows = _term_size()
                scroll_bottom = max(4, rows - DOCK_HEIGHT)
                wrap_col = max(10, width - 1)
                col = int(stream_state["col"])
                print(f"\033[{scroll_bottom};{col}H", end="")
                if stream_state["kind"] != s_kind:
                    if stream_state["has_streamed"] or col > 1:
                        print(RESET)
                    else:
                        print()
                    col = 1
                    stream_state["kind"] = s_kind
                if s_kind == "text" and chunk.strip():
                    stream_state["has_streamed_text"] = True
                color = ITALIC + FG_THINK if s_kind == "thinking" else FG_TEXT
                seg: list[str] = []
                for ch in chunk:
                    if ch == "\r":
                        continue
                    if ch == "\t":
                        ch = "    "
                    if ch == "\n":
                        if seg:
                            print(f"{color}{''.join(seg)}{RESET}", end="")
                            seg.clear()
                        print()
                        col = 1
                        continue
                    for unit in ch:
                        if col > wrap_col:
                            if seg:
                                print(f"{color}{''.join(seg)}{RESET}", end="")
                                seg.clear()
                            print()
                            col = 1
                        seg.append(unit)
                        col += 1
                if seg:
                    print(f"{color}{''.join(seg)}{RESET}", end="")
                stream_state["col"] = col
                stream_state["has_streamed"] = True
                if is_tty:
                    d_row, d_col = input_state.cursor_pos()
                    print(f"\033[{d_row};{d_col}H", end="", flush=True)
                else:
                    print("", end="", flush=True)

        def _on_event(ev: dict[str, Any]) -> None:
            with _TERM_LOCK:
                _focus_scroll_region()
                if stream_state["kind"] is not None or int(stream_state["col"]) > 1:
                    print(RESET)
                    stream_state["kind"] = None
                    stream_state["col"] = 1
                print_single_event(ev, ev_state, verbose=verbose, skip_thinking=stream_state["has_streamed"])
                if is_tty:
                    input_state.redraw(on_clear_hints=_draw_status_only)

        def _worker() -> None:
            nonlocal last_steps, last_prompt_tokens, total_prompt_tokens, total_completion_tokens
            nonlocal last_elapsed_s, last_metrics, startup_env_res
            logger = JsonlLogger(log_path, on_event=_on_event)
            client = LLMClient(cfg, on_stream=_on_stream)
            session = AgentSession(workdir=wd, config=cfg, client=client, runtime=runtime, logger=logger)
            t0 = time.monotonic()
            try:
                turn_env = startup_env_res
                startup_env_res = None
                prior_ctx = ""
                if session_turns:
                    recent = "\n".join(session_turns[-4:])
                    alive_p = runtime.alive_processes()
                    files_p = ", ".join(runtime.modified_files[-6:])
                    extra = []
                    if files_p:
                        extra.append(f"Торкнуті файли: {files_p}")
                    if alive_p:
                        extra.append("Живі процеси: " + ", ".join(f"pid={p['pid']} ({p['cmd']})" for p in alive_p))
                    prior_ctx = "[Попередній контекст цієї TUI-сесії]\n" + recent + (("\n" + "\n".join(extra)) if extra else "")
                res = session.run(
                    line,
                    max_steps=configured_max_steps,
                    cancelled=cancel_event,
                    keep_bg_alive=True,
                    env_result=turn_env,
                    prior_context=prior_ctx,
                )
                reply_short = str(res.get("text") or res.get("status") or "").strip().replace("\n", " ")[:180]
                session_turns.append(f"- User: {line[:160]} -> ORB ({res.get('status')}): {reply_short}")
                elapsed = time.monotonic() - t0
                last_steps = int(res.get("steps", 0) or 0)
                last_elapsed_s = elapsed
                last_metrics = dict(res.get("metrics") or {})
                last_prompt_tokens = int(last_metrics.get("last_prompt_tokens", 0) or 0)
                total_prompt_tokens += int(last_metrics.get("prompt_tokens", 0) or 0)
                total_completion_tokens += int(last_metrics.get("completion_tokens", 0) or 0)
                with _TERM_LOCK:
                    _focus_scroll_region()
                    if stream_state["kind"] is not None or int(stream_state["col"]) > 1:
                        print(RESET)
                    print_events(
                        res,
                        verbose=verbose,
                        elapsed_s=elapsed,
                        already_streamed=bool(stream_state["has_streamed_text"]),
                        events_printed_live=True,
                    )
            except Exception as exc:
                with _TERM_LOCK:
                    _focus_scroll_region()
                    render_tool_block("помилка", [str(exc)], ok=False)
            finally:
                _refresh_dock(is_running=False)

        if is_tty:
            active_thread = threading.Thread(target=_worker, daemon=True)
            active_thread.start()
            _refresh_dock(is_running=True)
        else:
            _worker()

    def _handle_line(line: str) -> bool:
        nonlocal configured_max_steps, verbose
        line = line.strip().strip("\ufeff").strip()
        if not line:
            return True
        if not cmd_history or cmd_history[-1] != line:
            cmd_history.append(line)
        if line in ("/quit", "/exit", "/q"):
            cancel_event.set()
            return False
        if line == "/stop":
            if active_thread is not None and active_thread.is_alive():
                cancel_event.set()
                with _TERM_LOCK:
                    _focus_scroll_region()
                    print(f"\n{FG_AMBER}⏹ Зупиняю...{RESET}")
            else:
                print(f"{FG_MUTED}Немає активного запиту.{RESET}")
            return True
        if line == "/help":
            with _TERM_LOCK:
                _focus_scroll_region()
                print_header(cfg, configured_max_steps, verbose)
            return True
        if line == "/verbose":
            verbose = not verbose
            print(f"verbose = {'on' if verbose else 'off'}")
            return True
        if line == "/ps":
            alive = runtime.alive_processes()
            print("Активні процеси:" if alive else "Немає активних фонових процесів.")
            for p in alive:
                print(f"  pid={p['pid']} · {p['cmd']}")
            return True
        if line == "/new":
            session_turns.clear()
            print("Пам'ять попередніх ходів очищено (нова чиста сесія).")
            return True
        if line == "/reset":
            runtime.cleanup_processes()
            session_turns.clear()
            print("Фонові процеси зупинено і пам'ять сесії очищено.")
            return True
        if line == "/stat":
            with _TERM_LOCK:
                _focus_scroll_region()
                _render_block(format_stat_lines(log_path, last_metrics, last_elapsed_s), bg=BG_USER, fg=FG_TEXT)
            return True
        if line == "/provider":
            configure_provider(cfg)
            return True
        if line == "/test":
            res = LLMClient.test_connection(cfg, timeout=5)
            print(f"{FG_GREEN}OK:{RESET} {res['models'][:6]}" if res["ok"] else f"{FG_RED}Помилка:{RESET} {res['error']}")
            return True
        if line == "/steps" or line.startswith("/steps "):
            raw = line[6:].strip()
            if not raw:
                print(f"max_steps = {'∞' if configured_max_steps <= 0 else configured_max_steps}")
                return True
            try:
                configured_max_steps = parse_steps_arg(raw)
                print(f"max_steps = {'∞ (без ліміту)' if configured_max_steps <= 0 else configured_max_steps}")
            except ValueError:
                print("Приклад: /steps 24 або /steps 0")
            return True

        if active_thread is not None and active_thread.is_alive():
            prompt_queue.append(line)
            with _TERM_LOCK:
                _focus_scroll_region()
                print(f"{FG_MUTED}[у черзі #{len(prompt_queue)}] {line}{RESET}")
            return True

        _start_task(line)
        return True

    try:
        _refresh_dock()
        while True:
            cur_size = _term_size()
            if is_tty and cur_size != last_term_size:
                last_term_size = cur_size
                with _TERM_LOCK:
                    globals()["_LAST_SCROLL_BOTTOM"] = 0
                    _refresh_dock()
            if active_thread is not None and not active_thread.is_alive():
                active_thread = None
                if prompt_queue:
                    _start_task(prompt_queue.popleft())
                else:
                    _refresh_dock()

            if not is_tty:
                try:
                    line = input(f"{FG_CYAN}orb>{RESET} ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not _handle_line(line):
                    break
                continue

            try:
                key = _poll_key_nonblocking(0.05)
                if not key:
                    time.sleep(0.01)
                    continue
            except (EOFError, KeyboardInterrupt):
                if active_thread is not None and active_thread.is_alive():
                    cancel_event.set()
                    continue
                break
            keys = [key]
            # Drain burst keys quickly without redundant per-key redraws
            for _ in range(15):
                extra = _poll_key_nonblocking(0.0)
                if not extra:
                    break
                keys.append(extra)

            before_snap = (tuple(input_state.buf), input_state.cursor)
            quit_requested = False
            did_submit = False
            for k in keys:
                submitted = input_state.handle_key(k)
                if submitted is not None:
                    did_submit = True
                    if not _handle_line(submitted):
                        quit_requested = True
                        break
                    _refresh_dock()
            if quit_requested:
                break
            if not did_submit and (tuple(input_state.buf), input_state.cursor) != before_snap:
                with _TERM_LOCK:
                    input_state.redraw(on_clear_hints=_draw_status_only)
    finally:
        runtime.cleanup_processes()
        if is_tty:
            _reset_scroll_region()
