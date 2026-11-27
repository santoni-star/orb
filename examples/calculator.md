# Приклад: HTML-калькулятор (`click_equals` у дії)

Реальний прогін `Orchestrator.run(..., use_plan=True)` на Python 3.12.10 (`status=done`, `steps=2`).

## Задача

> Зроби калькулятор на одній HTML-сторінці

## План-дерево після першого кроку

```json
{
  "id": "c1",
  "title": "Зібрати HTML-калькулятор",
  "description": "Записати calc.html з цифрами 0-9 і операціями",
  "validation_rules": [
    { "type": "exists", "target": "#d", "expected": "true" },
    { "type": "contains", "target": "title", "expected": "Калькулятор" },
    { "type": "click_equals", "target": "7,+,5,=", "expected": "12" },
    { "type": "click_equals", "target": "c,9,−,4,=", "expected": "5" }
  ]
}
```

## Фрагмент JSONL-логу (`plan_event` і `validation_rule_event`)

```json
{"version": 1, "id": 1, "tag": "task", "kind": "plan_event", "title": "Корінь плану: Зроби калькулятор на одній HTML-сторінці", "data": {"plan_event": "create_root", "node": {"id": "root", "status": "in_progress"}}}
{"version": 1, "id": 12, "tag": "task", "kind": "plan_event", "title": "Додано підзадач: 1", "data": {"plan_event": "add_children", "parent_id": "root"}}
{"version": 1, "id": 13, "tag": "task", "kind": "plan_event", "title": "c1 -> in_progress", "detail": "Зібрати HTML-калькулятор", "data": {"plan_event": "status", "node_id": "c1", "from": "pending", "to": "in_progress"}}
{"version": 1, "id": 18, "tag": "task", "kind": "validation_rule_event", "title": "exists:#d", "detail": "елемент '#d' знайдено", "data": {"rule": {"type": "exists", "target": "#d", "expected": "true"}, "passed": true}}
{"version": 1, "id": 19, "tag": "task", "kind": "validation_rule_event", "title": "contains:title", "detail": "містить 'Калькулятор'", "data": {"rule": {"type": "contains", "target": "title", "expected": "Калькулятор"}, "passed": true}}
{"version": 1, "id": 20, "tag": "task", "kind": "validation_rule_event", "title": "click_equals:7,+,5,=", "detail": "7+5= -> 12", "data": {"rule": {"type": "click_equals", "target": "7,+,5,=", "expected": "12"}, "passed": true}}
{"version": 1, "id": 21, "tag": "task", "kind": "validation_rule_event", "title": "click_equals:c,9,−,4,=", "detail": "c9−4= -> 5", "data": {"rule": {"type": "click_equals", "target": "c,9,−,4,=", "expected": "5"}, "passed": true}}
```

## Фінальний `/stat`

```text
1. Задача    : steps=2, prompt=0, completion=0, час=0.0s
2. Субагенти : викликів=0, токени=0, в ліміті(<=5k)=0/0
3. Плагіни   : часті падіння=— (0), stall-и=0
4. JSONL     : сесій=1, подій=34, кроків=2, всього токенів=0
5. Правила   : згенеровано=4, пройшло=4, відхилено(weak_rules)=0
```
