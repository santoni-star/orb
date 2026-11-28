# План проєкту: ORB v2

## Етап 0. Ініціалізація чистого проєкту
- [x] Створити папку `C:\Users\V\Desktop\orb` із документацією (`REQUIREMENTS.md`, `TZ.md`, `PLAN.md`) та перенесеним `orb_config.json`.
- [x] Видалити старий ORB із диску `D:\orb`, прибрати старі shim-скрипти та зареєструвати новий `orb`.
- [x] Ініціалізувати новий Git-репозиторій у `C:\Users\V\Desktop\orb` і заархівувати ORB v1.

## Етап 1. Конфігурація та 4 інструменти (`config.py`, `tools.py`)
- [x] Реалізувати `ProviderConfig` (`orb_config.json` + змінні оточення).
- [x] Реалізувати `ToolRuntime` із 4 методами: `read`, `write`, `edit`, `exec` (синхронний та `background=True` із реєстром живих PID).
- [x] Додати `WorkingSet` (унікальні слоти активних файлів) і тихі синтаксичні перевірки (`.py`, `.json`, `.html`).
- [x] **Тести етапу 1:** unit-тести на `read`/`write`/`edit`/`exec`, CodeAct python-скрипт, захист `edit` при 0 або >1 збігів, запуск і контроль фонового процесу.

## Етап 2. Потоковий клієнт LLM (`llm.py`)
- [x] Реалізувати `LLMClient` (OpenAI-сумісний `/chat/completions`, `stdlib` `urllib`).
- [x] Реалізувати SSE-стрімінг (`thinking` + `text` + інкрементальна збірка всіх `tool_calls`, fallback на не-SSE JSON).
- [x] Додати облік `prompt`, `completion`, `cached` токенів і ретраї при тимчасових мережевих збоях.
- [x] **Тести етапу 2:** парсер SSE (чанки тексту, `<think>`, кілька паралельних `tool_calls`, `usage`), fallback на звичайний JSON.

## Етап 3. Контекст, Handoff і цикл агента (`context.py`, `agent.py`)
- [x] Реалізувати 3-зонний `ContextManager`: стабільний префікс, `WorkingSet` snapshot, коротке робоче вікно поточної спроби.
- [x] Реалізувати **Collapse-on-Green** (згортання виправлених помилок) і **Phase Handoff** (`steps_in_phase >= 8` або `tokens >= 14k`).
- [x] Реалізувати `AgentLoop`: виконання всіх `tool_calls` за крок, детектор повторів (анти-зациклення), тихий **Exit Fact-Check** (синтаксис + сервер/порт при потребі), дефолт `max_steps=24` (`0` = без ліміту) + `cancelled` event.
- [x] **Тести етапу 3:** компактність префіксу (`<= 700` токенів), multi-tool за крок, `Phase Handoff`, серверний `Fact-Check` для `9009` порту.

## Етап 4. Термінальний TUI і CLI (`tui.py`, `orb.py`)
- [x] Реалізувати `tui.py` із `_TERM_LOCK`, коректним курсором стрімінгу, неблокуючим вводом (`_LiveInputState`), чергою, `/stop`, `/stat`, `/steps`, `/ps`, `/reset`.
- [x] Реалізувати `orb.py` (`orb`, `orb run`, `orb status`, `orb config`) і оновити системну команду `orb` у PATH.
- [x] **Тести етапу 4:** тести неблокуючого редактора вводу, `/stop`/`/steps`, JSONL-статистики (`/stat`).

## Етап 5. Ізольований worker / subagent
- [x] Додати `AgentSession.spawn_worker()` (ізольована сесія на тих же 4 інструментах без `plan_tree` та блокерів).

## Етап 6. Верифікація та реліз `v2.0.0`
- [x] Прогнати повний набір тестів `python -m unittest discover -s tests -v`.
- [ ] Перевірити живий інтерактивний прогін у TUI (просте питання + `"створи калькулятор в html та підніми його на 9009 порті"`).
