"""Demo runner executing all Obert harness scenarios and printing JSONL event summaries."""

from __future__ import annotations

from pathlib import Path
import tempfile

from adapter import CalculatorAdapter, WeatherAdapter
from harness import Context, Harness, JsonlLogger, Orchestrator

PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"


def run_all_scenarios() -> None:
    scenarios = [
        (
            "calc-gap",
            "Зроби калькулятор у стилі macOS на одній HTML-сторінці.",
            [],
            6,
            CalculatorAdapter("index.html"),
            "index.html",
            None,
        ),
        (
            "weather-ok",
            "Яка зараз погода в Берліні?",
            ["wttr.in"],
            6,
            WeatherAdapter(),
            None,
            lambda _cmd: "Berlin: +7°C",
        ),
        (
            "weather-stall",
            "Яка зараз погода в Берліні?",
            [],
            6,
            WeatherAdapter(),
            None,
            None,
        ),
        (
            "budget",
            "Зроби калькулятор у стилі macOS на одній HTML-сторінці.",
            [],
            1,
            CalculatorAdapter("index.html"),
            "index.html",
            None,
        ),
    ]

    for name, task, allow, max_steps, adapter, validate_path, runner in scenarios:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / f"{name}.jsonl"
            ctx = Context(
                workdir=Path(tmp),
                allowlist=allow,
                logger=JsonlLogger(log_path),
                command_runner=runner,
            )
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, adapter, max_steps=max_steps)
            v_profile = "calculator" if validate_path == "index.html" else "general"
            res = orch.run(
                task,
                plugins_dir=PLUGINS_DIR,
                validate_path=validate_path,
                validate_profile=v_profile,
            )
            print(
                f"[{name}] status={res['status']} steps={res['steps']}/{res['max_steps']} "
                f"events={len(res['events'])} metrics={res['metrics']}"
            )


if __name__ == "__main__":
    run_all_scenarios()
