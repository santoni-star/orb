# Changelog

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
