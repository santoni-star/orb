# Changelog

## v2.1.1 — 2026-11-28

### Виправлення за результатами живого прогону
- **Багаторядковий `exec()` на Windows** ([tools.py](tools.py)): `python -c "\n..."` та `python - << 'EOF'` виконуються напряму через `[sys.executable, ...]` без обрізання рядків у `cmd.exe`, інші багаторядкові скрипти — через тимчасовий `.cmd`.
- **Детекція обірваного HTML та попередження про повтори** ([tools.py](tools.py), [llm.py](llm.py), [agent.py](agent.py)): перевірка незакритих `<style>`/`<script>`/`<body>`/`<html>`, відстеження `finish_reason=length` та зламаного JSON аргументів; на 2-му повторі однакового виклику додається підказка `[Anti-Loop]` у tool-відповідь замість миттєвого зриву на 3-му.
- **Пам'ять між ходами TUI** ([tui.py](tui.py), [context.py](context.py)): збереження стислого контексту останніх ходів (`prior_context`) для команд типу `"продовжуй"` + команда `/new` для чистого старту.
- **Стабільність `Ctrl+C` та Windows-підказка** ([tui.py](tui.py), [env_store.py](env_store.py)): `time.sleep(0.01)` занесено під захист `KeyboardInterrupt`; у `ОТОЧЕННЯ` для Windows додано коротке нагадування не використовувати `head`/`tail`/`/dev/null`.

## v2.1.0 — 2026-11-28

### Нове
- **Постійний кеш оточення `.orb/environment.json`** ([env_store.py](env_store.py), [context.py](context.py), [agent.py](agent.py)):
  - Мінімальний probe (`uname`, `echo OS`, `pwd`, `which nohup`, `which python`, `which python3`, тест `python`/`python3 -c "print(1)"`) із збереженням timestamp `detected_at` і TTL 7 днів.
  - Повторні запуски читають `.orb/environment.json` без зайвих викликів probe.
  - Короткий 5–6 рядковий блок `ОТОЧЕННЯ` вбудовується в системний промпт до першого кроку.
  - У TUI/CLI виводиться статус `оточення оновлено: <platform>, python <version>` лише при зміні.
  - Метрики `env_from_file`, `env_probed`, `env_age_days` у `session_summary` та `/stat`.

## v2.0.1 — 2026-11-28

### Виправлення та доопрацювання
- **Автооновлення на старті (`self_update`)** ([orb.py](orb.py), [tui.py](tui.py)): перевірка `HEAD` vs `origin/main` перед запуском (`"версія актуальна"`, `"ORB оновлено з ... на ..."`, безпечний `stash/pop` і пропуск при конфліктах без падіння).
- **Ввід і стрілки на Windows/POSIX** ([tui.py](tui.py)): нативний неблокуючий Win32 `ReadConsoleInputW` (без CRT `kbhit/getwch` зависань), підтримка VT-послідовностей (`\x1bO...`, `1~`, `4~`, `3~`), `Ctrl+Left/Right`, `Ctrl+Backspace`/`Ctrl+W`.
- **Довгі рядки й підказки** ([tui.py](tui.py)): горизонтальне прокручування поля вводу за курсором (`view_start`), автоочищення статус-рядка після виходу з `/`-підказок, реакція на зміну розміру вікна термінала.
- **Стрімінг та вивід >1 екрана** ([tui.py](tui.py), [llm.py](llm.py)): пакетне фарбування сегментів замість посимвольного ANSI-спаму, захист від подвійного переносу на правій межі екрана, легке повернення курсора без перемальовування доку на кожному токені, очищення `\r`/ANSI/табів у `_render_block`, буферизація `<think>` на межі SSE-чанків.
- **Контекст і інструменти** ([context.py](context.py), [tools.py](tools.py), [agent.py](agent.py)): збереження строгого чергування ролей `assistant -> user` після `Collapse-on-Green`, підтримка CRLF в `edit()`, захист від бінарних файлів у `read()`, точніша детекція наміру запуску сервера.

## v2.0.0 — 2026-11-28

Повний перезапуск ORB з нуля як мінімалістичного 4-інструментного AI-харнесу.

### Що нового
- **Рівно 4 інструменти** ([tools.py](tools.py)): `read`, `write`, `edit`, `exec` без примусових дерев планування і блокерів на основному шляху.
- **CodeAct + пакетні `tool_calls`**: виконання всіх викликів інструментів за крок і підтримка пакетних Python/shell скриптів через `exec`.
- **Тризонний контекст** ([context.py](context.py)): незмінний префікс фази (збереження серверного Prefix Prompt Cache), `WorkingSet` без дублів читань, **Collapse-on-Green** і **Clean-Slate Phase Handoff** при `>= 8` кроків або `>= 14k` токенів.
- **Тихий Exit Fact-Check** ([agent.py](agent.py)): перевірка синтаксису (`.py`, `.json`, `.html`) і живих фонових процесів/портів перед фінальною відповіддю без мікроменеджменту в процесі роботи; ізольований `spawn_worker`.
- **Потоковий клієнт LLM** ([llm.py](llm.py)): SSE-стрімінг `thinking`/`text`, інкрементальна збірка паралельних `tool_calls`, облік `cached_tokens`, ретраї й fallback на JSON.
- **Термінальний TUI і CLI** ([tui.py](tui.py), [orb.py](orb.py)): неблокуючий ввід із чергою під час виконання, трекінг колонки стрімінгу, команди `/stop`, `/steps <n|0>`, `/ps`, `/stat`, `/reset`.
- **Документація і тести**: [REQUIREMENTS.md](REQUIREMENTS.md), [TZ.md](TZ.md), [PLAN.md](PLAN.md), [README.md](README.md), набір тестів у `tests/test_orb.py`.
