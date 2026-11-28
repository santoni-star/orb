"""ORB CLI entry point: `orb run <task>`, `orb agents`, `orb status`, `orb web`, `orb` (TUI)."""

from __future__ import annotations

import argparse
from pathlib import Path
import tempfile

from adapter import AutoDemoAdapter, OpenAICompatibleAdapter, ProviderConfig
from harness import Context, Harness, JsonlLogger, Orchestrator
from system_map import generate_system_map
from task_spec import parse_task_spec
from tui import print_events, run_tui
from web_ui import CONFIG_PATH, PLUGINS_DIR, serve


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
    spec = parse_task_spec(task)
    cfg = ProviderConfig.load(CONFIG_PATH)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        ctx = Context(workdir=workdir, allowlist=allow, logger=JsonlLogger(workdir / "run.jsonl"))
        harness = Harness(ctx=ctx)
        adapter = OpenAICompatibleAdapter(cfg) if cfg.api_key else AutoDemoAdapter()
        orch = Orchestrator(harness, adapter, max_steps=max_steps)
        res = orch.run(spec, plugins_dir=PLUGINS_DIR)
        print_events(res, verbose=verbose)


def main() -> None:
    parser = argparse.ArgumentParser(prog="orb", description="ORB — minimal reversible agent harness")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run a task through ORB")
    run_p.add_argument("task", nargs="+", help="Task prompt")
    run_p.add_argument("--max-steps", type=int, default=6)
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
