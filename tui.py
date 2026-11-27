"""Pi-style terminal TUI for ORB with truecolor differentiation, italic thinking, and tool blocks.

Run:
    python tui.py
    python orb.py
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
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
) -> None:
    width, rows = _term_size()
    scroll_bottom = max(4, rows - DOCK_HEIGHT)
    print(f"\033[1;{scroll_bottom}r", end="")
    tok_str = (
        f"ctx:{_fmt_tokens(last_prompt_tokens)} Σ↑{_fmt_tokens(prompt_tokens)} ↓{_fmt_tokens(completion_tokens)}"
        if (prompt_tokens or completion_tokens)
        else f"~{est_tokens}t"
    )
    left = f"~  {tok_str} · steps:{steps}/{max_steps} · mode:{mode} · allow:{','.join(allow) or '—'}"
    right = f"/ commands · {cfg.model if mode == 'openai' else mode}"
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
    print(
        f"\n{BOLD}{FG_CYAN}orb{RESET} {FG_MUTED}· harness tui{RESET}  "
        f"[{FG_CYAN}{mode}{RESET}] [{cfg.model} · {key_state}] "
        f"[allow:{','.join(allow) or '—'}] [max_steps:{max_steps}] [verbose:{'on' if verbose else 'off'}]"
    )
    print(
        f"{FG_MUTED}Команди: /provider, /mcp, /test, /timeout <сек>, /openai, /auto, /calc, /weather, /stall, /verbose, /web, /help, /quit{RESET}"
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


def print_events(res: dict, verbose: bool, elapsed_s: float = 0.0) -> int:
    events = res.get("events", [])
    last_tokens = 0
    pending_header: str | None = None
    reply = ""

    for ev in events:
        kind = ev["kind"]
        if kind == "token_count":
            # Extract approximate token count if present
            title = ev.get("title", "")
            for tok in title.split():
                if tok.isdigit():
                    last_tokens = int(tok)
            if verbose:
                print(f"  {FG_AMBER}[system]{RESET} {FG_MUTED}{title} — {ev.get('detail', '')}{RESET}")
            continue

        if kind == "thinking":
            render_thinking(ev.get("detail", ""))
            continue

        if kind == "tool_call":
            pending_header = _format_tool_header(ev["title"], ev.get("detail", ""))
            continue

        if kind in ("tool_result", "tool_error"):
            header = pending_header or ev["title"]
            pending_header = None
            detail = ev.get("detail", "")
            elapsed = (ev.get("data") or {}).get("elapsed_s")
            render_tool_block(
                header=header,
                output_lines=detail.splitlines() if detail else [],
                ok=(kind == "tool_result"),
                elapsed_s=elapsed,
            )
            continue

        if kind == "check":
            ok = "так" in ev.get("title", "")
            color = FG_GREEN if ok else FG_AMBER
            print(f"\n  {color}✓ {ev['title']}{RESET} {FG_MUTED}— {ev.get('detail', '')}{RESET}")
            continue

        if kind == "turn_end":
            reply = ev.get("detail", "")
            continue

        if kind in ("stall", "duplicate", "circuit_breaker", "budget", "adapter_error"):
            render_tool_block(
                header=f"[{ev['tag']}] {ev['title']}",
                output_lines=ev.get("detail", "").splitlines(),
                ok=False,
            )
            continue

        if verbose and kind in ("plugin_load", "teardown", "turn_start", "compact"):
            tag_c = FG_AMBER if ev["tag"] == "system" else FG_CYAN
            print(f"  {tag_c}[{ev['tag']}]{RESET} {ev['kind']}: {ev['title']} {FG_MUTED}— {ev.get('detail', '')}{RESET}")

    if reply:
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

    return last_tokens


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
    max_steps = 6
    verbose = False
    last_steps = 0
    last_tokens = 0
    last_prompt_tokens = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    print("\033[2J\033[H", end="")
    _setup_scroll_region()
    print_header(cfg, mode, allow, max_steps, verbose)

    try:
        workdir = Path.cwd()
        log_path = workdir / ".orb" / "run.jsonl"

        while True:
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
                )
                try:
                    line = input(f"{FG_CYAN}orb>{RESET} ").strip()
                except (EOFError, KeyboardInterrupt):
                    _focus_scroll_region()
                    print("\nВихід.")
                    break

                _focus_scroll_region()
                print()

                if not line:
                    continue
                if line in ("/quit", "/exit", "/q"):
                    break
                if line == "/help":
                    print_header(cfg, mode, allow, max_steps, verbose)
                    continue
                if line == "/verbose":
                    verbose = not verbose
                    print(f"verbose = {'on' if verbose else 'off'}")
                    continue
                if line == "/provider":
                    configure_provider(cfg)
                    if cfg.api_key:
                        mode = "openai"
                    continue
                if line == "/mcp":
                    from plugins.mcp import load_mcp_configs
                    servers = load_mcp_configs(workdir)
                    if not servers:
                        print(f"{FG_MUTED}MCP-сервери не налаштовані (додайте `mcp_servers` у obert_config.json або mcp.json).{RESET}")
                    else:
                        print(f"{BOLD}Налаштовані MCP-сервери:{RESET}")
                        for s_name, s_spec in servers.items():
                            print(f"  - {FG_CYAN}{s_name}{RESET}: {s_spec.get('command')} {' '.join(s_spec.get('args') or [])}")
                    continue
                if line == "/test":
                    print(f"{FG_MUTED}Перевіряю {cfg.base_url}/models ...{RESET}")
                    probe = OpenAICompatibleAdapter.test_connection(cfg, timeout=5)
                    if probe["ok"]:
                        models = ", ".join(probe["models"][:8]) or "(список порожній)"
                        print(f"{FG_GREEN}З'єднання OK.{RESET} Доступні моделі: {models}")
                    else:
                        print(f"{FG_RED}З'єднання не вдалося:{RESET} {probe['error']}")
                    continue
                if line.startswith("/timeout "):
                    try:
                        cfg.timeout = max(5, int(line.split()[1]))
                        cfg.save(CONFIG_PATH)
                        print(f"timeout = {cfg.timeout}s (збережено)")
                    except ValueError:
                        print("Приклад: /timeout 30")
                    continue
                if line == "/web":
                    _reset_scroll_region()
                    serve(open_browser=True)
                    _setup_scroll_region()
                    continue
                if line == "/auto":
                    mode = "auto"
                    print(f"{FG_CYAN}Режим: auto (локальний без ключа){RESET}")
                    continue
                if line == "/openai":
                    mode = "openai"
                    print(f"{FG_CYAN}Режим: OpenAI-сумісний провайдер ({cfg.model}).{RESET}")
                    continue
                if line == "/calc":
                    mode, allow, max_steps = "calc-gap", [], 6
                    line = "Зроби калькулятор у стилі macOS на одній HTML-сторінці."
                elif line == "/weather":
                    mode, allow, max_steps = "weather-ok", ["wttr.in"], 6
                    line = "Яка зараз погода в Берліні?"
                elif line == "/stall":
                    mode, allow, max_steps = "weather-stall", [], 6
                    line = "Яка зараз погода в Берліні?"
                elif line.startswith("/allow"):
                    raw = line[6:].strip()
                    allow = [] if raw in ("", "-", "none") else [s.strip() for s in raw.split(",") if s.strip()]
                    print(f"allowlist = {allow or ['—']}")
                    continue

                render_user_message(line)
                runner = (lambda _cmd: "Berlin: +7°C") if mode == "weather-ok" else None
                ctx = Context(workdir=workdir, allowlist=allow, logger=JsonlLogger(log_path), command_runner=runner)
                harness = Harness(ctx=ctx)

                if mode == "openai":
                    adapter = OpenAICompatibleAdapter(cfg)
                    validate_path = None
                    validate_profile = "general"
                elif mode == "calc-gap":
                    adapter = CalculatorAdapter("index.html")
                    validate_path = "index.html"
                    validate_profile = "calculator"
                elif mode in ("weather-ok", "weather-stall"):
                    adapter = WeatherAdapter()
                    validate_path = None
                    validate_profile = "general"
                else:
                    adapter = AutoDemoAdapter()
                    is_calc = any(w in line.lower() for w in ("калькулятор", "calculator"))
                    validate_path = "index.html" if is_calc else None
                    validate_profile = "calculator" if is_calc else "general"

                orch = Orchestrator(harness, adapter, max_steps=max_steps)
                spinner = _HermesSpinner("deliberating...")
                t_start = time.monotonic()
                spinner.start()
                try:
                    res = orch.run(
                        line,
                        plugins_dir=PLUGINS_DIR,
                        validate_path=validate_path,
                        validate_profile=validate_profile,
                    )
                    spinner.stop()
                    elapsed_total = time.monotonic() - t_start
                    last_steps = res.get("steps", 0)
                    last_tokens = print_events(res, verbose=verbose, elapsed_s=elapsed_total)
                    metrics = res.get("metrics") or {}
                    last_prompt_tokens = int(metrics.get("last_prompt_tokens", 0) or 0)
                    total_prompt_tokens += int(metrics.get("prompt_tokens", 0) or 0)
                    total_completion_tokens += int(metrics.get("completion_tokens", 0) or 0)
                except KeyboardInterrupt:
                    spinner.stop()
                    print(f"\n{FG_AMBER}⏹ Перервано користувачем (Ctrl+C).{RESET}")
                except Exception as exc:
                    spinner.stop()
                    render_tool_block("помилка запуску", [str(exc)], ok=False)
    finally:
        _reset_scroll_region()


if __name__ == "__main__":
    run_tui()
