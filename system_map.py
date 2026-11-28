"""Automatic AST + JSONL generator for `system_map.md`."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any


PIPELINE_STAGES: list[tuple[int, str, str, str, str]] = [
    (1, "Ввід", "task_spec.py", "parse_task_spec", "Парсить YAML/JSON або обгортає рядок у валідований TaskSpec"),
    (2, "Збірка root", "harness.py", "build_plan_from_task_spec", "Будує root PlanNode, артефакти target_file та acceptance-правила"),
    (3, "Дерево", "plan_tree.py", "PlanNode.build_context_view", "Проєктує активну гілку, контролює tree_depth >= 2 і сигнатури функцій"),
    (4, "Кроки", "harness.py", "Orchestrator.run", "Веде цикл модель–інструмент, блокування запису, субагентів і AdmittedToolCall"),
    (5, "Валідація", "validators.py", "RuleValidator.validate", "Перевіряє DOM/текст, click_equals, process_running та вивід run_command"),
    (6, "Плагіни", "harness.py", "Harness.load_plugins", "Сортує та піднімає плагіни read, write, edit, bash, check, run_command, subagent, net, mcp"),
    (7, "Вивід", "tui.py", "format_stat_lines", "Пише артефакти, scripts.jsonl, session_summary у JSONL і 10-рядковий /stat"),
]


def _scan_repo_ast(repo_root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Scan top-level and plugins/*.py files with AST for internal imports and defined symbols."""
    py_files: list[Path] = sorted(
        [p for p in repo_root.glob("*.py") if p.name != "__init__.py"]
        + list((repo_root / "plugins").glob("*.py"))
    )
    module_names = {
        (f"plugins.{p.stem}" if p.parent.name == "plugins" else p.stem)
        for p in py_files
    }
    base_names = {m.split(".")[-1]: m for m in module_names}
    imports_map: dict[str, set[str]] = {}
    symbols_map: dict[str, set[str]] = {}

    for path in py_files:
        mod = f"plugins.{path.stem}" if path.parent.name == "plugins" else path.stem
        deps: set[str] = set()
        syms: set[str] = set()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception:
            imports_map[mod] = deps
            symbols_map[mod] = syms
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                syms.add(node.name)
            elif isinstance(node, ast.ClassDef):
                syms.add(node.name)
                for sub in node.body:
                    if isinstance(sub, ast.FunctionDef):
                        syms.add(f"{node.name}.{sub.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    target = alias.name
                    if target in module_names or target in base_names:
                        deps.add(base_names.get(target, target))
            elif isinstance(node, ast.ImportFrom) and node.module:
                target = node.module
                if target in module_names or target in base_names:
                    deps.add(base_names.get(target, target))
        imports_map[mod] = deps
        symbols_map[mod] = syms

    return imports_map, symbols_map


def _find_latest_jsonl(repo_root: Path) -> Path | None:
    runs_dir = repo_root / "runs"
    candidates = list(runs_dir.rglob("*.jsonl")) if runs_dir.exists() else []
    candidates += [p for p in repo_root.glob("*.jsonl")]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _summarize_last_run(jsonl_path: Path | None) -> tuple[str, list[str]]:
    gaps: list[str] = []
    if jsonl_path is None or not jsonl_path.exists():
        gaps.append("Немає збережених JSONL-прогонів у `runs/` — статистика останнього запуску відсутня.")
        return "Прогонів у `runs/` не знайдено.", gaps

    events: list[dict[str, Any]] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                gaps.append(f"Пошкоджений рядок у `{jsonl_path.name}`.")
    summaries = [e.get("data", {}) for e in events if e.get("kind") == "session_summary"]
    last = summaries[-1] if summaries else {}
    status = str(last.get("status") or "unknown")
    steps = last.get("steps", "?")
    failed_checks = [e for e in events if e.get("kind") == "validation_rule_event" and (e.get("data") or {}).get("passed") is False]
    tool_errors = [e for e in events if e.get("kind") == "tool_error"]
    if status != "done":
        gaps.append(f"Останній прогін `{jsonl_path.name}` завершився зі статусом `{status}`.")
    if failed_checks:
        gaps.append(f"В останньому прогоні `{jsonl_path.name}` зафіксовано {len(failed_checks)} провалених перевірок.")
    if tool_errors:
        gaps.append(f"В останньому прогоні `{jsonl_path.name}` зафіксовано {len(tool_errors)} помилок інструментів.")
    summary_line = (
        f"`{jsonl_path.relative_to(jsonl_path.parents[2]) if len(jsonl_path.parents) > 2 else jsonl_path.name}`: "
        f"status=`{status}`, steps={steps}, events={len(events)}"
    )
    return summary_line, gaps


def generate_system_map(repo_root: str | Path = ".", jsonl_path: str | Path | None = None) -> Path:
    root = Path(repo_root).resolve()
    imports_map, symbols_map = _scan_repo_ast(root)
    latest_jsonl = Path(jsonl_path) if jsonl_path is not None else _find_latest_jsonl(root)
    last_run_line, runtime_gaps = _summarize_last_run(latest_jsonl)

    test_files = list((root / "tests").glob("test_*.py")) if (root / "tests").exists() else []
    test_blob = "\n".join(p.read_text(encoding="utf-8") for p in test_files)

    static_gaps: list[str] = []
    for mod in sorted(imports_map):
        short = mod.split(".")[-1]
        if short in ("web_ui", "run_demo") and short not in test_blob:
            static_gaps.append(f"Модуль `{mod}.py` має мінімальне або відсутнє пряме покриття у `tests/`.")

    # Verify AST symbols for each of the 7 stages
    stage_rows: list[str] = []
    for idx, name, mod_file, fn_name, desc in PIPELINE_STAGES:
        mod_key = mod_file[:-3]
        exists_in_ast = fn_name in symbols_map.get(mod_key, set())
        marker = "OK" if exists_in_ast else "MISSING"
        if not exists_in_ast:
            static_gaps.append(f"Символ `{fn_name}` не знайдено в AST `{mod_file}`.")
        stage_rows.append(f"| {idx}. {name} | `{mod_file}` | `{fn_name}` ({marker}) | {desc} |")

    all_gaps = runtime_gaps + static_gaps
    if not all_gaps:
        all_gaps.append("Критичних дір за AST та останнім JSONL не виявлено.")

    dep_lines: list[str] = []
    for mod in sorted(imports_map):
        deps = sorted(imports_map[mod])
        dep_str = ", ".join(f"`{d}`" for d in deps) if deps else "— (stdlib only)"
        dep_lines.append(f"- `{mod}` -> {dep_str}")

    md_lines = [
        "# ORB System Map",
        "",
        "Автоматична карта архітектури (`orb.py run` -> файл на диску), згенерована з AST та останнього JSONL-прогону.",
        "",
        "## Сім етапів виконання",
        "",
        "| Етап | Модуль | Ключова функція | Що робить |",
        "| --- | --- | --- | --- |",
        *stage_rows,
        "",
        "## Останній JSONL-прогін",
        "",
        f"- {last_run_line}",
        "",
        "## Поточні діри та ризики",
        "",
        *[f"- {g}" for g in all_gaps],
        "",
        "## Залежності між модулями (хто кого імпортує)",
        "",
        *dep_lines,
        "",
    ]

    out_path = root / "system_map.md"
    out_path.write_text("\n".join(md_lines), encoding="utf-8")
    return out_path


if __name__ == "__main__":
    written = generate_system_map(Path(__file__).resolve().parent)
    print(f"Generated {written}")
