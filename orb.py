"""CLI entry point for ORB v2 (`orb`, `orb run`, `orb status`, `orb config`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
from typing import Any

from agent import AgentSession, JsonlLogger
from config import DEFAULT_CONFIG_PATH, ProviderConfig
from env_store import format_env_update_line, load_or_probe_environment
from llm import LLMClient
from tools import ToolRuntime
from tui import configure_provider, format_self_update_line, print_events, run_tui


def _git(args: list[str], cwd: Path, timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"


def self_update(
    repo_dir: str | Path | None = None,
    remote: str = "origin",
    branch: str = "main",
) -> dict[str, Any]:
    """Check origin/<branch> SHA vs HEAD and fast-forward pull (stash/pop on dirty edits, clean rollback on conflict)."""
    root = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parent
    if not (root / ".git").exists():
        return {
            "attempted": False,
            "success": False,
            "skipped": True,
            "up_to_date": False,
            "old_sha": "",
            "new_sha": "",
            "version_sha": "",
            "status": "skipped",
            "message": "оновлення пропущено, локальні зміни",
        }

    rc_head, old_full, _ = _git(["rev-parse", "HEAD"], root)
    old_short = old_full[:7] if rc_head == 0 and old_full else ""

    rc_fetch, _, err_fetch = _git(["fetch", remote], root)
    if rc_fetch != 0:
        return {
            "attempted": True,
            "success": False,
            "skipped": True,
            "up_to_date": False,
            "old_sha": old_short,
            "new_sha": old_short,
            "version_sha": old_short,
            "status": "skipped",
            "message": f"оновлення пропущено, не вдалося з'єднатися з {remote}: {err_fetch[:80]}",
        }

    rc_rem, rem_full, _ = _git(["rev-parse", f"{remote}/{branch}"], root)
    if rc_rem == 0 and old_full and rem_full == old_full:
        return {
            "attempted": True,
            "success": True,
            "skipped": False,
            "up_to_date": True,
            "old_sha": old_short,
            "new_sha": old_short,
            "version_sha": old_short,
            "status": "up_to_date",
            "message": f"версія актуальна ({old_short})",
        }

    rc_st, st_out, _ = _git(["status", "--porcelain"], root)
    stashed = False
    if rc_st == 0 and st_out.strip():
        rc_stash, _, _ = _git(["stash", "push", "-m", "orb-self-update"], root)
        stashed = rc_stash == 0

    rc_pull, _, err_pull = _git(["pull", "--ff-only", remote, branch], root)
    if rc_pull != 0:
        if stashed:
            _git(["stash", "pop"], root)
        return {
            "attempted": True,
            "success": False,
            "skipped": True,
            "up_to_date": False,
            "old_sha": old_short,
            "new_sha": old_short,
            "version_sha": old_short,
            "status": "skipped",
            "message": "оновлення пропущено, локальні зміни",
            "detail": err_pull[:120],
        }

    if stashed:
        rc_pop, _, err_pop = _git(["stash", "pop"], root)
        if rc_pop != 0:
            _git(["reset", "--hard", old_full], root)
            _git(["stash", "pop"], root)
            return {
                "attempted": True,
                "success": False,
                "skipped": True,
                "up_to_date": False,
                "old_sha": old_short,
                "new_sha": old_short,
                "version_sha": old_short,
                "status": "skipped",
                "message": "оновлення пропущено, локальні зміни",
                "detail": err_pop[:120],
            }

    _, new_full, _ = _git(["rev-parse", "HEAD"], root)
    new_short = new_full[:7] if new_full else old_short
    return {
        "attempted": True,
        "success": True,
        "skipped": False,
        "up_to_date": False,
        "old_sha": old_short,
        "new_sha": new_short,
        "version_sha": new_short,
        "status": "updated",
        "message": f"оновлено до {new_short} (ORB оновлено з {old_short} на {new_short})",
    }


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
    upd = self_update(Path(__file__).resolve().parent)
    print(format_self_update_line(upd))
    cfg = ProviderConfig.load(DEFAULT_CONFIG_PATH)
    wd = Path.cwd().resolve()
    env_res = load_or_probe_environment(wd)
    env_line = format_env_update_line(env_res)
    if env_line:
        print(env_line)
    runtime = ToolRuntime(wd)
    logger = JsonlLogger(wd / ".orb" / "run.jsonl")
    stream_state = {"text": False}

    def _on_stream(kind: str, chunk: str) -> None:
        if kind == "text" and chunk:
            stream_state["text"] = True
            print(chunk, end="", flush=True)

    client = LLMClient(cfg, on_stream=_on_stream)
    session = AgentSession(workdir=wd, config=cfg, client=client, runtime=runtime, logger=logger)
    res = session.run(task, max_steps=max_steps, keep_bg_alive=True, env_result=env_res)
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
