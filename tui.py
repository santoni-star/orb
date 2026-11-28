"""Pi-style terminal TUI for ORB with truecolor differentiation, italic thinking, and tool blocks.

Run:
    python tui.py
    python orb.py
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import select
import shutil
import sys
import tempfile
import textwrap
import threading
import time

from adapter import (
    AutoDemoAdapter,
    CalculatorAdapter,
    OpenAICompatibleAdapter,
    ProviderConfig,
    WeatherAdapter,
)
from harness import Context, Harness, JsonlLogger, Orchestrator
from web_ui import CONFIG_PATH, PLUGINS_DIR, serve


def _enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


_enable_windows_ansi()

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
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


SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/provider", "налаштувати OpenAI-сумісний провайдер"),
    ("/mcp", "показати підключені MCP-сервери"),
    ("/test", "перевірити з'єднання з API (/models)"),
    ("/timeout", "змінити таймаут запиту (/timeout 30)"),
    ("/steps", "ліміт кроків (/steps 24 або /steps 0 = без ліміту)"),
    ("/stop", "зупинити поточне виконання"),
    ("/allow", "керувати allowlist хостів (/allow * або -)"),
    ("/openai", "перемкнути на OpenAI-сумісний режим"),
    ("/auto", "перемкнути на локальний демо-режим"),
    ("/calc", "демо: калькулятор із валідатором"),
    ("/weather", "демо: погода з allowlist"),
    ("/stall", "демо: спрацювання stall-детектора"),
    ("/verbose", "увімкнути/вимкнути повний системний лог"),
    ("/stat", "статистика задачі, субагентів, плагінів та JSONL"),
    ("/web", "відкрити веб-інтерфейс у браузері"),
    ("/help", "показати довідку"),
    ("/quit", "вийти з ORB"),
]


def match_slash_commands(prefix: str) -> list[tuple[str, str]]:
    if not prefix.startswith("/"):
        return []
    q = prefix.split()[0].lower()
    return [(cmd, desc) for cmd, desc in SLASH_COMMANDS if cmd.startswith(q)]


def _read_key_windows() -> str:
    import msvcrt
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        return {
            "H": "UP",
            "P": "DOWN",
            "K": "LEFT",
            "M": "RIGHT",
            "G": "HOME",
            "O": "END",
            "S": "DEL",
        }.get(code, "")
    if ch == "\r":
        return "ENTER"
    if ch == "\x08":
        return "BACKSPACE"
    if ch == "\t":
        return "TAB"
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch == "\x04":
        raise EOFError
    return ch


def _read_key_posix() -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            nxt = sys.stdin.read(1)
            if nxt == "[":
                code = sys.stdin.read(1)
                if code in ("A", "B", "C", "D", "H", "F"):
                    return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END"}[code]
                if code == "3":
                    sys.stdin.read(1)  # '~'
                    return "DEL"
            return ""
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\t":
            return "TAB"
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch == "\x04":
            raise EOFError
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


_TERM_LOCK = threading.RLock()


def _poll_key_nonblocking(timeout: float = 0.05) -> str | None:
    """Return a decoded keypress if available within `timeout` seconds, else None."""
    if os.name == "nt":
        import msvcrt
        if msvcrt.kbhit():
            return _read_key_windows()
        time.sleep(timeout)
        return None
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if ready:
        return _read_key_posix()
    return None


class _LiveInputState:
    """Non-blocking line editor state shared between idle input and active background runs."""

    def __init__(self, prompt_text: str, history: list[str]) -> None:
        self.prompt_text = prompt_text
        self.history = history
        self.buf: list[str] = []
        self.cursor = 0
        self.hist_idx = len(history)
        self.draft = ""

    def redraw(self) -> None:
        width, rows = _term_size()
        dock_row = rows - 2
        text = "".join(self.buf)
        matches = match_slash_commands(text)
        if matches:
            hint_items = "  ".join(f"{cmd} ({desc})" for cmd, desc in matches[:3])
            hint_line = f"Tab: {hint_items}"[:width]
            print(f"\033[{rows};1H\033[K{FG_CYAN}{hint_line}{RESET}", end="")
        visible_prompt_len = 5  # "orb> "
        max_buf = max(10, width - visible_prompt_len - 1)
        shown = text[-max_buf:] if len(text) > max_buf else text
        offset = len(text) - len(shown)
        cur_col = visible_prompt_len + max(0, self.cursor - offset) + 1
        print(f"\033[{dock_row};1H\033[K{self.prompt_text}{shown}\033[{dock_row};{cur_col}H", end="", flush=True)

    def handle_key(self, key: str) -> str | None:
        if key == "ENTER":
            submitted = "".join(self.buf).strip()
            self.buf.clear()
            self.cursor = 0
            self.hist_idx = len(self.history)
            self.draft = ""
            return submitted
        if key == "BACKSPACE":
            if self.cursor > 0:
                self.buf.pop(self.cursor - 1)
                self.cursor -= 1
        elif key == "DEL":
            if self.cursor < len(self.buf):
                self.buf.pop(self.cursor)
        elif key == "LEFT":
            if self.cursor > 0:
                self.cursor -= 1
        elif key == "RIGHT":
            if self.cursor < len(self.buf):
                self.cursor += 1
        elif key == "HOME":
            self.cursor = 0
        elif key == "END":
            self.cursor = len(self.buf)
        elif key == "UP":
            if self.history and self.hist_idx > 0:
                if self.hist_idx == len(self.history):
                    self.draft = "".join(self.buf)
                self.hist_idx -= 1
                self.buf = list(self.history[self.hist_idx])
                self.cursor = len(self.buf)
        elif key == "DOWN":
            if self.hist_idx < len(self.history):
                self.hist_idx += 1
                next_text = self.draft if self.hist_idx == len(self.history) else self.history[self.hist_idx]
                self.buf = list(next_text)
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


def read_command_line(prompt_text: str, history: list[str], dock_row: int) -> str:
    """Interactive line editor with arrow-key navigation, history, and live `/` suggestions."""
    if not sys.stdin.isatty():
        return input(prompt_text).strip()

    state = _LiveInputState(prompt_text, history)
    state.redraw()
    read_key = _read_key_windows if os.name == "nt" else _read_key_posix

    while True:
        key = read_key()
        submitted = state.handle_key(key)
        if submitted is not None:
            return submitted
        state.redraw()


def format_stat_lines(
    log_path: Path,
    metrics: dict[str, int],
    last_elapsed_s: float = 0.0,
) -> list[str]:
    """Build the 4-line /stat summary for the dock: main, subagents, plugins, JSONL totals."""
    from harness import JsonlLogger, aggregate_session_summaries

    events = JsonlLogger.read_migrated(log_path) if log_path.exists() else []
    agg = aggregate_session_summaries(events)

    # Line 1: Main task
    steps = int(metrics.get("steps", 0))
    p_tok = int(metrics.get("prompt_tokens", 0))
    c_tok = int(metrics.get("completion_tokens", 0))
    line1 = f"1. Задача    : steps={steps}, prompt={p_tok}, completion={c_tok}, час={last_elapsed_s:.1f}s"

    # Line 2: Subagents
    sub_calls = int(metrics.get("subagent_calls", 0))
    sub_toks = int(metrics.get("subagent_tokens", 0))
    sub_ok = int(metrics.get("subagent_within_limit", 0))
    line2 = f"2. Субагенти : викликів={sub_calls}, токени={sub_toks}, в ліміті(<=5k)={sub_ok}/{sub_calls}"

    # Line 3: Plugins (top failing tool + stalls)
    err_counts: dict[str, int] = {}
    for ev in events:
        if ev.get("kind") == "tool_error":
            name = str(ev.get("title", "unknown"))
            err_counts[name] = err_counts.get(name, 0) + 1
    top_err = max(err_counts.items(), key=lambda kv: kv[1])[0] if err_counts else "—"
    stalls = agg["stalls"] if agg["sessions"] else int(metrics.get("stalls", 0))
    line3 = f"3. Плагіни   : часті падіння={top_err} ({err_counts.get(top_err, 0)}), stall-и={stalls}"

    # Line 4: JSONL session totals
    total_tok = agg["parent_tokens"] + agg["subagent_tokens"]
    line4 = (
        f"4. JSONL     : сесій={agg['sessions']}, подій={len(events)}, "
        f"кроків={agg['steps']}, всього токенів={total_tok}"
    )

    # Line 5: Validation rules stats
    r_gen = int(metrics.get("rules_generated", 0)) or agg["rules_generated"]
    r_pass = int(metrics.get("rules_passed", 0)) or agg["rules_passed"]
    r_rej = int(metrics.get("rules_rejected", 0)) or agg["rules_rejected"]
    line5 = f"5. Правила   : згенеровано={r_gen}, пройшло={r_pass}, відхилено(weak_rules)={r_rej}"

    # Line 6: Blind writes (AdmittingError raised for `write`, derived from the log) and node analyses
    from harness import count_blind_writes

    bw = count_blind_writes(events)
    na = int(metrics.get("node_analyses", 0)) or agg["node_analyses"]
    line6 = f"6. Гігієна   : blind_writes={bw}, node_analyses={na}"

    # Line 7: Admitted rules stats
    adm = int(metrics.get("admitted_rules", 0))
    res_edit = int(metrics.get("resolved_by_edit", 0)) or agg.get("resolved_by_edit", 0)
    avg_res = agg.get("average_resolution_steps", 0.0)
    line7 = f"7. Допуск    : admitted_rules={adm}, resolved_by_edit={res_edit}, avg_steps={avg_res}"

    # Line 8: Subagent delegation (file vs step threshold + threshold_source) vs skipped nodes
    sub_chosen = int(metrics.get("subagent_calls", 0)) or agg.get("subagent_calls", 0)
    sub_file = int(metrics.get("subagent_calls_file", 0)) or agg.get("subagent_calls_file", 0)
    sub_step = int(metrics.get("subagent_calls_step", 0)) or agg.get("subagent_calls_step", 0)
    t_src = agg.get("threshold_source")
    if not t_src or t_src == "none":
        t_src = "file" if sub_file else ("step" if sub_step else "none")
    skipped = int(metrics.get("nodes_skipped", 0)) or agg.get("nodes_skipped", 0)
    t_depth = agg.get("tree_depth", 0) if agg.get("sessions") else int(metrics.get("tree_depth", 0))
    depth_signal = " (сигнал: декомпозиція не спрацювала)" if t_depth == 1 else ""
    line8 = (
        f"8. Делегув.  : subagent_calls={sub_chosen} (file={sub_file}/step={sub_step}), "
        f"threshold_source={t_src}, skipped={skipped}, tree_depth={t_depth}{depth_signal}"
    )
    line9 = f"9. Дерево    : tree_depth={t_depth}{depth_signal}"
    s_used = bool(agg.get("spec_used") if agg.get("sessions") else metrics.get("spec_used", 0))
    r_ver = bool(agg.get("run_verified") if agg.get("sessions") else metrics.get("run_verified", 0))
    sc_re = bool(agg.get("scripts_reused") if agg.get("sessions") else metrics.get("scripts_reused", 0))
    e_pr = bool(agg.get("env_probed") if agg.get("sessions") else metrics.get("env_probed", 0))
    bg_st = bool(agg.get("background_started") if agg.get("sessions") else metrics.get("background_started", 0))
    line10 = (
        f"10. Спека    : spec_used={s_used}, run_verified={r_ver}, "
        f"scripts_reused={sc_re}, env_probed={e_pr}, background_started={bg_st}"
    )
    ad_ret = int(metrics.get("adapter_retries", 0))
    comps = int(metrics.get("compactions", 0))
    line11 = f"11. Стійкість: adapter_retries={ad_ret}, compactions={comps}"
    line12 = f"12. Токени   : parent_tokens={agg['parent_tokens']}, subagent_tokens={agg['subagent_tokens']}"
    chk_ok = int(metrics.get("checks_passed", 0))
    chk_bad = int(metrics.get("checks_failed", 0))
    line13 = f"13. Перевірки: checks_passed={chk_ok}, checks_failed={chk_bad}, breaker={agg['breaker']}"
    lim_init = agg.get("step_limit_initial") if agg.get("sessions") else int(metrics.get("step_limit_initial", 0))
    lim_fin = agg.get("step_limit_final") if agg.get("sessions") else int(metrics.get("step_limit_final", 0))
    lim_cnt = agg.get("step_limit_raised_count") if agg.get("sessions") else int(metrics.get("step_limit_raised_count", 0))
    line14 = (
        f"14. Ліміт    : step_limit_initial={lim_init}, step_limit_final={lim_fin}, "
        f"step_limit_raised_count={lim_cnt}"
    )
    su_att = bool(agg.get("self_update_attempted") if agg.get("sessions") else metrics.get("self_update_attempted", 0))
    su_ok = bool(agg.get("self_update_success") if agg.get("sessions") else metrics.get("self_update_success", 0))
    su_sk = bool(agg.get("self_update_skipped") if agg.get("sessions") else metrics.get("self_update_skipped", 0))
    ver_sha = str((agg.get("version_sha") if agg.get("sessions") else metrics.get("version_sha")) or "") or "—"
    line15 = (
        f"15. Версія   : self_update_attempted={su_att}, self_update_success={su_ok}, "
        f"self_update_skipped={su_sk}, version_sha={ver_sha}"
    )
    return [line1, line2, line3, line4, line5, line6, line7, line8, line9, line10, line11, line12, line13, line14, line15]


def format_self_update_line(update_info: dict | None) -> str:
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


def _term_size() -> tuple[int, int]:
    size = shutil.get_terminal_size((80, 24))
    return max(20, size.columns), max(10, size.lines)


def _term_width() -> int:
    return _term_size()[0]


DOCK_HEIGHT = 4


def _setup_scroll_region() -> None:
    _, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    # Reserve bottom 4 lines for pinned input dock (rule / input / rule / status)
    print(f"\033[1;{scroll_bottom}r\033[{scroll_bottom};1H", end="", flush=True)


def _reset_scroll_region() -> None:
    _, rows = _term_size()
    print(f"\033[r\033[{rows};1H", flush=True)


def _focus_scroll_region() -> None:
    _, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    print(f"\033[{scroll_bottom};1H", end="", flush=True)


def _fmt_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def parse_steps_arg(raw: str) -> int:
    """Parse `/steps` argument: integer >= 1, or 0/'inf'/'unlimited' -> 0 (unlimited)."""
    token = raw.strip().lower()
    if token in ("0", "inf", "unlimited", "off", "none", "∞"):
        return 0
    val = int(token)
    if val < 0:
        raise ValueError("steps must be >= 0")
    return val


def format_step_status(steps: int, limit: int, raised_delta: int = 0) -> str:
    """Format remaining steps / current limit with optional `ліміт +N` badge (limit <= 0 = unlimited)."""
    if limit <= 0:
        return f"кроки: {steps}/∞ (без ліміту)"
    remaining = max(0, limit - steps)
    base = f"кроки: {steps}/{limit} (залиш. {remaining})"
    if raised_delta > 0:
        return f"{base} [ліміт +{raised_delta}]"
    return base


def draw_bottom_dock(
    cfg: ProviderConfig,
    mode: str,
    allow: list[str],
    steps: int,
    max_steps: int,
    last_prompt_tokens: int,
    prompt_tokens: int,
    completion_tokens: int,
    est_tokens: int,
    raised_delta: int = 0,
    running: bool = False,
    queue_len: int = 0,
) -> None:
    width, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    print(f"\033[1;{scroll_bottom}r", end="")
    tok_str = (
        f"ctx:{_fmt_tokens(last_prompt_tokens)} Σ↑{_fmt_tokens(prompt_tokens)} ↓{_fmt_tokens(completion_tokens)}"
        if (prompt_tokens or completion_tokens)
        else f"~{est_tokens}t"
    )
    step_str = format_step_status(steps, max_steps, raised_delta=raised_delta)
    run_badge = "● running · " if running else ""
    q_badge = f"q:{queue_len} · " if queue_len > 0 else ""
    left = f"~  {tok_str} · {step_str} · mode:{mode} · allow:{','.join(allow) or '—'}"
    right = f"{run_badge}{q_badge}/ commands · {cfg.model if mode == 'openai' else mode}"
    gap = max(2, width - len(left) - len(right))
    rule = "─" * width
    status = f"{left}{' ' * gap}{right}"[:width]
    print(
        f"\033[{rows - 3};1H\033[K{FG_MUTED}{rule}{RESET}"
        f"\033[{rows - 2};1H\033[K"
        f"\033[{rows - 1};1H\033[K{FG_MUTED}{rule}{RESET}"
        f"\033[{rows};1H\033[K{FG_MUTED}{status}{RESET}"
        f"\033[{rows - 2};1H",
        end="",
        flush=True,
    )


def _render_block(lines: list[str], bg: str, fg: str = FG_TEXT, bold_first: bool = False) -> None:
    width = _term_width()
    inner = max(20, width - 4)
    print()
    print(f"{bg}{' ' * width}{RESET}")
    for idx, raw_line in enumerate(lines):
        wrapped = textwrap.wrap(raw_line, width=inner, replace_whitespace=False) or [""]
        for w_idx, chunk in enumerate(wrapped):
            style = f"{BOLD}" if (bold_first and idx == 0 and w_idx == 0) else ""
            pad = " " * max(0, width - 2 - len(chunk))
            print(f"{bg}{fg}{style}  {chunk}{pad}{RESET}")
    print(f"{bg}{' ' * width}{RESET}")


def render_user_message(text: str) -> None:
    _render_block([text], bg=BG_USER, fg=FG_TEXT)


def render_thinking(text: str) -> None:
    width = _term_width()
    print()
    for para in text.splitlines():
        if not para.strip():
            print()
            continue
        for chunk in textwrap.wrap(para, width=max(20, width - 2)):
            print(f"{ITALIC}{FG_THINK}{chunk}{RESET}")


def render_tool_block(
    header: str,
    output_lines: list[str],
    ok: bool = True,
    elapsed_s: float | None = None,
) -> None:
    bg = BG_TOOL_OK if ok else BG_TOOL_ERR
    fg = FG_TEXT if ok else FG_RED
    lines = [header]
    if output_lines:
        lines.append("")
        if len(output_lines) > 8:
            lines.append(f"... ({len(output_lines) - 8} earlier lines)")
            lines.extend(output_lines[-8:])
        else:
            lines.extend(output_lines)
    if elapsed_s is not None:
        lines.append("")
        lines.append(f"Took {elapsed_s:.1f}s")
    _render_block(lines, bg=bg, fg=fg, bold_first=True)


    print(f"{FG_MUTED}{'─' * _term_width()}{RESET}")


def print_header(cfg: ProviderConfig, mode: str, allow: list[str], max_steps: int, verbose: bool) -> None:
    key_state = "key:ok" if cfg.api_key else "key:none"
    limit_label = "∞" if max_steps <= 0 else str(max_steps)
    print(
        f"\n{BOLD}{FG_CYAN}orb{RESET} {FG_MUTED}· harness tui{RESET}  "
        f"[{FG_CYAN}{mode}{RESET}] [{cfg.model} · {key_state}] "
        f"[allow:{','.join(allow) or '—'}] [max_steps:{limit_label}] [verbose:{'on' if verbose else 'off'}]"
    )
    print(
        f"{FG_MUTED}Команди: /provider, /mcp, /test, /timeout <сек>, /steps <n|0>, /stop, /openai, /auto, /calc, /weather, /stall, /verbose, /web, /help, /quit{RESET}"
    )


class _HermesSpinner:
    """Animated braille + kaomoji status line while the model/tools run."""

    FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    FACES = ("(¬_¬)", "(•_•)", "(◔_◔)", "(ง'̀-'́)ง")

    def __init__(self, label: str = "deliberating...") -> None:
        self.label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = time.monotonic()

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        idx = 0
        while not self._stop.is_set():
            width, _ = _term_size()
            elapsed = int(time.monotonic() - self._t0)
            frame = self.FRAMES[idx % len(self.FRAMES)]
            face = self.FACES[(idx // 8) % len(self.FACES)]
            core = f"{frame} {face} {self.label} · {elapsed}s"
            max_vis = max(10, width - 1)
            if len(core) >= max_vis:
                line = core[:max_vis]
                print(f"\r\033[2K{FG_AMBER}{line}{RESET}", end="", flush=True)
            else:
                tail = "─" * max(0, max_vis - len(core) - 1)
                print(
                    f"\r\033[2K{FG_AMBER}{frame}{RESET} {FG_THINK}{face} {self.label} · {FG_AMBER}{elapsed}s{RESET} {FG_MUTED}{tail}{RESET}",
                    end="",
                    flush=True,
                )
            idx += 1
            self._stop.wait(0.12)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
        print("\r\033[2K", end="", flush=True)


def _format_tool_header(tool_name: str, raw_args: str) -> str:
    try:
        args = json.loads(raw_args)
    except Exception:
        return f"$ {tool_name} {raw_args}"
    if tool_name == "bash":
        return f"$ {args.get('cmd', '')}"
    if tool_name in ("write", "edit", "read", "check"):
        return f"{tool_name} {args.get('path', '')}"
    return f"{tool_name} {raw_args}"


def print_single_event(
    ev: dict,
    state: dict,
    verbose: bool = False,
    skip_thinking: bool = False,
) -> None:
    """Render one harness event immediately (shared by live stream and post-run summary)."""
    kind = ev.get("kind", "")
    if kind == "token_count":
        title = ev.get("title", "")
        for tok in title.split():
            if tok.isdigit():
                state["last_tokens"] = int(tok)
        if verbose:
            print(f"  {FG_AMBER}[system]{RESET} {FG_MUTED}{title} — {ev.get('detail', '')}{RESET}")
        return

    if kind == "thinking":
        if not skip_thinking:
            render_thinking(ev.get("detail", ""))
        return

    if kind == "tool_call":
        state["pending_header"] = _format_tool_header(ev.get("title", ""), ev.get("detail", ""))
        return

    if kind in ("tool_result", "tool_error"):
        header = state.get("pending_header") or ev.get("title", "")
        state["pending_header"] = None
        detail = ev.get("detail", "")
        elapsed = (ev.get("data") or {}).get("elapsed_s")
        render_tool_block(
            header=header,
            output_lines=detail.splitlines() if detail else [],
            ok=(kind == "tool_result"),
            elapsed_s=elapsed,
        )
        return

    if kind == "check":
        ok = "так" in ev.get("title", "")
        color = FG_GREEN if ok else FG_AMBER
        print(f"\n  {color}✓ {ev['title']}{RESET} {FG_MUTED}— {ev.get('detail', '')}{RESET}")
        return

    if kind == "turn_end":
        state["reply"] = ev.get("detail", "")
        return

    if kind in ("stall", "duplicate", "circuit_breaker", "budget", "cancelled", "adapter_error"):
        render_tool_block(
            header=f"[{ev['tag']}] {ev['title']}",
            output_lines=ev.get("detail", "").splitlines(),
            ok=False,
        )
        return

    if kind == "step_limit_raised":
        if verbose:
            print(f"  {FG_AMBER}[{ev['tag']}]{RESET} {ev['kind']}: {ev['title']} {FG_MUTED}— {ev.get('detail', '')}{RESET}")
        else:
            delta = (ev.get("data") or {}).get("delta", 6)
            print(f"  {FG_AMBER}↻ ліміт +{delta}{RESET} {FG_MUTED}— {ev.get('title', '')}{RESET}")
        return

    if kind in ("subagent_calibration", "subagent_partial_retry") or (
        kind == "plan_event" and (ev.get("data") or {}).get("plan_event") in ("subagent_file_split", "subagent_step_fallback")
    ):
        print(f"  {FG_CYAN}↳ [subagent]{RESET} {ev.get('title', '')} {FG_MUTED}— {ev.get('detail', '')}{RESET}")
        return

    if verbose and kind in ("plugin_load", "teardown", "turn_start", "compact"):
        tag_c = FG_AMBER if ev["tag"] == "system" else FG_CYAN
        print(f"  {tag_c}[{ev['tag']}]{RESET} {ev['kind']}: {ev['title']} {FG_MUTED}— {ev.get('detail', '')}{RESET}")


def print_events(
    res: dict,
    verbose: bool,
    elapsed_s: float = 0.0,
    already_streamed: bool = False,
    events_printed_live: bool | None = None,
) -> int:
    live_events = already_streamed if events_printed_live is None else events_printed_live
    state: dict = {"last_tokens": 0, "pending_header": None, "reply": ""}
    if not live_events:
        for ev in res.get("events", []):
            print_single_event(ev, state, verbose=verbose)
    else:
        for ev in res.get("events", []):
            if ev.get("kind") == "token_count":
                for tok in ev.get("title", "").split():
                    if tok.isdigit():
                        state["last_tokens"] = int(tok)
            elif ev.get("kind") == "turn_end":
                state["reply"] = ev.get("detail", "")

    reply = state["reply"]
    if reply and not already_streamed:
        print()
        for para in reply.splitlines():
            if not para.strip():
                print()
            else:
                for chunk in textwrap.wrap(para, width=max(20, _term_width() - 2)):
                    print(f"{FG_TEXT}{chunk}{RESET}")

    if res.get("status") == "error" and not reply:
        render_tool_block("помилка", [str(res.get("error") or res.get("report"))], ok=False)

    # Hermes-style post-response stats line: ─ 27.6s · ran 1 command · 08:09 PM
    tool_calls = int((res.get("metrics") or {}).get("tool_calls", 0) or 0)
    cmd_part = (
        f" · ran {tool_calls} command" if tool_calls == 1
        else (f" · ran {tool_calls} commands" if tool_calls > 1 else "")
    )
    now_str = datetime.now().strftime("%I:%M %p")
    print(f"\n{FG_MUTED}─ {elapsed_s:.1f}s{cmd_part} · {now_str}{RESET}")

    return int(state["last_tokens"])


def configure_provider(cfg: ProviderConfig) -> None:
    print(f"\n{BOLD}Налаштування OpenAI-сумісного провайдера{RESET} {FG_MUTED}(Enter = залишити поточне){RESET}")
    base = input(f"  base_url [{cfg.base_url}]: ").strip()
    if base:
        cfg.base_url = base
    model = input(f"  model [{cfg.model}]: ").strip()
    if model:
        cfg.model = model
    key_hint = "****" if cfg.api_key else "порожньо"
    api_key = input(f"  api_key [{key_hint}]: ").strip()
    if api_key:
        cfg.api_key = api_key
    temp = input(f"  temperature [{cfg.temperature}]: ").strip()
    if temp:
        cfg.temperature = float(temp)
    cfg.save(CONFIG_PATH)
    print(f"{FG_GREEN}Збережено в {CONFIG_PATH.name}{RESET}")


def run_tui() -> None:
    cfg = ProviderConfig.load(CONFIG_PATH)
    mode = "openai" if cfg.api_key else "auto"
    allow: list[str] = ["*"]
    configured_max_steps = 24
    max_steps = configured_max_steps
    verbose = False
    last_steps = 0
    last_step_delta = 0
    last_tokens = 0
    last_prompt_tokens = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    last_elapsed_s = 0.0
    session_metrics: dict[str, int] = {}

    print("\033[2J\033[H", end="")
    _setup_scroll_region()
    print_header(cfg, mode, allow, max_steps, verbose)
    from orb import self_update as _orb_self_update
    su_info = _orb_self_update(Path(__file__).resolve().parent)
    print(f"  {FG_CYAN}{format_self_update_line(su_info)}{RESET}")

    try:
        workdir = Path.cwd()
        log_path = workdir / ".orb" / "run.jsonl"
        cmd_history: list[str] = []
        prompt_queue: deque[str] = deque()
        input_state = _LiveInputState(f"{FG_CYAN}orb>{RESET} ", cmd_history)
        active_thread: threading.Thread | None = None
        cancel_event = threading.Event()
        is_tty = sys.stdin.isatty()

        def _refresh_dock_and_input(is_running: bool | None = None) -> None:
            with _TERM_LOCK:
                running_flag = (
                    is_running
                    if is_running is not None
                    else (active_thread is not None and active_thread.is_alive())
                )
                draw_bottom_dock(
                    cfg,
                    mode,
                    allow,
                    last_steps,
                    max_steps,
                    last_prompt_tokens,
                    total_prompt_tokens,
                    total_completion_tokens,
                    last_tokens,
                    raised_delta=last_step_delta,
                    running=running_flag,
                    queue_len=len(prompt_queue),
                )
                if is_tty:
                    input_state.redraw()

        def _start_task(prompt_line: str) -> None:
            nonlocal mode, allow, max_steps, last_steps, last_step_delta, last_tokens
            nonlocal last_prompt_tokens, total_prompt_tokens, total_completion_tokens
            nonlocal last_elapsed_s, session_metrics, active_thread

            run_mode = mode
            run_allow = list(allow)
            run_line = prompt_line
            if run_line == "/calc":
                run_mode, run_allow, max_steps = "calc-gap", [], configured_max_steps
                run_line = "Зроби калькулятор у стилі macOS на одній HTML-сторінці."
            elif run_line == "/weather":
                run_mode, run_allow, max_steps = "weather-ok", ["wttr.in"], configured_max_steps
                run_line = "Яка зараз погода в Берліні?"
            elif run_line == "/stall":
                run_mode, run_allow, max_steps = "weather-stall", [], configured_max_steps
                run_line = "Яка зараз погода в Берліні?"

            with _TERM_LOCK:
                _focus_scroll_region()
                render_user_message(run_line)
                if is_tty:
                    input_state.redraw()

            cancel_event.clear()
            stream_state: dict = {"kind": None, "has_streamed": False, "has_streamed_text": False, "col": 1}
            ev_state: dict = {"last_tokens": 0, "pending_header": None, "reply": ""}

            def _on_stream(s_kind: str, chunk: str) -> None:
                with _TERM_LOCK:
                    width, rows = _term_size()
                    scroll_bottom = max(4, rows - DOCK_HEIGHT)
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
                    for ch in chunk:
                        if ch == "\n":
                            print(RESET)
                            col = 1
                        elif ch == "\r":
                            continue
                        else:
                            if col >= width:
                                print(RESET)
                                col = 1
                            print(f"{color}{ch}{RESET}", end="")
                            col += 1
                    print("", end="", flush=True)
                    stream_state["col"] = col
                    stream_state["has_streamed"] = True
                    if is_tty:
                        input_state.redraw()

            def _on_event(ev: dict) -> None:
                with _TERM_LOCK:
                    _focus_scroll_region()
                    if stream_state["kind"] is not None or int(stream_state["col"]) > 1:
                        print(RESET)
                        stream_state["kind"] = None
                        stream_state["col"] = 1
                    print_single_event(ev, ev_state, verbose=verbose, skip_thinking=stream_state["has_streamed"])
                    if is_tty:
                        input_state.redraw()

            def _worker() -> None:
                nonlocal last_steps, max_steps, last_step_delta, last_tokens
                nonlocal last_prompt_tokens, total_prompt_tokens, total_completion_tokens
                nonlocal last_elapsed_s, session_metrics
                runner = (lambda _cmd: "Berlin: +7°C") if run_mode == "weather-ok" else None
                ctx = Context(
                    workdir=workdir,
                    allowlist=run_allow,
                    logger=JsonlLogger(log_path, on_event=_on_event),
                    command_runner=runner,
                    self_update=su_info,
                    cancelled=cancel_event,
                )
                harness = Harness(ctx=ctx)
                if run_mode == "openai":
                    adapter = OpenAICompatibleAdapter(cfg, on_stream=_on_stream)
                    validate_path = None
                    validate_profile = "general"
                elif run_mode == "calc-gap":
                    adapter = CalculatorAdapter("index.html")
                    validate_path = "index.html"
                    validate_profile = "calculator"
                elif run_mode in ("weather-ok", "weather-stall"):
                    adapter = WeatherAdapter()
                    validate_path = None
                    validate_profile = "general"
                else:
                    adapter = AutoDemoAdapter()
                    is_calc = any(w in run_line.lower() for w in ("калькулятор", "calculator"))
                    validate_path = "index.html" if is_calc else None
                    validate_profile = "calculator" if is_calc else "general"

                orch = Orchestrator(harness, adapter, max_steps=configured_max_steps)
                t_start = time.monotonic()
                try:
                    res = orch.run(
                        run_line,
                        plugins_dir=PLUGINS_DIR,
                        validate_path=validate_path,
                        validate_profile=validate_profile,
                        use_plan=(run_mode == "openai"),
                    )
                    elapsed_total = time.monotonic() - t_start
                    last_steps = res.get("steps", 0)
                    max_steps = int(res.get("max_steps", configured_max_steps) or configured_max_steps)
                    last_elapsed_s = elapsed_total
                    with _TERM_LOCK:
                        _focus_scroll_region()
                        if stream_state["kind"] is not None:
                            print(RESET)
                        last_tokens = print_events(
                            res,
                            verbose=verbose,
                            elapsed_s=elapsed_total,
                            already_streamed=bool(stream_state["has_streamed_text"]),
                            events_printed_live=True,
                        )
                    metrics = res.get("metrics") or {}
                    last_step_delta = int(metrics.get("last_step_delta", 0) or 0)
                    session_metrics = dict(metrics)
                    last_prompt_tokens = int(metrics.get("last_prompt_tokens", 0) or 0)
                    total_prompt_tokens += int(metrics.get("prompt_tokens", 0) or 0)
                    total_completion_tokens += int(metrics.get("completion_tokens", 0) or 0)
                except Exception as exc:
                    with _TERM_LOCK:
                        _focus_scroll_region()
                        render_tool_block("помилка запуску", [str(exc)], ok=False)
                finally:
                    _refresh_dock_and_input(is_running=False)

            if is_tty:
                active_thread = threading.Thread(target=_worker, daemon=True)
                active_thread.start()
                _refresh_dock_and_input(is_running=True)
            else:
                _worker()

        def _handle_line(line: str) -> bool:
            """Handle a submitted line; return False to quit."""
            nonlocal mode, allow, configured_max_steps, max_steps, verbose, last_step_delta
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
                        print(f"\n{FG_AMBER}⏹ Зупиняю поточний хід...{RESET}")
                else:
                    print(f"{FG_MUTED}Немає активного виконання.{RESET}")
                return True
            if line == "/help":
                with _TERM_LOCK:
                    _focus_scroll_region()
                    print_header(cfg, mode, allow, configured_max_steps, verbose)
                return True
            if line == "/verbose":
                verbose = not verbose
                with _TERM_LOCK:
                    _focus_scroll_region()
                    print(f"verbose = {'on' if verbose else 'off'}")
                return True
            if line == "/stat":
                stat_lines = format_stat_lines(log_path, session_metrics, last_elapsed_s=last_elapsed_s)
                with _TERM_LOCK:
                    _focus_scroll_region()
                    _render_block(stat_lines, bg=BG_USER, fg=FG_TEXT, bold_first=False)
                return True
            if line == "/provider":
                configure_provider(cfg)
                if cfg.api_key:
                    mode = "openai"
                return True
            if line == "/mcp":
                from plugins.mcp import load_mcp_configs
                servers = load_mcp_configs(workdir)
                with _TERM_LOCK:
                    _focus_scroll_region()
                    if not servers:
                        print(f"{FG_MUTED}MCP-сервери не налаштовані (додайте `mcp_servers` у obert_config.json або mcp.json).{RESET}")
                    else:
                        print(f"{BOLD}Налаштовані MCP-сервери:{RESET}")
                        for s_name, s_spec in servers.items():
                            print(f"  - {FG_CYAN}{s_name}{RESET}: {s_spec.get('command')} {' '.join(s_spec.get('args') or [])}")
                return True
            if line == "/test":
                print(f"{FG_MUTED}Перевіряю {cfg.base_url}/models ...{RESET}")
                probe = OpenAICompatibleAdapter.test_connection(cfg, timeout=5)
                if probe["ok"]:
                    models = ", ".join(probe["models"][:8]) or "(список порожній)"
                    print(f"{FG_GREEN}З'єднання OK.{RESET} Доступні моделі: {models}")
                else:
                    print(f"{FG_RED}З'єднання не вдалося:{RESET} {probe['error']}")
                return True
            if line.startswith("/timeout "):
                try:
                    cfg.timeout = max(5, int(line.split()[1]))
                    cfg.save(CONFIG_PATH)
                    print(f"timeout = {cfg.timeout}s (збережено)")
                except ValueError:
                    print("Приклад: /timeout 30")
                return True
            if line == "/steps" or line.startswith("/steps "):
                raw = line[6:].strip()
                if not raw:
                    lbl = "∞ (без ліміту)" if configured_max_steps <= 0 else str(configured_max_steps)
                    print(f"max_steps = {lbl} (приклад: /steps 24 або /steps 0)")
                    return True
                try:
                    configured_max_steps = parse_steps_arg(raw)
                    max_steps = configured_max_steps
                    last_step_delta = 0
                    lbl = "∞ (без ліміту)" if configured_max_steps <= 0 else str(configured_max_steps)
                    print(f"max_steps = {lbl}")
                except ValueError:
                    print("Приклад: /steps 24 або /steps 0 (без ліміту)")
                return True
            if line == "/web":
                _reset_scroll_region()
                serve(open_browser=True)
                _setup_scroll_region()
                return True
            if line == "/auto":
                mode = "auto"
                print(f"{FG_CYAN}Режим: auto (локальний без ключа){RESET}")
                return True
            if line == "/openai":
                mode = "openai"
                print(f"{FG_CYAN}Режим: OpenAI-сумісний провайдер ({cfg.model}).{RESET}")
                return True
            if line.startswith("/allow"):
                raw = line[6:].strip()
                allow = [] if raw in ("", "-", "none") else [s.strip() for s in raw.split(",") if s.strip()]
                print(f"allowlist = {allow or ['—']}")
                return True

            if active_thread is not None and active_thread.is_alive():
                prompt_queue.append(line)
                with _TERM_LOCK:
                    _focus_scroll_region()
                    print(f"{FG_MUTED}[у черзі #{len(prompt_queue)}] {line}{RESET}")
                return True

            _start_task(line)
            return True

        _refresh_dock_and_input()
        while True:
            if active_thread is not None and not active_thread.is_alive():
                active_thread = None
                if prompt_queue:
                    _start_task(prompt_queue.popleft())
                else:
                    _refresh_dock_and_input()

            if not is_tty:
                try:
                    line = input(f"{FG_CYAN}orb>{RESET} ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nВихід.")
                    break
                if not _handle_line(line):
                    break
                continue

            try:
                key = _poll_key_nonblocking(0.05)
            except (EOFError, KeyboardInterrupt):
                if active_thread is not None and active_thread.is_alive():
                    cancel_event.set()
                    with _TERM_LOCK:
                        _focus_scroll_region()
                        print(f"\n{FG_AMBER}⏹ Перервано користувачем (Ctrl+C).{RESET}")
                    continue
                _focus_scroll_region()
                print("\nВихід.")
                break

            if key is None:
                continue
            submitted = input_state.handle_key(key)
            if submitted is not None:
                if not _handle_line(submitted):
                    break
                _refresh_dock_and_input()
            else:
                with _TERM_LOCK:
                    input_state.redraw()
    finally:
        _reset_scroll_region()


if __name__ == "__main__":
    run_tui()
