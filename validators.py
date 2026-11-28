"""Stage 4: Structural and Behavioral (DOM-based, browserless) validators."""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import os
from pathlib import Path
from typing import Any, Callable


@dataclass
class FailedRule:
    rule: dict[str, Any]
    expected: Any
    actual: Any
    fix_instruction: str
    admitted: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "expected": self.expected,
            "actual": self.actual,
            "fix_instruction": self.fix_instruction,
            "admitted": self.admitted,
        }


@dataclass
class CheckResult:
    ok: bool
    name: str
    detail: str
    failed_rule: FailedRule | None = None


@dataclass
class DOMNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list["DOMNode"] = field(default_factory=list)

    def find_all(self, predicate: Callable[["DOMNode"], bool]) -> list["DOMNode"]:
        matches: list[DOMNode] = []
        if predicate(self):
            matches.append(self)
        for child in self.children:
            matches.extend(child.find_all(predicate))
        return matches

    def get_by_id(self, node_id: str) -> "DOMNode | None":
        found = self.find_all(lambda n: n.attrs.get("id") == node_id)
        return found[0] if found else None


class _SimpleDOMParser(HTMLParser):
    VOID_TAGS = {"meta", "link", "br", "hr", "img", "input"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = DOMNode(tag="document")
        self._stack: list[DOMNode] = [self.root]
        self._in_ignored = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v if v is not None else "") for k, v in attrs}
        node = DOMNode(tag=tag.lower(), attrs=attr_map)
        self._stack[-1].children.append(node)
        if node.tag in ("script", "style"):
            self._in_ignored = True
            self._stack.append(node)
        elif node.tag not in self.VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._in_ignored = False
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if not self._stack:
            return
        if not self._in_ignored or self._stack[-1].tag in ("script", "style"):
            self._stack[-1].text += data


def parse_dom(html: str) -> DOMNode:
    parser = _SimpleDOMParser()
    parser.feed(html)
    parser.close()
    return parser.root


# --- Built-in structural checks ---

def check_non_empty(html: str) -> CheckResult:
    if not html.strip():
        return CheckResult(False, "non_empty", "файл порожній")
    return CheckResult(True, "non_empty", "файл не порожній")


def check_valid_html_structure(html: str) -> CheckResult:
    dom = parse_dom(html)
    has_elements = any(n.tag not in ("document",) for n in dom.find_all(lambda _n: True))
    if not has_elements:
        return CheckResult(False, "valid_html", "HTML не містить жодного тегу")
    return CheckResult(True, "valid_html", "HTML-структура коректна")


def check_digits_0_to_9(html: str) -> CheckResult:
    missing = [str(d) for d in range(10) if f'data-digit="{d}"' not in html]
    if missing:
        return CheckResult(False, "digits_0_to_9", f"немає цифр: {', '.join(missing)}")
    return CheckResult(True, "digits_0_to_9", "цифри 0–9 на місці")


def check_display_element(html: str) -> CheckResult:
    if 'id="d"' not in html:
        return CheckResult(False, "display_element", "відсутній дисплей id=\"d\"")
    return CheckResult(True, "display_element", "дисплей id=\"d\" на місці")


def check_contains(substring: str, label: str | None = None) -> Callable[[str], CheckResult]:
    name = label or f"contains:{substring}"

    def _check(html: str) -> CheckResult:
        if substring in html:
            return CheckResult(True, name, f"знайдено {substring}")
        return CheckResult(False, name, f"відсутнє {substring}")

    return _check


class StructuralValidator:
    """Validates a file against a list of structural checks."""

    def __init__(
        self,
        path: str | Path,
        checks: list[Callable[[str], CheckResult]] | None = None,
    ) -> None:
        self.path = Path(path)
        self.checks = checks if checks is not None else [check_non_empty, check_valid_html_structure]

    def validate(self) -> tuple[bool, list[CheckResult]]:
        if not self.path.exists():
            return False, [CheckResult(False, "file_exists", f"файл не знайдено: {self.path}")]
        content = self.path.read_text(encoding="utf-8")
        results = [check(content) for check in self.checks]
        all_ok = all(r.ok for r in results)
        return all_ok, results


class BehavioralValidator:
    """Browserless DOM-based behavioral validator for the HTML calculator.

    Parses HTML into a DOM tree, locates `#d` (display) and `#keys` buttons,
    and emulates click sequences to verify interactive calculator behavior.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _find_button(self, keys_node: DOMNode, label: str) -> DOMNode | None:
        buttons = keys_node.find_all(lambda n: n.tag == "button")
        for btn in buttons:
            if btn.attrs.get("data-digit") == label:
                return btn
            if btn.attrs.get("data-k") == label:
                return btn
            if btn.text.strip() == label:
                return btn
        return None

    def emulate_clicks(self, sequence: list[str]) -> tuple[bool, str]:
        """Emulate clicking a sequence of button labels/keys on the parsed DOM."""
        if not self.path.exists():
            return False, f"файл не знайдено: {self.path}"

        html = self.path.read_text(encoding="utf-8")
        dom = parse_dom(html)
        display_node = dom.get_by_id("d")
        keys_node = dom.get_by_id("keys")

        if display_node is None:
            return False, "DOM: не знайдено дисплей #d"
        if keys_node is None:
            return False, "DOM: не знайдено контейнер кнопок #keys"

        display = display_node.text.strip() or "0"
        acc: float | None = None
        op: str | None = None
        fresh = True

        def shown() -> float:
            try:
                return float(display.replace(",", "."))
            except ValueError:
                return 0.0

        def apply(a: float, b: float, operator: str) -> float | str:
            if operator == "+":
                return a + b
            if operator == "−":
                return a - b
            if operator == "×":
                return a * b
            if operator == "÷":
                return "∞" if b == 0 else a / b
            return b

        def fmt(val: float | str) -> str:
            if val == "∞":
                return "∞"
            rounded = round(float(val) * 1e10) / 1e10
            if rounded == int(rounded):
                return str(int(rounded))
            return str(rounded)

        for key in sequence:
            btn = self._find_button(keys_node, key)
            if btn is None:
                return False, f"DOM: кнопку '{key}' не знайдено для кліку"

            digit = btn.attrs.get("data-digit")
            k = btn.attrs.get("data-k")

            if digit is not None:
                if fresh:
                    display = digit
                    fresh = False
                elif len(display) < 10:
                    display = digit if display == "0" else display + digit
            elif k == "c":
                acc = None
                op = None
                fresh = True
                display = "0"
            elif k == "pm":
                display = fmt(shown() * -1)
                fresh = True
            elif k == "%":
                display = fmt(shown() / 100)
                fresh = True
            elif k == ".":
                if fresh:
                    display = "0."
                    fresh = False
                elif "." not in display:
                    display += "."
            elif k == "=":
                if op is not None and acc is not None:
                    res = apply(acc, shown(), op)
                    display = fmt(res)
                    acc = None
                    op = None
                    fresh = True
            elif k in ("+", "−", "×", "÷"):
                if op is not None and acc is not None and not fresh:
                    res = apply(acc, shown(), op)
                    display = fmt(res)
                acc = shown()
                op = k
                fresh = True

        return True, display

    def validate(self, scenarios: list[tuple[list[str], str]] | None = None) -> tuple[bool, list[CheckResult]]:
        """Run behavioral click scenarios against the parsed DOM."""
        if scenarios is None:
            scenarios = [
                (["7", "+", "5", "="], "12"),
                (["c", "9", "−", "4", "="], "5"),
                (["c", "6", "×", "7", "="], "42"),
                (["c", "8", "÷", "2", "="], "4"),
            ]

        results: list[CheckResult] = []
        for seq, expected in scenarios:
            ok, output = self.emulate_clicks(seq)
            name = f"click:{''.join(seq)}"
            if not ok:
                results.append(CheckResult(False, name, output))
            elif output != expected:
                results.append(CheckResult(False, name, f"очікувалось {expected}, отримано {output}"))
            else:
                results.append(CheckResult(True, name, f"{''.join(seq)} -> {output}"))

        return all(r.ok for r in results), results


def _matches_simple_selector(node: DOMNode, token: str) -> bool:
    """Match a single compound CSS token such as `tag`, `#id`, `.cls`, `tag#id.cls`, `[attr=val]`."""
    import re

    tok = token.strip()
    if not tok or node.tag == "document":
        return False

    # Extract optional [attr=val] predicates
    for attr, val in re.findall(r"\[([^\]=]+)=([^\]]+)\]", tok):
        if node.attrs.get(attr.strip()) != val.strip("\"' "):
            return False
    tok = re.sub(r"\[[^\]]+\]", "", tok).strip()

    parts = re.findall(r"([#.]?[A-Za-z0-9_-]+|\*)", tok)
    if not parts:
        return False
    for part in parts:
        if part == "*":
            continue
        if part.startswith("#"):
            if node.attrs.get("id") != part[1:]:
                return False
        elif part.startswith("."):
            if part[1:] not in node.attrs.get("class", "").split():
                return False
        else:
            if node.tag != part.lower():
                return False
    return True


def _select_nodes(dom: DOMNode, selector: str) -> list[DOMNode]:
    """Minimal CSS selector matcher supporting #id, .class, tag, compound `tag#id.cls`, `[attr=val]`, lists."""
    sel = selector.strip()
    if not sel:
        return []
    found: list[DOMNode] = []
    seen: set[int] = set()
    for branch in sel.split(","):
        chain = [p for p in branch.strip().replace(">", " ").split() if p]
        if not chain:
            continue
        candidates = [dom]
        for token in chain:
            next_cands: list[DOMNode] = []
            for base in candidates:
                for node in base.find_all(lambda n, t=token: _matches_simple_selector(n, t)):
                    if node is not base:
                        next_cands.append(node)
            candidates = next_cands
        for n in candidates:
            if id(n) not in seen:
                seen.add(id(n))
                found.append(n)
    return found


class RuleValidator:
    """Evaluates dynamic validation_rules (`exists`, `contains`, `equals`, `click_equals`) against a file."""

    def __init__(self, path: str | Path, rules: list[dict[str, Any]]) -> None:
        self.path = Path(path)
        self.rules = rules

    def validate(self) -> tuple[bool, list[CheckResult]]:
        if not self.path.exists():
            return False, [CheckResult(False, "file_exists", f"файл не знайдено: {self.path}")]
        html = self.path.read_text(encoding="utf-8")
        dom = parse_dom(html)
        bv = BehavioralValidator(self.path)
        results: list[CheckResult] = []

        for rule in self.rules:
            rtype = str(rule.get("type", ""))
            target = str(rule.get("target", ""))
            expected = rule.get("expected", "")
            label = f"{rtype}:{target}"

            if rtype == "exists":
                matches = _select_nodes(dom, target)
                if matches:
                    results.append(CheckResult(True, label, f"елемент '{target}' знайдено"))
                else:
                    if target.startswith("#"):
                        fix = f"Додай елемент із id=\"{target[1:]}\" (наприклад <div id=\"{target[1:]}\"></div>) у <body> файлу {self.path.name} через edit."
                    elif target.startswith("."):
                        fix = f"Додай елемент із class=\"{target[1:]}\" у <body> файлу {self.path.name} через edit."
                    else:
                        fix = f"Додай тег <{target}> у файл {self.path.name} через edit."
                    fr = FailedRule(rule=rule, expected=expected or "наявність", actual="відсутній", fix_instruction=fix)
                    results.append(
                        CheckResult(False, label, f"Fail {rtype}({target}): очікувалось {expected or 'наявність'}, отримано відсутній", failed_rule=fr)
                    )
            elif rtype == "contains":
                matches = _select_nodes(dom, target) if target else []
                haystack = " ".join(m.text for m in matches) if matches else html
                exp_str = str(expected)
                if exp_str in haystack:
                    results.append(CheckResult(True, label, f"містить '{exp_str}'"))
                else:
                    where = f"усередину '{target}'" if target else f"у файл {self.path.name}"
                    fix = f"Встав рядок {exp_str!r} {where} через edit."
                    fr = FailedRule(rule=rule, expected=exp_str, actual=haystack[:80], fix_instruction=fix)
                    results.append(
                        CheckResult(False, label, f"Fail {rtype}({target}): очікувалось {exp_str!r}, отримано {haystack[:80]!r}", failed_rule=fr)
                    )
            elif rtype == "equals":
                matches = _select_nodes(dom, target)
                actual = matches[0].text.strip() if matches else None
                exp_str = str(expected)
                if actual == exp_str:
                    results.append(CheckResult(True, label, f"значення '{actual}'"))
                else:
                    fix = f"Зміни текст елемента '{target}' на {exp_str!r} через edit."
                    fr = FailedRule(rule=rule, expected=exp_str, actual=actual, fix_instruction=fix)
                    results.append(
                        CheckResult(False, label, f"Fail {rtype}({target}): очікувалось {exp_str!r}, отримано {actual!r}", failed_rule=fr)
                    )
            elif rtype == "click_equals":
                seq = target if isinstance(rule.get("target"), list) else [s.strip() for s in target.split(",") if s.strip()]
                ok, actual = bv.emulate_clicks(seq)
                exp_str = str(expected)
                if ok and actual == exp_str:
                    results.append(CheckResult(True, label, f"{''.join(seq)} -> {actual}"))
                else:
                    fix = f"Виправ кнопки або обробник кліків у #keys/#d, щоб послідовність {''.join(seq)!r} повертала {exp_str!r}."
                    fr = FailedRule(rule=rule, expected=exp_str, actual=actual, fix_instruction=fix)
                    results.append(
                        CheckResult(False, label, f"Fail {rtype}({target}): очікувалось {exp_str!r}, отримано {actual!r}", failed_rule=fr)
                    )
            elif rtype == "process_running":
                p_res = check_process_running(target or expected)
                results.append(p_res)
            else:
                fr = FailedRule(rule=rule, expected=expected, actual="unknown_type", fix_instruction=f"Використай один із типів: exists, contains, equals, click_equals, process_running.")
                results.append(CheckResult(False, label, f"Fail {rtype}({target}): невідомий тип правила", failed_rule=fr))

        return all(r.ok for r in results), results


def check_process_running(pid: int | str) -> CheckResult:
    """Verify whether a background process PID is alive via os.kill(pid, 0)."""
    try:
        pid_int = int(str(pid).strip())
        if pid_int <= 0:
            raise ValueError("pid <= 0")
        os.kill(pid_int, 0)
        return CheckResult(True, f"process_running:{pid_int}", f"процес pid={pid_int} активний")
    except PermissionError:
        return CheckResult(True, f"process_running:{pid}", f"процес pid={pid} активний")
    except (OSError, ValueError) as exc:
        fr = FailedRule(
            rule={"type": "process_running", "target": str(pid), "expected": "running"},
            expected=f"живий процес pid={pid}",
            actual=f"не знайдено ({exc})",
            fix_instruction=f"Перезапусти фоновий процес (pid={pid} не активний) через run_command з background=true.",
        )
        return CheckResult(False, f"process_running:{pid}", f"процес pid={pid} не знайдено", failed_rule=fr)


VALIDATOR_PROFILES: dict[str, Any] = {
    "general": [check_non_empty, check_valid_html_structure],
    "calculator": [check_digits_0_to_9, check_display_element],
    "process_running": check_process_running,
}
