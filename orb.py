"""CLI entry point for ORB v2 (`orb`, `orb run`, `orb status`, `orb config`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from agent import AgentSession, JsonlLogger
from config import DEFAULT_CONFIG_PATH, ProviderConfig
from llm import LLMClient
from tools import ToolRuntime
from tui import configure_provider, print_events, run_tui


def cmd_status() -> None:
    cfg = ProviderConfig.load(DEFAULT_CONFIG_PATH)
    m = cfg.masked_dict()
    print("ORB v2 status")
    print(f"  config   : {DEFAULT_CONFIG_PATH}")
    print(f"  base_url : {m['base_url']}")
    print(f"  model    : {m['model']}")
    print(f"  api_key  : {m['api_key_masked'] or '—'}")
    print(f"  timeout  : {m['timeout']}s")


def cmd_run(task: str, max_steps: int, verbose: bool) -> None:
    cfg = ProviderConfig.load(DEFAULT_CONFIG_PATH)
    wd = Path.cwd().resolve()
    runtime = ToolRuntime(wd)
    logger = JsonlLogger(wd / ".orb" / "run.jsonl")
    stream_state = {"text": False}

    def _on_stream(kind: str, chunk: str) -> None:
        if kind == "text" and chunk:
            stream_state["text"] = True
            print(chunk, end="", flush=True)

    client = LLMClient(cfg, on_stream=_on_stream)
    session = AgentSession(workdir=wd, config=cfg, client=client, runtime=runtime, logger=logger)
    res = session.run(task, max_steps=max_steps, keep_bg_alive=True)
    if stream_state["text"]:
        print()
    print_events(res, verbose=verbose, elapsed_s=res["metrics"]["elapsed_s"], already_streamed=stream_state["text"])
    if res["metrics"]["alive_processes"]:
        print("Активні фонові процеси:", res["metrics"]["alive_processes"])


def main() -> None:
    parser = argparse.ArgumentParser(prog="orb", description="ORB v2 — minimalist 4-tool agent harness")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run a task headlessly")
    run_p.add_argument("task", nargs="+", help="Task prompt")
    run_p.add_argument("--max-steps", type=int, default=24, help="Max steps (0 = unlimited, default: 24)")
    run_p.add_argument("--verbose", action="store_true")

    sub.add_parser("status", help="Show provider status")
    sub.add_parser("config", help="Configure OpenAI-compatible provider")

    args = parser.parse_args()
    if args.command == "run":
        cmd_run(" ".join(args.task), max_steps=args.max_steps, verbose=args.verbose)
    elif args.command == "status":
        cmd_status()
    elif args.command == "config":
        cfg = ProviderConfig.load(DEFAULT_CONFIG_PATH)
        configure_provider(cfg)
    else:
        run_tui()


if __name__ == "__main__":
    main()
