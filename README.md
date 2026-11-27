# ORB

Мінімалістичний оборотний агентний харнес на чистому Python 3.12 (лише стандартна бібліотека).

## Модулі

- `harness.py` — ядро: завантажувач плагінів, топологічний сортувальник Кана (`top_sort`), 5 шарів захисту (`safe_execute`, `StallDetector`, `DuplicateDetector`, `TokenCounter`, `CircuitBreaker`), JSONL-логер та `Orchestrator`.
- `plan_tree.py` — `PlanNode`, `ValidationRule` і `PlanMigrator`.
- `locks.py` — менеджер файлових локів `FileLockManager`.
- `plugins/` — `net`, `read`, `write`, `edit`, `bash`, `check`, `mcp`, `subagent`.
- `validators.py` — `StructuralValidator`, `BehavioralValidator` (DOM без браузера) та `RuleValidator`.
- `adapter.py` — детерміновані адаптери та `OpenAICompatibleAdapter` зі стисненням контексту.
- `tui.py`, `web_ui.py`, `orb.py` — термінальний TUI, локальний веб-UI (`127.0.0.1:8787`) та CLI.

## Дерево планів

Складні задачі розбиваються на дерево вузлів `PlanNode` зі статусами `pending`, `in_progress`, `done`, `failed` та списком динамічних правил `validation_rules`. У контекст моделі передається лише шлях від кореня до поточного вузла та статуси сусідніх гілок, а завершені гілки згортаються в один рядок. Кожен перехід статусу пишеться в JSONL як `plan_event`, тому `PlanMigrator` відновлює дерево після збою з останнього активного вузла.

```json
{
  "id": "root",
  "title": "Створити HTML-калькулятор",
  "description": "Односторінковий калькулятор",
  "status": "in_progress",
  "validation_rules": [],
  "children": [
    {
      "id": "c1",
      "title": "Зібрати calc.html",
      "description": "Кнопки 0-9, дисплей #d, операції",
      "status": "pending",
      "validation_rules": [
        { "type": "exists", "target": "#d", "expected": "true" },
        { "type": "click_equals", "target": "7,+,5,=", "expected": "12" }
      ],
      "children": []
    }
  ]
}
```

## Субагенти

Плагін `plugins/subagent.py` реєструє `ctx.run_subagent` для виконання окремого вузла в ізольованому контексті без історії батька. Субагент отримує лише системний промпт, текст вузла, до 5 рядків резюме сусідніх гілок і стислі описи інструментів. Діє фіксований ліміт у `5000` токенів (при перевищенні повертається `status="partial"`), ліміт у `2` одночасних субагенти та поріг увімкнення `5` кроків із записом `subagent_calibration` у JSONL. Результат без `status`, `result` та `files_touched` відхиляється як порушення контракту.

## `/stat`

Команда `/stat` у TUI збирає метрики поточного прогону та агрегує JSONL-журнал сесії у 5 рядків. Вона окремо показує витрати основної задачі, токени субагентів, найчастіші падіння плагінів і підсумок правил валідації.

```text
1. Задача    : steps=2, prompt=0, completion=0, час=0.0s
2. Субагенти : викликів=0, токени=0, в ліміті(<=5k)=0/0
3. Плагіни   : часті падіння=— (0), stall-и=0
4. JSONL     : сесій=1, подій=34, кроків=2, всього токенів=0
5. Правила   : згенеровано=4, пройшло=4, відхилено(weak_rules)=0
```

## `session_summary` і файлові локи

Після завершення кожного прогону `Orchestrator.run()` записує в JSONL фінальний рядок `session_summary` із полями `version`, `plan_event="session_summary"`, кроками, токенами батька й субагентів, лічильниками `stall`, `breaker`, правил та часом виконання. Функція `aggregate_session_summaries()` зводить кілька таких сесій в один підсумок. Для безпечної паралельної роботи `ctx.locks` (`FileLockManager`) бере блокування перед `write` і `edit`, не пускає другого субагента в той самий файл і гарантовано знімає всі локи в `Harness.teardown()` навіть при винятках.

## Допуск викликів (AdmittingError)

Після провалу валідації активні `failed_rules` стають «допущеними» (`AdmittedToolCall`). Поки вони активні, дозволені лише `read` (підготовчий крок) і виклики, що посилаються на id/селектор із правила; решта (зокрема повторний `write`) відхиляється з `AdmittingError: активні правила: ..., зроби edit з посиланням на id`. `edit` зі згадкою id знімає правило, а коли всі правила зняті — валідатор запускається знову. Метрика `blind_writes` не є окремим лічильником: вона рахується з журналу як кількість `AdmittingError` для `write`. Тимчасові збої адаптера (таймаут, 5xx) повторюються до `adapter_retries` разів, а живий OpenAI-сумісний адаптер уміє будувати дерево плану (`plan_tree`, `add_children`, `rewrite_node`).
## Обмеження

- Поведінковий валідатор (`BehavioralValidator` / `click_equals`) за замовчуванням орієнтований лише на HTML-калькулятор (`#d`, `#keys`, `data-digit`, `data-k`).
- CI-пайплайн (GitHub Actions) у репозиторії відсутній — тести запускаються локально.
- Довгі живі задачі на багато кроків із реальним LLM ще не проганялись (багатокрокові сценарії з деревами й збоями перевірялися на детермінованих адаптерах у тестах).

## Налаштування та запуск (Python 3.12)

1. Скопіювати шаблон конфігурації провайдера (за потреби живого LLM):
   ```bash
   cp obert_config.example.json obert_config.json
   ```
2. Запустити тести, статус, плагіни та демо-прогін:
   ```bash
   python -m unittest discover -s tests -v
   python orb.py status
   python orb.py agents
   python run_demo.py
   ```
3. Запустити інтерактивний TUI або локальний веб-UI:
   ```bash
   python orb.py
   python orb.py web --open
   ```
