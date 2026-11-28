# ORB System Map

Автоматична карта архітектури (`orb.py run` -> файл на диску), згенерована з AST та останнього JSONL-прогону.

## Сім етапів виконання

| Етап | Модуль | Ключова функція | Що робить |
| --- | --- | --- | --- |
| 1. Ввід | `task_spec.py` | `parse_task_spec` (OK) | Парсить YAML/JSON або обгортає рядок у валідований TaskSpec |
| 2. Збірка root | `harness.py` | `build_plan_from_task_spec` (OK) | Будує root PlanNode, артефакти target_file та acceptance-правила |
| 3. Дерево | `plan_tree.py` | `PlanNode.build_context_view` (OK) | Проєктує активну гілку, контролює tree_depth >= 2 і сигнатури функцій |
| 4. Кроки | `harness.py` | `Orchestrator.run` (OK) | Веде цикл модель–інструмент, блокування запису, субагентів і AdmittedToolCall |
| 5. Валідація | `validators.py` | `RuleValidator.validate` (OK) | Перевіряє DOM/текст, click_equals, process_running та вивід run_command |
| 6. Плагіни | `harness.py` | `Harness.load_plugins` (OK) | Сортує та піднімає плагіни read, write, edit, bash, check, run_command, subagent, net, mcp |
| 7. Вивід | `tui.py` | `format_stat_lines` (OK) | Пише артефакти, scripts.jsonl, session_summary у JSONL і 10-рядковий /stat |

## Останній JSONL-прогін

- `runs\webapp_3files\webapp.jsonl`: status=`done`, steps=0, events=28

## Поточні діри та ризики

- Модуль `run_demo.py` має мінімальне або відсутнє пряме покриття у `tests/`.

## Залежності між модулями (хто кого імпортує)

- `adapter` -> — (stdlib only)
- `adaptive_steps` -> `plan_tree`
- `env_probe` -> — (stdlib only)
- `errors` -> — (stdlib only)
- `harness` -> `adaptive_steps`, `env_probe`, `errors`, `locks`, `plan_tree`, `task_spec`
- `locks` -> `errors`
- `orb` -> `adapter`, `harness`, `system_map`, `task_spec`, `tui`, `web_ui`
- `plan_tree` -> — (stdlib only)
- `plugins.__init__` -> — (stdlib only)
- `plugins.bash` -> — (stdlib only)
- `plugins.check` -> `validators`
- `plugins.edit` -> `errors`
- `plugins.mcp` -> — (stdlib only)
- `plugins.net` -> — (stdlib only)
- `plugins.read` -> — (stdlib only)
- `plugins.run_command` -> `task_spec`, `validators`
- `plugins.subagent` -> `errors`
- `plugins.write` -> `errors`
- `run_demo` -> `adapter`, `harness`
- `system_map` -> — (stdlib only)
- `task_spec` -> — (stdlib only)
- `tui` -> `adapter`, `harness`, `orb`, `plugins.mcp`, `web_ui`
- `validators` -> — (stdlib only)
- `web_ui` -> `adapter`, `harness`
