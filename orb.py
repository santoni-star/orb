"""ORB CLI entry point: `orb run <task>`, `orb agents`, `orb status`, `orb web`, `orb` (TUI)."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from adapter import AutoDemoAdapter, OpenAICompatibleAdapter, ProviderConfig
from harness import Context, Harness, JsonlLogger, Orchestrator
from system_map import generate_system_map
from task_spec import parse_task_spec
from tui import format_self_update_line, print_events, run_tui
from web_ui import CONFIG_PATH, PLUGINS_DIR, serve


def _git(args: list[str], cwd: Path, timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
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
    """Check origin/<branch> SHA vs HEAD and fast-forward pull (stash/pop on cleanable local edits)."""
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
            # Roll back cleanly to original commit and restore stashed local edits intact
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
    cfg = ProviderConfig.load(CONFIG_PATH)
    masked = cfg.masked_dict()
    print("ORB status")
    print(f"  provider : {masked['base_url']}")
    print(f"  model    : {masked['model']}")
    print(f"  api_key  : {masked['api_key_masked'] or '—'}")
    print(f"  timeout  : {masked['timeout']}s")
    print(f"  plugins  : {PLUGINS_DIR}")


def cmd_agents() -> None:
    harness = Harness(Context(workdir=Path.cwd()))
    order = harness.load_plugins(PLUGINS_DIR)
    print("ORB plugins / services (topological order):")
    for plugin in harness.loaded_plugins:
        reqs = ", ".join(plugin.requires) or "—"
        provs = ", ".join(plugin.provides)
        print(f"  - {plugin.name:<8} provides=[{provs}] requires=[{reqs}]")
    harness.teardown()
    print(f"Total: {len(order)} plugins")


def cmd_run(task: str, max_steps: int, allow: list[str], verbose: bool) -> None:
    upd = self_update(Path(__file__).resolve().parent)
    print(format_self_update_line(upd))
    spec = parse_task_spec(task)
    cfg = ProviderConfig.load(CONFIG_PATH)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        ctx = Context(workdir=workdir, allowlist=allow, logger=JsonlLogger(workdir / "run.jsonl"), self_update=upd)
        harness = Harness(ctx=ctx)
        use_live = bool(cfg.api_key)
        adapter = (
            OpenAICompatibleAdapter(cfg, on_stream=lambda _k, chunk: print(chunk, end="", flush=True))
            if use_live
            else AutoDemoAdapter()
        )
        orch = Orchestrator(harness, adapter, max_steps=max_steps)
        res = orch.run(spec, plugins_dir=PLUGINS_DIR, use_plan=use_live)
        if use_live:
            print()
        print_events(res, verbose=verbose, already_streamed=use_live)


def main() -> None:
    parser = argparse.ArgumentParser(prog="orb", description="ORB — minimal reversible agent harness")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run a task through ORB")
    run_p.add_argument("task", nargs="+", help="Task prompt")
    run_p.add_argument("--max-steps", type=int, default=24, help="Max steps per run (0 = unlimited, default: 24)")
    run_p.add_argument("--allow", default="*", help="Comma-separated allowed hosts (default: *)")
    run_p.add_argument("--verbose", action="store_true")

    sub.add_parser("agents", help="List loaded plugins and dependency order")
    sub.add_parser("status", help="Show ORB provider and harness status")
    sub.add_parser("map", help="Regenerate system_map.md from AST and latest JSONL")

    web_p = sub.add_parser("web", help="Start ORB local web UI")
    web_p.add_argument("--host", default="127.0.0.1")
    web_p.add_argument("--port", type=int, default=8787)
    web_p.add_argument("--open", action="store_true")

    args = parser.parse_args()
    if args.command == "run":
        allow = [s.strip() for s in args.allow.split(",") if s.strip()]
        cmd_run(" ".join(args.task), max_steps=args.max_steps, allow=allow, verbose=args.verbose)
    elif args.command == "agents":
        cmd_agents()
    elif args.command == "status":
        cmd_status()
    elif args.command == "map":
        out = generate_system_map(Path(__file__).resolve().parent)
        print(f"Generated {out}")
    elif args.command == "web":
        serve(host=args.host, port=args.port, open_browser=args.open)
    else:
        run_tui()


if __name__ == "__main__":
    main()
