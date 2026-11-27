# Приклад: HTML-блокнот

Реальний прогін `Orchestrator.run(..., use_plan=True)` на Python 3.12.10 (`status=done`, `steps=2`).

## Задача

> Створи односторінковий HTML-блокнот

## План-дерево після першого кроку

```json
{
  "id": "n1",
  "title": "Створити HTML блокнота",
  "description": "Записати notepad.html з #editor та #save",
  "validation_rules": [
    { "type": "exists", "target": "#editor", "expected": "true" },
    { "type": "exists", "target": "#save", "expected": "true" },
    { "type": "contains", "target": "title", "expected": "Блокнот" },
    { "type": "equals", "target": "#save", "expected": "Зберегти" }
  ]
}
```

## Фрагмент JSONL-логу (`plan_event` і `validation_rule_event`)

```json
{"version": 1, "id": 1, "tag": "task", "kind": "plan_event", "title": "Корінь плану: Створи односторінковий HTML-блокнот", "data": {"plan_event": "create_root", "node": {"id": "root", "status": "in_progress"}}}
{"version": 1, "id": 12, "tag": "task", "kind": "plan_event", "title": "Додано підзадач: 1", "data": {"plan_event": "add_children", "parent_id": "root"}}
{"version": 1, "id": 13, "tag": "task", "kind": "plan_event", "title": "n1 -> in_progress", "detail": "Створити HTML блокнота", "data": {"plan_event": "status", "node_id": "n1", "from": "pending", "to": "in_progress"}}
{"version": 1, "id": 18, "tag": "task", "kind": "validation_rule_event", "title": "exists:#editor", "detail": "елемент '#editor' знайдено", "data": {"rule": {"type": "exists", "target": "#editor", "expected": "true"}, "passed": true}}
{"version": 1, "id": 19, "tag": "task", "kind": "validation_rule_event", "title": "exists:#save", "detail": "елемент '#save' знайдено", "data": {"rule": {"type": "exists", "target": "#save", "expected": "true"}, "passed": true}}
{"version": 1, "id": 20, "tag": "task", "kind": "validation_rule_event", "title": "contains:title", "detail": "містить 'Блокнот'", "data": {"rule": {"type": "contains", "target": "title", "expected": "Блокнот"}, "passed": true}}
{"version": 1, "id": 21, "tag": "task", "kind": "validation_rule_event", "title": "equals:#save", "detail": "значення 'Зберегти'", "data": {"rule": {"type": "equals", "target": "#save", "expected": "Зберегти"}, "passed": true}}
```

## Фінальний `/stat`

```text
1. Задача    : steps=2, prompt=0, completion=0, час=0.0s
2. Субагенти : викликів=0, токени=0, в ліміті(<=5k)=0/0
3. Плагіни   : часті падіння=— (0), stall-и=0
4. JSONL     : сесій=1, подій=34, кроків=2, всього токенів=0
5. Правила   : згенеровано=4, пройшло=4, відхилено(weak_rules)=0
```
